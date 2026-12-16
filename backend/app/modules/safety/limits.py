"""Our own provider's daily sending limit (5.4.5): stop, wait, resume by itself.

Gmail answers "550 5.4.5 Daily user sending limit exceeded" when the account has
sent its quota for the day. That is temporary, unlike a block (answer/69585,
safety/blocks.py) which a person must release. So a limit refusal places a hold
like a block does (the scheduler stops claiming, a claimed message is handed back),
but the hold carries `resume_at`: `limit_cooldown_hours` after the last limit
refusal. The scheduler resolves it then (resume_due_limit_holds). Each further limit
hold within `limit_repeat_window_days` doubles the wait; once the wait would pass
`limit_cooldown_max_hours` the hold has no resume_at and a person must release it.

Resolving a hold changes nothing else: a PAUSED campaign stays PAUSED (the scheduler
only claims for RUNNING campaigns), and in a workspace on the daily allocator the
waiting emails go through the allocator, never in a burst.

A hold placed before this existed (identity auto-block:..., placed for a 5.4.5 while
5.4.5 still counted as a block) is recognised by its reason text and handled the
same way, so the existing hold resumes by itself too.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.safety.blocks import AUTO_BLOCK_PREFIX
from app.modules.safety.rejections import (
    Rejection,
    classify_rejection,
    safe_response_text,
)

logger = logging.getLogger(__name__)

AUTO_LIMIT_PREFIX = "auto-limit:"
# The same evidence as rejections.py's SENDING_LIMIT pattern and 5.4.5 code, for SQL
# over saved server text (a 5.4.5 saved as SENDER_BLOCKED before SENDING_LIMIT existed).
LIMIT_TEXT_SQL = r"5\.4\.5|daily user sending limit exceeded|sending (quota|limit)s? exceeded"
_REASON_LIMIT = 500


def is_limit_hold(source_work_identity: str, reason: str) -> bool:
    if source_work_identity.startswith(AUTO_LIMIT_PREFIX):
        return True
    return (
        source_work_identity.startswith(AUTO_BLOCK_PREFIX)
        and classify_rejection(reason) == Rejection.SENDING_LIMIT
    )


def limit_wait_hours(prior_holds: int, settings: Settings) -> int | None:
    """Hours to wait after the last refusal; None = too many repeats, a person must
    release it. 0 earlier holds -> the base, then x2 each time."""
    wait = settings.limit_cooldown_hours * (2 ** max(0, prior_holds))
    return wait if wait <= settings.limit_cooldown_max_hours else None


def limit_reason(server_text: str | None, wait_hours: int | None) -> str:
    """Plain words for the person reading the hold (the column holds 500)."""
    head = (
        "Your email provider's daily sending limit was reached, so this mailbox has "
        "stopped. No recipient was marked as bad. Provider said: "
    )
    tail = (
        f" It resumes by itself {wait_hours} hours after the last refusal."
        if wait_hours is not None
        else " This happened again too soon, so a person must release the hold."
    )
    words = safe_response_text(server_text) or "no reason given"
    room = _REASON_LIMIT - len(head) - len(tail)
    if len(words) > room:
        words = words[: room - 3] + "..."
    return f"{head}{words}{tail}"


def _limit_holds_identities(
    session: Session, *, workspace_id: UUID, mailbox_id: UUID
) -> Sequence[RowMapping]:
    return session.execute(
        text(
            """
            SELECT id, source_work_identity, reason, status, created_at, resume_at
            FROM public.safety_holds
            WHERE workspace_id = :ws AND target_mailbox_id = :mid
              AND (source_work_identity LIKE :limit OR source_work_identity LIKE :block)
            """
        ),
        {
            "ws": str(workspace_id),
            "mid": str(mailbox_id),
            "limit": f"{AUTO_LIMIT_PREFIX}{mailbox_id}:%",
            "block": f"{AUTO_BLOCK_PREFIX}{mailbox_id}:%",
        },
    ).mappings().all()


def _prior_count(
    holds: Sequence[RowMapping], *, before: datetime, settings: Settings
) -> int:
    since = before - timedelta(days=settings.limit_repeat_window_days)
    return sum(
        1
        for h in holds
        if since <= h["created_at"] < before
        and is_limit_hold(h["source_work_identity"], h["reason"])
    )


def hold_mailbox_for_limit(
    session: Session,
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
    evidence_key: str,
    server_text: str | None,
    now: datetime,
    settings: Settings | None = None,
) -> bool:
    """Place a limit hold unless one is already active (its resume time then moves
    with the latest refusal, see resume_due_limit_holds). True when placed here."""
    settings = settings or Settings.current()
    holds = _limit_holds_identities(session, workspace_id=workspace_id, mailbox_id=mailbox_id)
    if any(
        h["status"] == "ACTIVE" and is_limit_hold(h["source_work_identity"], h["reason"])
        for h in holds
    ):
        return False
    wait = limit_wait_hours(_prior_count(holds, before=now, settings=settings), settings)
    result = session.execute(
        text(
            """
            INSERT INTO public.safety_holds (
                id, workspace_id, source_work_identity, target_kind,
                target_mailbox_id, status, reason, resume_at
            ) VALUES (:id, :ws, :identity, 'MAILBOX', :mid, 'ACTIVE', :reason, :resume_at)
            ON CONFLICT (workspace_id, source_work_identity) DO NOTHING
            """
        ),
        {
            "id": str(uuid4()),
            "ws": str(workspace_id),
            "identity": f"{AUTO_LIMIT_PREFIX}{mailbox_id}:{evidence_key}"[:100],
            "mid": str(mailbox_id),
            "reason": limit_reason(server_text, wait),
            "resume_at": now + timedelta(hours=wait) if wait is not None else None,
        },
    )
    placed = bool(getattr(result, "rowcount", 0))
    if placed:
        logger.warning(
            "mailbox_sending_limit",
            extra={
                "workspace_id": str(workspace_id),
                "mailbox_id": str(mailbox_id),
                "wait_hours": wait,
            },
        )
    return placed


def _last_limit_refusal(
    session: Session, *, workspace_id: UUID, mailbox_id: UUID, since: datetime
) -> datetime | None:
    return session.execute(
        text(
            """
            SELECT max(completed_at) FROM public.message_attempts
            WHERE workspace_id = :ws AND mailbox_id = :mid
              AND evidence_state = 'REJECTED' AND completed_at >= :since
              AND (error_category = 'SENDING_LIMIT'
                   OR (error_category = 'SENDER_BLOCKED'
                       AND COALESCE(provider_response, '') ~* :pattern))
            """
        ),
        {"ws": str(workspace_id), "mid": str(mailbox_id), "since": since, "pattern": LIMIT_TEXT_SQL},
    ).scalar()


def resume_due_limit_holds(
    session: Session,
    *,
    workspace_id: UUID,
    now: datetime,
    settings: Settings | None = None,
) -> int:
    """For each active limit hold of the workspace: move resume_at to the last limit
    refusal + the wait, and resolve the hold once that time has passed. Returns how
    many holds were resolved. The caller runs this under app_worker_general, inside
    the workspace scope, and commits."""
    settings = settings or Settings.current()
    active = session.execute(
        text(
            """
            SELECT target_mailbox_id FROM public.safety_holds
            WHERE workspace_id = :ws AND status = 'ACTIVE' AND target_kind = 'MAILBOX'
              AND (source_work_identity LIKE 'auto-limit:%'
                   OR source_work_identity LIKE 'auto-block:%')
            GROUP BY target_mailbox_id
            """
        ),
        {"ws": str(workspace_id)},
    ).scalars().all()
    resolved = 0
    for mailbox in active:
        mailbox_id = UUID(str(mailbox))
        holds = _limit_holds_identities(session, workspace_id=workspace_id, mailbox_id=mailbox_id)
        for hold in holds:
            if hold["status"] != "ACTIVE" or not is_limit_hold(
                hold["source_work_identity"], hold["reason"]
            ):
                continue
            wait = limit_wait_hours(
                _prior_count(holds, before=hold["created_at"], settings=settings), settings
            )
            resume_at = None
            if wait is not None:
                last = _last_limit_refusal(
                    session,
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    since=hold["created_at"] - timedelta(minutes=5),
                )
                resume_at = max(last or hold["created_at"], hold["created_at"]) + timedelta(
                    hours=wait
                )
            if resume_at != hold["resume_at"]:
                session.execute(
                    text(
                        "UPDATE public.safety_holds SET resume_at = :at "
                        "WHERE workspace_id = :ws AND id = :id AND status = 'ACTIVE'"
                    ),
                    {"at": resume_at, "ws": str(workspace_id), "id": str(hold["id"])},
                )
            if resume_at is None or resume_at > now:
                continue
            done = session.execute(
                text(
                    """
                    UPDATE public.safety_holds
                    SET status = 'RESOLVED', resolved_at = pg_catalog.transaction_timestamp()
                    WHERE workspace_id = :ws AND id = :id AND status = 'ACTIVE'
                    """
                ),
                {"ws": str(workspace_id), "id": str(hold["id"])},
            )
            if not getattr(done, "rowcount", 0):
                continue
            # Emails that waited for a person only because a limit refusal was once
            # counted as a block go back to waiting for the mailbox, not a person.
            session.execute(
                text(
                    """
                    UPDATE public.messages m SET hold_reason = 'sending_limit'
                    WHERE m.workspace_id = :ws AND m.mailbox_id = :mid
                      AND m.status = 'RETRY_SCHEDULED'
                      AND m.hold_reason = 'sender_block_review'
                      AND EXISTS (
                          SELECT 1 FROM public.message_attempts a
                          WHERE a.workspace_id = m.workspace_id AND a.message_id = m.id
                            AND a.ordinal = (
                                SELECT max(b.ordinal) FROM public.message_attempts b
                                WHERE b.workspace_id = m.workspace_id
                                  AND b.message_id = m.id)
                            AND (a.error_category = 'SENDING_LIMIT'
                                 OR COALESCE(a.provider_response, '') ~* :pattern))
                    """
                ),
                {"ws": str(workspace_id), "mid": str(mailbox_id), "pattern": LIMIT_TEXT_SQL},
            )
            resolved += 1
            logger.info(
                "mailbox_sending_limit_resumed",
                extra={"workspace_id": str(workspace_id), "mailbox_id": str(mailbox_id)},
            )
    return resolved
