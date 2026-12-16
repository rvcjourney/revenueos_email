"""Gmail's "550 5.4.5 Daily user sending limit exceeded" is a temporary limit,
not a block: hold the mailbox, resume by itself, never send anything to review."""

from __future__ import annotations

import smtplib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.modules.mailboxes.providers.base import ErrorCategory, ProviderSendResult
from app.modules.replies.service import ReplySyncService
from app.modules.safety.holds_service import hold_kind
from app.modules.safety.limits import is_limit_hold, limit_reason, limit_wait_hours
from app.modules.safety.rejections import Rejection, classify_rejection
from tests.test_sender_blocks import _controlled_test, _dsn, _send

LIMIT = "550 5.4.5 Daily user sending limit exceeded. For more information on Gmail sending limits go to"
LIMITED = ProviderSendResult(
    status="DEFINITIVELY_REJECTED",
    error_category=ErrorCategory.SENDING_LIMIT,
    error_code="550",
    provider_response=LIMIT,
)


def _s(**kw: int) -> SimpleNamespace:
    return SimpleNamespace(**{"limit_cooldown_hours": 24, "limit_cooldown_max_hours": 96, **kw})


def test_5_4_5_is_a_sending_limit_and_69585_stays_a_block() -> None:
    assert classify_rejection(LIMIT) == Rejection.SENDING_LIMIT
    assert classify_rejection(
        "550 5.7.1 Message rejected. https://support.google.com/mail/answer/69585"
    ) == Rejection.SENDER_BLOCKED


def test_the_wait_doubles_then_needs_a_person() -> None:
    assert [limit_wait_hours(n, _s()) for n in range(4)] == [24, 48, 96, None]
    assert limit_wait_hours(0, _s(limit_cooldown_hours=6, limit_cooldown_max_hours=6)) == 6


def test_the_reason_fits_the_column_and_says_what_happens() -> None:
    assert len(limit_reason("x" * 5000, 24)) <= 500
    assert "resumes by itself 24 hours" in limit_reason(LIMIT, 24)
    assert "a person must release" in limit_reason(LIMIT, None)


def test_the_existing_block_hold_with_5_4_5_text_counts_as_a_limit_hold() -> None:
    mb = uuid.uuid4()
    assert is_limit_hold(f"auto-block:{mb}:a", f"... Provider said: {LIMIT}")
    assert not is_limit_hold(f"auto-block:{mb}:a", "Provider said: 550 5.7.1 answer/69585")
    assert hold_kind(f"auto-limit:{mb}:a", "anything") == "SENDING_LIMIT"


def test_a_limit_refusal_holds_for_a_limit_and_never_goes_to_review() -> None:
    # Even after many earlier refusals: a limit is not a block.
    outcome, service, _, ctx = _send(LIMITED, earlier_blocks=9, retry_count=1)
    assert (outcome.outcome, outcome.reason) == ("RETRY_SCHEDULED", "SENDING_LIMIT")
    kwargs = service.repository.finalize_attempt_result.call_args.kwargs
    assert kwargs["hold_reason"] == "sending_limit"
    assert kwargs["retry_count"] == 1
    assert kwargs["error_category"] == ErrorCategory.SENDING_LIMIT
    held = service.repository.hold_mailbox_for_limit.call_args.kwargs
    assert held["mailbox_id"] == ctx.mailbox_id and held["server_text"] == LIMIT
    service.repository.hold_mailbox_for_block.assert_not_called()
    service.repository.count_sender_block_attempts.assert_not_called()


def test_smtp_5_4_5_maps_to_the_sending_limit_category() -> None:
    from tests.test_sender_blocks import _smtp_send

    result = _smtp_send(smtplib.SMTPDataError(550, LIMIT.split(" ", 1)[1].encode()))
    assert result.error_category == ErrorCategory.SENDING_LIMIT


def test_a_5_4_5_dsn_places_a_limit_hold_and_records_no_bounce() -> None:
    report = (
        "Reporting-MTA: dns; googlemail.com\n\n"
        "Final-Recipient: rfc822; someone@example.in\n"
        "Action: failed\n"
        "Status: 5.4.5\n"
        "Diagnostic-Code: smtp; 550 5.4.5 Daily user sending limit exceeded.\n"
    )
    sync = object.__new__(ReplySyncService)
    sync.session = MagicMock()
    normalized = MagicMock()
    normalized.delivery_report = _dsn(report)
    normalized.provider_message_id = "dsn-1"
    bounce, limit_hold, block_hold = MagicMock(), MagicMock(return_value=True), MagicMock()
    with (
        patch("app.modules.replies.service.enter_worker_scope"),
        patch("app.modules.replies.service.BounceService", bounce),
        patch("app.modules.replies.service.hold_mailbox_for_limit", limit_hold),
        patch("app.modules.replies.service.hold_mailbox_for_block", block_hold),
    ):
        sync._record_bounce(
            workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4(), normalized=normalized
        )
    bounce.return_value.record.assert_not_called()
    block_hold.assert_not_called()
    assert limit_hold.call_args.kwargs["evidence_key"] == "dsn:dsn-1"
    assert isinstance(limit_hold.call_args.kwargs["now"], datetime)
    assert limit_hold.call_args.kwargs["now"].tzinfo == UTC


def test_a_controlled_test_refused_for_the_limit_places_a_limit_hold() -> None:
    result, repo, ws, mailbox = _controlled_test(
        smtplib.SMTPDataError(550, LIMIT.split(" ", 1)[1].encode())
    )
    saved = repo.update_message_and_attempt_result.call_args.kwargs
    assert saved["error_category"] == ErrorCategory.SENDING_LIMIT
    repo.hold_mailbox_for_limit.assert_called_once_with(
        workspace_id=ws, mailbox_id=mailbox, evidence_key=f"test:{result.message_id}",
        server_text=saved["provider_response"],
    )
    repo.hold_mailbox_for_block.assert_not_called()
    assert result.error_message.startswith("Refused:")
