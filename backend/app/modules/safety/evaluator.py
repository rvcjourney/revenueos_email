"""Automatic protection: hold a mailbox whose bounce rate has become dangerous.

Every few minutes reply sync visits each connected mailbox and is where bounces
(delivery failure notices) are first seen, so this runs at the end of that visit.
If the mailbox's bounce rate over the last seven days is critical (see
thresholds.py) a safety hold is placed on that mailbox alone. The send path
already refuses to send while a mailbox has an active hold, so nothing else is
needed to stop it. Nothing here releases a hold: a person does that, after looking
at why the list bounced.

The rate counts emails a recipient's server refused at send time next to the ones
that bounced later (a refusal is a bounce that came early). Refusals by our own
provider are not counted: they are a sender block (blocks.py), not a bad list.

After a person releases a hold only the emails sent since then count, so the
mailbox is judged on what it does now, not held again at once on old numbers, and
it is judged early: after `hold_min_sends_after_release` emails, not 20. It can be
held again the same day: every hold has its own identity.

Only bounces are acted on. Spam complaints need a feedback loop that no provider
integration provides yet, so there is nothing to measure.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.context import enter_worker_scope
from app.modules.safety.blocks import AUTO_BLOCK_PREFIX
from app.modules.safety.thresholds import (
    BOUNCE_MIN_SENDS,
    Level,
    bounce_level,
    rate_percent,
)

logger = logging.getLogger(__name__)

EVALUATION_WINDOW = timedelta(days=7)
AUTO_BOUNCE_PREFIX = "auto-bounce:"
# Send-time refusals by a recipient's server (blocks/rejections.py classes
# BAD_RECIPIENT, RECIPIENT_POLICY and unclear ones), counted as bounces.
REFUSAL_CATEGORIES = (
    "PERMANENT_RECIPIENT_FAILURE",
    "RECIPIENT_POLICY",
    "POLICY_REJECTION",
)


@dataclass(frozen=True)
class SafetyEvaluation:
    sent: int
    bounced: int
    bounce_rate: float
    level: Level | None
    # True when this evaluation placed a new hold.
    held: bool


def auto_bounce_identity(mailbox_id: UUID, when: datetime) -> str:
    """Each hold its own identity, so one can be placed again after a release.
    Two holds at once are prevented by `_already_held`, not by this."""
    return f"{AUTO_BOUNCE_PREFIX}{mailbox_id}:{when.astimezone(UTC):%Y-%m-%dT%H:%M:%S}"


def hold_reason(
    bounced: int, sent: int, rate: float, *, since_release: bool = False
) -> str:
    period = "since the last release" if since_release else "over the last 7 days"
    return (
        f"Bounce rate {rate}% {period} ({bounced} of {sent} emails bounced or "
        "were refused). Sending from this mailbox is paused until a person "
        "releases it."
    )


class MailboxSafetyEvaluator:
    def __init__(self, session: Session) -> None:
        # Imported here because reply sync imports this module: a module-level
        # import would be circular.
        from app.modules.replies.repository import ReplyRepository

        self.session = session
        self.replies = ReplyRepository(session)

    def _counts(
        self, *, workspace_id: UUID, mailbox_id: UUID, since: datetime
    ) -> tuple[int, int]:
        """Emails tried since `since`, and how many of them bounced.

        A bounce is a BOUNCED event on a SENT message, the same definition the
        deliverability dashboard uses, or a message a recipient's server refused
        at send time (it counts as tried and as bounced, once).
        """
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_general"
        )
        row = (
            self.session.execute(
                text(
                    """
                    SELECT COUNT(*) AS sent,
                           COUNT(CASE WHEN b.id IS NOT NULL THEN 1 END) AS bounced
                    FROM public.messages m
                    LEFT JOIN public.message_events b
                      ON b.workspace_id = m.workspace_id AND b.message_id = m.id
                     AND b.kind = 'BOUNCED'
                    WHERE m.workspace_id = :ws AND m.mailbox_id = :mid
                      AND m.status = 'SENT' AND m.accepted_at >= :since
                    """
                ),
                {"ws": str(workspace_id), "mid": str(mailbox_id), "since": since},
            )
            .mappings()
            .one()
        )
        refused = int(
            self.session.execute(
                text(
                    """
                    SELECT COUNT(DISTINCT a.message_id)
                    FROM public.message_attempts a
                    JOIN public.messages m
                      ON m.workspace_id = a.workspace_id AND m.id = a.message_id
                    WHERE a.workspace_id = :ws AND a.mailbox_id = :mid
                      AND a.evidence_state = 'REJECTED'
                      AND a.error_category IN :categories
                      AND a.completed_at >= :since
                      AND m.status <> 'SENT'
                    """
                ).bindparams(bindparam("categories", expanding=True)),
                {
                    "ws": str(workspace_id),
                    "mid": str(mailbox_id),
                    "since": since,
                    "categories": list(REFUSAL_CATEGORIES),
                },
            ).scalar_one()
            or 0
        )
        return int(row["sent"] or 0) + refused, int(row["bounced"] or 0) + refused

    def _last_release(self, *, workspace_id: UUID, mailbox_id: UUID) -> datetime | None:
        """When a person last released a bounce or sender-block hold on this
        mailbox. Resync holds are left out: reply sync releases those itself."""
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_sync"
        )
        return self.session.execute(
            text(
                """
                SELECT MAX(resolved_at) FROM public.safety_holds
                WHERE workspace_id = :ws AND target_mailbox_id = :mid
                  AND status = 'RESOLVED'
                  AND (source_work_identity LIKE :bounce
                       OR source_work_identity LIKE :block)
                """
            ),
            {
                "ws": str(workspace_id),
                "mid": str(mailbox_id),
                "bounce": f"{AUTO_BOUNCE_PREFIX}%",
                "block": f"{AUTO_BLOCK_PREFIX}%",
            },
        ).scalar_one_or_none()

    def _already_held(self, *, workspace_id: UUID, mailbox_id: UUID) -> bool:
        """An earlier automatic hold on this mailbox is still waiting for a person."""
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_sync"
        )
        found = self.session.execute(
            text(
                """
                SELECT 1 FROM public.safety_holds
                WHERE workspace_id = :ws AND target_mailbox_id = :mid
                  AND status = 'ACTIVE' AND source_work_identity LIKE :prefix
                LIMIT 1
                """
            ),
            {
                "ws": str(workspace_id),
                "mid": str(mailbox_id),
                "prefix": f"{AUTO_BOUNCE_PREFIX}{mailbox_id}:%",
            },
        ).first()
        return found is not None

    def evaluate(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        now: datetime | None = None,
    ) -> SafetyEvaluation:
        """Look at one mailbox and hold it if its bounce rate is critical.

        Runs in the caller's transaction; the caller commits.
        """
        now = now or datetime.now(UTC)
        since = now - EVALUATION_WINDOW
        min_sends = BOUNCE_MIN_SENDS
        released = self._last_release(workspace_id=workspace_id, mailbox_id=mailbox_id)
        since_release = False
        if released is not None and released > since:
            since_release = True
            since = released
            min_sends = Settings.current().hold_min_sends_after_release
        sent, bounced = self._counts(
            workspace_id=workspace_id, mailbox_id=mailbox_id, since=since
        )
        rate = rate_percent(bounced, sent)
        level = bounce_level(rate, sent, min_sends)
        if level != "CRITICAL":
            return SafetyEvaluation(sent, bounced, rate, level, held=False)

        if self._already_held(workspace_id=workspace_id, mailbox_id=mailbox_id):
            return SafetyEvaluation(sent, bounced, rate, level, held=False)

        inserted = self.replies.insert_safety_hold(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            source_identity=auto_bounce_identity(mailbox_id, now),
            reason=hold_reason(bounced, sent, rate, since_release=since_release),
        )
        if inserted:
            logger.warning(
                "mailbox_auto_held",
                extra={
                    "workspace_id": str(workspace_id),
                    "mailbox_id": str(mailbox_id),
                    "bounce_rate": rate,
                    "sent": sent,
                    "bounced": bounced,
                },
            )
        return SafetyEvaluation(sent, bounced, rate, level, held=bool(inserted))
