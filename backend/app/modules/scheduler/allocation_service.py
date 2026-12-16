"""Database side of the daily allocator (scheduler/allocator.py does the
planning). One pass handles one mailbox in one workspace, as app_worker_general,
under a transaction advisory lock so two passes never allocate the same day twice.
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.context import enter_worker_scope
from app.modules.campaigns.pacing import (
    MailboxPacing,
    pacing_from_policies,
    per_mailbox_daily,
)
from app.modules.scheduler.allocator import (
    AllocatorParams,
    Candidate,
    MailboxDay,
    allocate_day,
    local_day,
    window_today,
)

logger = logging.getLogger(__name__)

_ROLE = "app_worker_general"
_WAITING = "('SCHEDULED', 'RETRY_SCHEDULED')"


def _domain(address: str | None) -> str | None:
    if not address or "@" not in address:
        return None
    return address.rsplit("@", 1)[1].strip().lower() or None


def _uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


class AllocationService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or Settings.current()

    def allocate_mailbox(
        self, *, workspace_id: UUID, mailbox_id: UUID, now: datetime
    ) -> int:
        """Allocate today's slots for one mailbox. Returns how many were written.
        The caller commits."""
        s = self.session
        enter_worker_scope(s, workspace_id=workspace_id, role_name=_ROLE)
        ws, mb = str(workspace_id), str(mailbox_id)
        got_lock = s.execute(
            text("SELECT pg_catalog.pg_try_advisory_xact_lock(pg_catalog.hashtext('alloc:' || :mb))"),
            {"mb": mb},
        ).scalar()
        if not got_lock:
            return 0  # another pass is allocating this mailbox right now

        policies = s.execute(
            text(
                """
                SELECT window_seconds, limit_value, min_spacing_seconds, window_kind, timezone
                FROM tenant_rate_policies
                WHERE workspace_id = :ws AND kind = 'MAILBOX' AND unit = 'MESSAGE'
                  AND mailbox_id = :mb
                """
            ),
            {"ws": ws, "mb": mb},
        ).mappings().all()
        if not any(int(p["window_seconds"]) >= 3600 for p in policies):
            return 0  # no daily cap: the send worker refuses it anyway
        pacing = pacing_from_policies(
            [dict(p) for p in policies],
            MailboxPacing(
                self.settings.mailbox_default_daily_cap,
                self.settings.mailbox_default_min_spacing_seconds,
            ),
        )
        timezone = next(
            (p["timezone"] for p in policies if p["window_kind"] == "CALENDAR_DAY" and p["timezone"]),
            self.settings.mailbox_default_timezone,
        )
        local_date, day_start, day_end = local_day(now, timezone)
        cutoff = now - timedelta(minutes=self.settings.allocator_claim_grace_minutes)
        base = {"ws": ws, "mb": mb, "day_start": day_start, "day_end": day_end,
                "today": local_date, "cutoff": cutoff, "now": now}

        # Everything that reached the limiter today counts, whatever its outcome.
        used_rows = s.execute(
            text(
                """
                SELECT m.campaign_id, count(*) AS n
                FROM message_attempts a
                JOIN messages m ON m.workspace_id = a.workspace_id AND m.id = a.message_id
                WHERE a.workspace_id = :ws AND a.mailbox_id = :mb
                  AND a.started_at >= :day_start AND a.started_at < :day_end
                GROUP BY m.campaign_id
                """
            ),
            base,
        ).mappings().all()
        used = Counter({r["campaign_id"] and _uuid(r["campaign_id"]): int(r["n"]) for r in used_rows})
        # Allocated today, still to be claimed and not yet stale.
        pending_rows = s.execute(
            text(
                f"""
                SELECT campaign_id, count(*) AS n FROM messages
                WHERE workspace_id = :ws AND mailbox_id = :mb AND purpose = 'CAMPAIGN'
                  AND send_on = :today AND allocated_at >= :cutoff
                  AND status IN {_WAITING}
                GROUP BY campaign_id
                """
            ),
            base,
        ).mappings().all()
        pending = Counter({_uuid(r["campaign_id"]): int(r["n"]) for r in pending_rows})
        last = s.execute(
            text(
                f"""
                SELECT allocated_at, frozen_destination FROM messages
                WHERE workspace_id = :ws AND mailbox_id = :mb AND send_on = :today
                  AND allocated_at IS NOT NULL
                  AND (status NOT IN {_WAITING} OR allocated_at >= :cutoff)
                ORDER BY allocated_at DESC LIMIT 1
                """
            ),
            base,
        ).mappings().first()

        rows = s.execute(
            text(
                f"""
                SELECT m.id, m.campaign_id, m.due_at, m.frozen_destination,
                       COALESCE(st.position, 1) AS position
                FROM messages m
                JOIN campaigns c ON c.workspace_id = m.workspace_id AND c.id = m.campaign_id
                LEFT JOIN sequence_steps st ON st.workspace_id = m.workspace_id AND st.id = m.step_id
                WHERE m.workspace_id = :ws AND m.mailbox_id = :mb AND m.purpose = 'CAMPAIGN'
                  AND m.status IN {_WAITING}
                  AND c.status = 'RUNNING' AND c.planning_status = 'READY'
                  AND m.schedule_generation = c.schedule_generation
                  AND m.due_at < :day_end
                  AND NOT (m.allocated_at IS NOT NULL AND m.allocated_at >= :cutoff
                           AND m.due_at <= m.allocated_at)
                ORDER BY m.due_at, m.id
                LIMIT :max
                """
            ),
            {**base, "max": self.settings.allocator_max_candidates},
        ).mappings().all()
        if not rows:
            return 0

        campaign_ids = sorted({str(r["campaign_id"]) for r in rows})
        campaigns = s.execute(
            text(
                """
                SELECT c.id, sv.timezone, sv.weekday_set, sv.window_start_local,
                       sv.window_end_local, sv.daily_limit,
                       (SELECT count(*) FROM campaign_mailboxes cm
                        WHERE cm.workspace_id = c.workspace_id AND cm.campaign_id = c.id
                          AND cm.active = true) AS mailbox_count
                FROM campaigns c
                JOIN campaign_settings_versions sv
                  ON sv.workspace_id = c.workspace_id AND sv.id = c.current_settings_id
                WHERE c.workspace_id = :ws AND c.id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            {"ws": ws, "ids": campaign_ids},
        ).mappings().all()
        windows: dict[UUID, tuple[datetime, datetime]] = {}
        room: dict[UUID, int] = {}
        for c in campaigns:
            cid = _uuid(c["id"])
            window = window_today(
                now, day_end,
                timezone=c["timezone"],
                weekday_set=int(c["weekday_set"]),
                window_start_local=c["window_start_local"],
                window_end_local=c["window_end_local"],
            )
            if window is None:
                continue
            windows[cid] = window
            share = per_mailbox_daily(
                pacing.daily_cap, c["daily_limit"], int(c["mailbox_count"] or 1)
            )
            room[cid] = share - used.get(cid, 0) - pending.get(cid, 0)

        candidates = [
            Candidate(
                id=_uuid(r["id"]),
                campaign_id=_uuid(r["campaign_id"]),
                due_at=r["due_at"],
                follow_up=int(r["position"]) > 1,
                domain=_domain(r["frozen_destination"]),
                window=windows[_uuid(r["campaign_id"])],
            )
            for r in rows
            if _uuid(r["campaign_id"]) in windows
        ]
        day = MailboxDay(
            mailbox_id=mailbox_id,
            local_date=local_date,
            now=now,
            daily_cap=pacing.daily_cap,
            min_spacing_seconds=pacing.min_spacing_seconds,
            used_today=sum(used.values()),
            pending_today=sum(pending.values()),
            last_allocated_at=last["allocated_at"] if last else None,
            last_domain=_domain(last["frozen_destination"]) if last else None,
        )
        allocations = allocate_day(
            day, candidates, room, AllocatorParams.from_settings(self.settings),
            rng=random.Random(f"{mailbox_id}:{local_date}:{now.isoformat()}"),
        )
        written = 0
        for message_id, at in allocations:
            result = s.execute(
                text(
                    f"""
                    UPDATE messages SET allocated_at = :at, send_on = :today
                    WHERE workspace_id = :ws AND id = :id
                      AND status IN {_WAITING} AND due_at <= :at
                    """
                ),
                {"ws": ws, "id": str(message_id), "at": at, "today": local_date},
            )
            written += getattr(result, "rowcount", 0) or 0
        if written:
            logger.info(
                "Allocated %d emails for today", written,
                extra={"workspace_id": ws, "mailbox_id": mb},
            )
        return written
