"""Stop a mailbox that its own provider is blocking.

Called from the send path (an SMTP refusal) and from reply sync (a delivery-status
notification). Both already run inside a workspace-scoped transaction under a
worker role allowed to write safety holds; nothing here changes the role, and the
caller commits.

A hold is enough to stop everything else the mailbox has: the scheduler does not
claim for a mailbox with an active hold, and a message that was already claimed is
refused by the send gate on its fresh, locked reload and handed back.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.safety.rejections import (
    Rejection,
    classify_rejection,
    safe_response_text,
)

logger = logging.getLogger(__name__)

AUTO_BLOCK_PREFIX = "auto-block:"
_REASON_LIMIT = 500


def block_reason(server_text: str | None, *, suspected: bool = False) -> str:
    """The hold reason a person reads: what is happening, in plain words, and the
    provider's own words (the column holds 500 characters)."""
    head = (
        "This mailbox has stopped: it looks blocked, many recipient servers refused it "
        "at once. No recipient was marked as bad. Detail: "
        if suspected
        else "Your email provider is blocking this mailbox from sending, so it has "
        "stopped. No recipient was marked as bad. Provider said: "
    )
    tail = " Release the hold once the provider allows sending again."
    # Always fits the 1-500 character column, whatever the server sent.
    words = safe_response_text(server_text) or "no reason given"
    room = _REASON_LIMIT - len(head) - len(tail)
    if len(words) > room:
        words = words[: room - 3] + "..."
    return f"{head}{words}{tail}"


def hold_mailbox_for_block(
    session: Session,
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
    evidence_key: str,
    server_text: str | None,
    suspected: bool = False,
) -> bool:
    """Place an active sender-block hold unless one is already active. True when
    this call placed it. A released hold never prevents a new one: each block
    has its own identity."""
    active = session.execute(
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
            "prefix": f"{AUTO_BLOCK_PREFIX}{mailbox_id}:%",
        },
    ).first()
    if active is not None:
        return False
    result = session.execute(
        text(
            """
            INSERT INTO public.safety_holds (
                id, workspace_id, source_work_identity, target_kind,
                target_mailbox_id, status, reason
            ) VALUES (:id, :ws, :identity, 'MAILBOX', :mid, 'ACTIVE', :reason)
            ON CONFLICT (workspace_id, source_work_identity) DO NOTHING
            """
        ),
        {
            "id": str(uuid4()),
            "ws": str(workspace_id),
            "identity": f"{AUTO_BLOCK_PREFIX}{mailbox_id}:{evidence_key}"[:100],
            "mid": str(mailbox_id),
            "reason": block_reason(server_text, suspected=suspected),
        },
    )
    placed = bool(getattr(result, "rowcount", 0))
    if placed:
        logger.warning(
            "mailbox_sender_blocked",
            extra={"workspace_id": str(workspace_id), "mailbox_id": str(mailbox_id)},
        )
    return placed


def guarded_hold(
    session: Session,
    place: Callable[[], bool],
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
) -> bool:
    """Run a hold write in a savepoint so that its failure never undoes the
    caller's work (a requeued message stays requeued, nobody is suppressed).

    The counter trigger locks workspace then mailbox, while a send authorization
    on the same mailbox locks mailbox and then (foreign-key check) workspace:
    Postgres may pick this write as a deadlock victim. It is tried once more; any
    failure is logged as an error and reported as False."""
    for attempt in (1, 2):
        try:
            with session.begin_nested():
                return place()
        except DBAPIError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None)
            if sqlstate == "40P01" and attempt == 1:
                continue
            error: Exception = exc
        except Exception as exc:  # noqa: BLE001 -- logged below, never swallowed silently
            error = exc
        logger.error(
            "mailbox_hold_failed",
            extra={
                "workspace_id": str(workspace_id),
                "mailbox_id": str(mailbox_id),
                "error": f"{type(error).__name__}: {error}"[:500],
            },
        )
        return False
    return False


def _domain(address: str | None) -> str | None:
    if not address or "@" not in address:
        return None
    return address.rsplit("@", 1)[1].strip().lower() or None


def unclear_domains(
    rows: Iterable[tuple[str | None, str | None, str | None]],
) -> set[str]:
    """Recipient domains of refusals whose text says nothing clear.
    rows: (status code or None, server text, recipient address)."""
    found: set[str] = set()
    for code, words, address in rows:
        domain = _domain(address)
        if domain and classify_rejection(words, code) == Rejection.UNCLEAR:
            found.add(domain)
    return found


def recent_unclear_domains(
    session: Session, *, workspace_id: UUID, mailbox_id: UUID, since: datetime
) -> set[str]:
    """Unclear refusals of this mailbox since `since`: SMTP refusals at send time
    and delivery-status notifications, each judged again by the same table."""
    params = {"ws": str(workspace_id), "mid": str(mailbox_id), "since": since}
    smtp = session.execute(
        text(
            """
            SELECT NULL AS code, COALESCE(a.provider_response, a.error_code) AS words,
                   m.frozen_destination AS address
            FROM public.message_attempts a
            JOIN public.messages m
              ON m.workspace_id = a.workspace_id AND m.id = a.message_id
            WHERE a.workspace_id = :ws AND a.mailbox_id = :mid
              AND a.evidence_state = 'REJECTED' AND a.completed_at >= :since
              AND a.error_category IN
                  ('PERMANENT_RECIPIENT_FAILURE', 'POLICY_REJECTION')
            """
        ),
        params,
    ).all()
    dsn = session.execute(
        text(
            """
            SELECT e.bounce_code AS code, e.detail AS words,
                   m.frozen_destination AS address
            FROM public.message_events e
            JOIN public.messages m
              ON m.workspace_id = e.workspace_id AND m.id = e.message_id
            WHERE e.workspace_id = :ws AND m.mailbox_id = :mid
              AND e.kind = 'BOUNCED' AND e.source LIKE 'DSN%'
              AND e.last_occurred_at >= :since
            """
        ),
        params,
    ).all()
    return unclear_domains([tuple(r) for r in (*smtp, *dsn)])


def hold_if_unclear_streak(
    session: Session,
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
    now: datetime,
    window_minutes: int,
    min_domains: int,
) -> bool:
    """Unclear refusals alone never hold a mailbox; the same unclear refusal from
    `min_domains` different recipient domains within the window does: one domain
    refusing proves nothing about us, many at once does."""
    domains = recent_unclear_domains(
        session,
        workspace_id=workspace_id,
        mailbox_id=mailbox_id,
        since=now - timedelta(minutes=window_minutes),
    )
    if len(domains) < min_domains:
        return False
    return hold_mailbox_for_block(
        session,
        workspace_id=workspace_id,
        mailbox_id=mailbox_id,
        evidence_key=f"streak:{now:%Y%m%dT%H%M%S}",
        server_text=(
            f"{len(domains)} different recipient domains refused this mailbox's "
            f"emails within {window_minutes} minutes without a clear reason."
        ),
        suspected=True,
    )
