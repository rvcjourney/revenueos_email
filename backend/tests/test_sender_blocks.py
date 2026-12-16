"""Sender blocks vs. recipient refusals (safety/rejections.py, safety/blocks.py).

No database: repositories and sessions are mocks. The fixtures are the refusal
texts seen in live data; the replay at the end is 15 Dec (quickicp@gmail.com).
"""

# ruff: noqa: E501
from __future__ import annotations

import smtplib
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app.modules.events.bounce_service import BounceService
from app.modules.mailboxes.providers.base import ErrorCategory, ProviderSendResult
from app.modules.mailboxes.providers.registry import ProviderRegistry
from app.modules.mailboxes.providers.smtp import SmtpProvider
from app.modules.replies.dsn import parse_delivery_report
from app.modules.replies.service import ReplySyncService
from app.modules.safety import blocks
from app.modules.safety.holds_service import hold_kind
from app.modules.safety.rejections import (
    REJECTION_PATTERNS,
    Rejection,
    classify_rejection,
    safe_response_text,
)
from app.modules.sending import gates
from tests.test_sending_service import _authorized_service, _ctx, _payload

GMAIL_69585 = (
    "550-5.7.1 [209.85.220.41] Message rejected. For more information, go to "
    "550 5.7.1 https://support.google.com/mail/answer/69585 a1-20020a17090a"
)

# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (GMAIL_69585, Rejection.SENDER_BLOCKED),
        (
            "550 5.4.5 Daily user sending limit exceeded. For more information on Gmail sending limits go to",
            Rejection.SENDER_BLOCKED,
        ),
        (
            "550 5.7.1 Message rejected by organization policy",
            Rejection.RECIPIENT_POLICY,
        ),
        ("550 blocked", Rejection.RECIPIENT_POLICY),
        (
            "550 5.7.1 Command rejected XGEMAIL_0011 Command rejected",
            Rejection.RECIPIENT_POLICY,
        ),
        ("550 5.7.1 Access denied", Rejection.RECIPIENT_POLICY),
        (
            "550 5.7.1 RESOLVER.RST.AuthRequired; UnifiedGroupAgent; Delivery restriction check failed",
            Rejection.RECIPIENT_POLICY,
        ),
        ("550 5.1.1 Unknown user or alias", Rejection.BAD_RECIPIENT),
        ("550 No such person at this address", Rejection.BAD_RECIPIENT),
        ("550 #5.1.0 Address rejected.", Rejection.BAD_RECIPIENT),
        ("550 5.1.1 <x@y.in>: Recipient address rejected", Rejection.BAD_RECIPIENT),
        # A bare 5.7.x is not a sender block: live data has 49 of these that are not.
        ("550 5.7.1 Message rejected", Rejection.UNCLEAR),
        ("550 Requested action not taken", Rejection.UNCLEAR),
        (None, Rejection.UNCLEAR),
    ],
)
def test_real_refusal_texts(text: str | None, expected: Rejection) -> None:
    assert classify_rejection(text) == expected


def test_every_example_in_the_table_classifies_as_its_own_class() -> None:
    for cls, _, example in REJECTION_PATTERNS:
        assert classify_rejection(example) == cls, example


def test_text_wins_over_code_and_the_remote_server_is_evidence() -> None:
    assert (
        classify_rejection("Unknown user or alias", "5.7.1") == Rejection.BAD_RECIPIENT
    )
    assert classify_rejection("Message rejected", "5.7.1") == Rejection.UNCLEAR
    assert (
        classify_rejection("Message rejected", "5.7.1", remote_mta="mx.premierseals.in")
        == Rejection.RECIPIENT_POLICY
    )
    assert (
        classify_rejection(GMAIL_69585, "5.7.1", remote_mta="mx.other.test")
        == Rejection.SENDER_BLOCKED
    )


def test_server_text_is_kept_safe() -> None:
    assert (
        safe_response_text(b"550  5.7.1\r\n  Message   rejected")
        == "550 5.7.1 Message rejected"
    )
    assert "hunter2" not in (
        safe_response_text("535 auth failed password=hunter2") or ""
    )
    assert len(safe_response_text("x" * 5000) or "") == 2000
    assert safe_response_text(None) is None


def test_hold_kind_and_reason() -> None:
    assert hold_kind(f"auto-block:{uuid.uuid4()}:x") == "SENDER_BLOCKED"
    reason = blocks.block_reason(GMAIL_69585)
    assert reason.startswith("Your email provider is blocking this mailbox")
    assert "answer/69585" in reason and "No recipient was marked as bad" in reason
    assert len(blocks.block_reason("y" * 2000)) <= 500


# ---------------------------------------------------------------------------
# SMTP provider
# ---------------------------------------------------------------------------


class _Conn:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def send_message(self, *a, **k):
        raise self.exc

    def quit(self):
        return None

    def close(self):
        return None


def _smtp_send(exc: Exception) -> ProviderSendResult:
    from tests.test_smtp_provider import ENVELOPE, _credential

    provider = SmtpProvider()
    with patch.object(provider, "_connect_and_auth", return_value=_Conn(exc)):
        return provider.send_message(_credential(), ENVELOPE)


def test_smtp_69585_is_a_sender_block_with_the_words_kept() -> None:
    result = _smtp_send(
        smtplib.SMTPDataError(550, GMAIL_69585.split(" ", 1)[1].encode())
    )
    assert result.status == "DEFINITIVELY_REJECTED"
    assert result.error_category == ErrorCategory.SENDER_BLOCKED
    assert result.error_code == "550"
    assert "answer/69585" in (result.provider_response or "")


def test_smtp_refused_recipient_keeps_code_and_text() -> None:
    refused = smtplib.SMTPRecipientsRefused(
        {"a@b.in": (550, b"5.1.1 Unknown user or alias")}
    )
    result = _smtp_send(refused)
    assert result.error_category == ErrorCategory.PERMANENT_RECIPIENT_FAILURE
    assert result.error_code == "recipient_refused"
    assert result.provider_response == "550 5.1.1 Unknown user or alias"

    policy = _smtp_send(
        smtplib.SMTPRecipientsRefused({"a@b.in": (550, b"5.7.1 Access denied")})
    )
    assert policy.error_category == ErrorCategory.RECIPIENT_POLICY


def test_smtp_unclear_550_keeps_the_old_category_and_4xx_is_still_temporary() -> None:
    assert (
        _smtp_send(smtplib.SMTPDataError(550, b"5.7.1 Message rejected")).error_category
        == ErrorCategory.PERMANENT_RECIPIENT_FAILURE
    )
    temp = _smtp_send(
        smtplib.SMTPDataError(451, b"4.7.0 sending limit exceeded, try later")
    )
    assert temp.error_category == ErrorCategory.TEMPORARY_PROVIDER_ERROR


# ---------------------------------------------------------------------------
# Delivery-status notifications
# ---------------------------------------------------------------------------


def _dsn(report_text: str, body: str = "") -> object:
    return parse_delivery_report(
        from_address="mailer-daemon@googlemail.com",
        subject="Delivery Status Notification (Failure)",
        headers={"content-type": "multipart/report; report-type=delivery-status"},
        content_text=body,
        report_text=report_text,
    )


GMAIL_69585_DSN = (
    "Reporting-MTA: dns; googlemail.com\n"
    "Arrival-Date: Tue, 15 Dec 2026 05:12:09 -0800 (PST)\n\n"
    "Final-Recipient: rfc822; shubhika.g@premierseals.in\n"
    "Action: failed\n"
    "Status: 5.7.1\n"
    "Diagnostic-Code: smtp; Message rejected. For more information, go to\n"
    " https://support.google.com/mail/answer/69585 a1-20020a17090a\n"
    "Last-Attempt-Date: Tue, 15 Dec 2026 05:12:10 -0800 (PST)\n"
)


def test_gmail_69585_dsn_is_a_sender_block_even_with_the_link_on_a_folded_line() -> (
    None
):
    report = _dsn(GMAIL_69585_DSN)
    assert report.rejection == Rejection.SENDER_BLOCKED
    assert report.reporting_mta == "googlemail.com" and report.remote_mta is None
    assert "answer/69585" in (report.diagnostic or "")


def test_a_bare_5_7_1_from_a_remote_server_is_recipient_policy() -> None:
    report = _dsn(
        "Reporting-MTA: dns; googlemail.com\n\n"
        "Final-Recipient: rfc822; premierseals@premierseals.in\n"
        "Action: failed\nStatus: 5.7.1\n"
        "Remote-MTA: dns; mx.premierseals.in\n"
        "Diagnostic-Code: smtp; 550 5.7.1 Message rejected\n"
    )
    assert report.rejection == Rejection.RECIPIENT_POLICY
    assert report.bounce_type == "HARD"


def test_an_unknown_user_dsn_is_a_bad_recipient() -> None:
    report = _dsn(
        "Final-Recipient: rfc822; gone@x.in\nAction: failed\nStatus: 5.1.1\n"
        "Diagnostic-Code: smtp; 550 5.1.1 Unknown user or alias\n"
    )
    assert report.rejection == Rejection.BAD_RECIPIENT


# ---------------------------------------------------------------------------
# Bounce service: RECIPIENT_POLICY stops the person, does not suppress
# ---------------------------------------------------------------------------


def _bounce_repo() -> MagicMock:
    repo = MagicMock()
    message = {
        "id": uuid.uuid4(),
        "address_id": uuid.uuid4(),
        "enrollment_id": uuid.uuid4(),
    }
    repo.find_message_for_bounce.return_value = (message, "MESSAGE_ID")
    repo.stop_active_enrollments.return_value = [uuid.uuid4()]
    repo.cancel_non_terminal_messages.return_value = 2
    repo.upsert_suppression.return_value = (uuid.uuid4(), True)
    return repo


def _record(repo: MagicMock, rejection: Rejection, bounce_type: str = "HARD"):
    return BounceService(repo).record(
        workspace_id=uuid.uuid4(),
        recipient_email="x@y.in",
        bounce_type=bounce_type,
        source="DSN",
        source_key="dsn:k",
        occurred_at=datetime.now(UTC),
        trust_recipient=False,
        rejection=rejection,
    )


def test_recipient_policy_counts_as_a_bounce_and_stops_the_person_without_suppressing() -> (
    None
):
    repo = _bounce_repo()
    result = _record(repo, Rejection.RECIPIENT_POLICY)
    repo.upsert_message_bounce.assert_called_once()  # counts in the bounce rate
    repo.upsert_suppression.assert_not_called()
    repo.stop_active_enrollments.assert_called_once()
    assert (
        repo.stop_active_enrollments.call_args.kwargs["stop_reason"]
        == "RECIPIENT_POLICY"
    )
    assert (
        result.enrollments_stopped,
        result.messages_cancelled,
        result.suppression_created,
    ) == (1, 2, False)


def test_bad_recipient_is_suppressed_as_before_even_without_a_5xx_code() -> None:
    repo = _bounce_repo()
    result = _record(repo, Rejection.BAD_RECIPIENT, bounce_type="UNKNOWN")
    repo.upsert_suppression.assert_called_once()
    assert result.bounce_type == "HARD"


def test_unclear_keeps_todays_behaviour() -> None:
    repo = _bounce_repo()
    _record(repo, Rejection.UNCLEAR, bounce_type="HARD")
    repo.upsert_suppression.assert_called_once()
    repo = _bounce_repo()
    _record(repo, Rejection.UNCLEAR, bounce_type="SOFT")
    repo.upsert_suppression.assert_not_called()


# ---------------------------------------------------------------------------
# Streak rule
# ---------------------------------------------------------------------------


def test_unclear_domains_counts_distinct_domains_and_ignores_clear_refusals() -> None:
    rows = [
        (None, "550 5.7.1 Message rejected", "a@one.in"),
        (None, "550 5.7.1 Message rejected", "b@one.in"),
        ("5.7.1", "Message rejected", "c@two.com"),
        (None, "550 5.1.1 Unknown user or alias", "d@three.com"),
        (None, GMAIL_69585, "e@four.com"),
        (None, "550", None),
    ]
    assert blocks.unclear_domains(rows) == {"one.in", "two.com"}


@pytest.mark.parametrize(
    ("domains", "held"), [({"a.in", "b.in"}, False), ({"a.in", "b.in", "c.in"}, True)]
)
def test_streak_needs_enough_different_domains(domains: set[str], held: bool) -> None:
    placed = MagicMock(return_value=True)
    with (
        patch.object(blocks, "recent_unclear_domains", return_value=domains),
        patch.object(blocks, "hold_mailbox_for_block", placed),
    ):
        result = blocks.hold_if_unclear_streak(
            MagicMock(),
            workspace_id=uuid.uuid4(),
            mailbox_id=uuid.uuid4(),
            now=datetime.now(UTC),
            window_minutes=30,
            min_domains=3,
        )
    assert result is held
    assert placed.called is held
    if held:
        assert placed.call_args.kwargs["suspected"] is True


def test_a_hold_is_not_placed_twice_while_one_is_active() -> None:
    session = MagicMock()
    session.execute.return_value.first.return_value = (1,)
    assert (
        blocks.hold_mailbox_for_block(
            session,
            workspace_id=uuid.uuid4(),
            mailbox_id=uuid.uuid4(),
            evidence_key="k",
            server_text="x",
        )
        is False
    )
    assert session.execute.call_count == 1  # only the "already active?" read


# ---------------------------------------------------------------------------
# Send service
# ---------------------------------------------------------------------------

BLOCKED = ProviderSendResult(
    status="DEFINITIVELY_REJECTED",
    error_category=ErrorCategory.SENDER_BLOCKED,
    error_code="550",
    provider_response=GMAIL_69585,
)


def _send(result: ProviderSendResult, *, earlier_blocks: int = 0, **ctx_overrides):
    fake = MagicMock()
    fake.capabilities = frozenset()
    fake.send_message.return_value = result
    ProviderRegistry.register("GMAIL", fake)
    ctx = _ctx(**ctx_overrides)
    service = _authorized_service(ctx)
    service.repository.count_sender_block_attempts.return_value = earlier_blocks
    service.repository.finalize_attempt_result.return_value = None
    try:
        with patch(
            "app.modules.sending.service.decrypt_credentials",
            return_value={"access_token": "x"},
        ):
            outcome = service.execute(
                _payload(workspace_id=ctx.workspace_id, message_id=ctx.message_id)
            )
    finally:
        ProviderRegistry.reset()
    return outcome, service, fake, ctx


def test_a_sender_block_holds_the_mailbox_and_requeues_without_using_a_retry() -> None:
    outcome, service, _, ctx = _send(BLOCKED, retry_count=1)
    assert (outcome.outcome, outcome.reason) == ("RETRY_SCHEDULED", "SENDER_BLOCKED")
    kwargs = service.repository.finalize_attempt_result.call_args.kwargs
    assert kwargs["message_status"] == "RETRY_SCHEDULED"
    assert kwargs["retry_count"] == 1  # unchanged
    assert kwargs["hold_reason"] == "sender_blocked"
    assert kwargs["provider_response"] == GMAIL_69585
    hold = service.repository.hold_mailbox_for_block.call_args.kwargs
    assert hold["mailbox_id"] == ctx.mailbox_id and hold["server_text"] == GMAIL_69585
    service.repository.hold_if_unclear_streak.assert_not_called()


def test_after_max_block_requeues_the_message_waits_for_review_not_failed() -> None:
    outcome, service, _, _ = _send(BLOCKED, earlier_blocks=2)
    kwargs = service.repository.finalize_attempt_result.call_args.kwargs
    assert outcome.outcome == "RETRY_SCHEDULED"
    assert kwargs["message_status"] == "RETRY_SCHEDULED"
    assert kwargs["hold_reason"] == gates.SENDER_BLOCK_REVIEW
    assert kwargs["due_at"] - datetime.now(UTC) > timedelta(hours=5)
    assert "terminal_reason" not in kwargs


def test_a_message_waiting_for_review_is_never_sent_and_is_looked_at_later() -> None:
    outcome, service, fake, _ = _send(
        BLOCKED, raw={"hold_reason": gates.SENDER_BLOCK_REVIEW}
    )
    assert (outcome.outcome, outcome.reason) == ("DEFERRED", gates.SENDER_BLOCK_REVIEW)
    fake.send_message.assert_not_called()
    due = service.repository.defer_for_capacity.call_args.kwargs["due_at"]
    assert due - datetime.now(UTC) > timedelta(hours=5)


def test_a_claimed_message_of_a_held_mailbox_is_handed_back_unsent() -> None:
    outcome, service, fake, _ = _send(BLOCKED, mailbox_pending_safety_count=1)
    assert (outcome.outcome, outcome.reason) == ("DEFERRED", "safety_hold_active")
    fake.send_message.assert_not_called()
    service.repository.defer_for_capacity.assert_called_once()


def test_an_unclear_refusal_fails_the_message_and_checks_the_streak() -> None:
    unclear = ProviderSendResult(
        status="DEFINITIVELY_REJECTED",
        error_category=ErrorCategory.PERMANENT_RECIPIENT_FAILURE,
        error_code="550",
        provider_response="550 5.7.1 Message rejected",
    )
    outcome, service, _, ctx = _send(unclear)
    assert outcome.outcome == "FAILED"
    assert (
        service.repository.finalize_attempt_result.call_args.kwargs["provider_response"]
        == "550 5.7.1 Message rejected"
    )
    streak = service.repository.hold_if_unclear_streak.call_args.kwargs
    assert (streak["mailbox_id"], streak["min_domains"], streak["window_minutes"]) == (
        ctx.mailbox_id,
        3,
        30,
    )
    service.repository.hold_mailbox_for_block.assert_not_called()


def test_a_recipient_policy_refusal_fails_the_message_but_never_holds() -> None:
    policy = ProviderSendResult(
        status="DEFINITIVELY_REJECTED",
        error_category=ErrorCategory.RECIPIENT_POLICY,
        error_code="550",
        provider_response="550 5.7.1 Access denied",
    )
    outcome, service, _, _ = _send(policy)
    assert outcome.outcome == "FAILED"
    service.repository.hold_mailbox_for_block.assert_not_called()
    service.repository.hold_if_unclear_streak.assert_not_called()


# ---------------------------------------------------------------------------
# 15 Dec replay
# ---------------------------------------------------------------------------


class _World:
    """One mailbox. Holds and suppressions as the real code would write them."""

    def __init__(self) -> None:
        self.holds: list[str] = []
        self.suppressed: list[str] = []
        self.provider_calls = 0
        self.outcomes: list[str] = []


def _dsn_arrives(world: _World, report_text: str) -> None:
    sync = object.__new__(ReplySyncService)
    sync.session = MagicMock()
    normalized = MagicMock()
    normalized.delivery_report = _dsn(report_text)
    normalized.provider_message_id = f"dsn-{len(world.outcomes)}"
    bounce = MagicMock()
    bounce.return_value.record.side_effect = lambda **k: world.suppressed.append(
        k["recipient_email"]
    )
    with (
        patch("app.modules.replies.service.enter_worker_scope"),
        patch("app.modules.replies.service.BounceService", bounce),
        patch(
            "app.modules.replies.service.hold_mailbox_for_block",
            side_effect=lambda *a, **k: world.holds.append(k["server_text"]),
        ),
    ):
        sync._record_bounce(
            workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4(), normalized=normalized
        )


def _attempt(world: _World, result: ProviderSendResult) -> str:
    def provider_send(*a, **k):
        world.provider_calls += 1
        return result

    fake = MagicMock()
    fake.capabilities = frozenset()
    fake.send_message.side_effect = provider_send
    ProviderRegistry.register("GMAIL", fake)
    # An active hold raises the mailbox's pending_safety_count (the DB trigger).
    ctx = _ctx(mailbox_pending_safety_count=len(world.holds))
    service = _authorized_service(ctx)
    service.repository.count_sender_block_attempts.return_value = 0
    service.repository.finalize_attempt_result.return_value = None
    service.repository.hold_mailbox_for_block.side_effect = lambda **k: (
        world.holds.append(k["server_text"])
    )
    try:
        with patch(
            "app.modules.sending.service.decrypt_credentials",
            return_value={"access_token": "x"},
        ):
            outcome = service.execute(
                _payload(workspace_id=ctx.workspace_id, message_id=ctx.message_id)
            )
    finally:
        ProviderRegistry.reset()
    world.outcomes.append(outcome.outcome)
    return outcome.outcome


ACCEPTED = ProviderSendResult(status="ACCEPTED", provider_message_id="p")


def test_replay_15_dec_dsn_the_mailbox_stops_at_the_first_69585_and_nobody_is_suppressed() -> (
    None
):
    """50 attempts ~70 s apart. 1-15 delivered. 16-24 were accepted by Gmail and
    came back as 69585 DSNs; 25-50 were refused at SMTP. Today: 9 suppressed,
    26 FAILED, sending went on. Now: the first 69585 DSN holds the mailbox."""
    world = _World()
    smtp_refusal = SmtpProvider._refusal(
        550,
        GMAIL_69585.split(" ", 1)[1],
        default=ErrorCategory.PERMANENT_RECIPIENT_FAILURE,
        error_code="550",
    )
    for n in range(1, 51):
        if n <= 24:
            outcome = _attempt(world, ACCEPTED)
            if n >= 16 and outcome == "SENT":
                _dsn_arrives(world, GMAIL_69585_DSN)
        else:
            _attempt(world, smtp_refusal)

    assert world.outcomes[:16] == ["SENT"] * 16
    assert world.outcomes[16:] == ["DEFERRED"] * 34  # held: nothing more was sent
    assert world.provider_calls == 16
    assert len(world.holds) == 1 and "answer/69585" in world.holds[0]
    assert world.suppressed == []
    assert "FAILED" not in world.outcomes


def test_replay_15_dec_smtp_the_first_69585_refusal_holds_and_requeues() -> None:
    world = _World()
    smtp_refusal = SmtpProvider._refusal(
        550,
        GMAIL_69585.split(" ", 1)[1],
        default=ErrorCategory.PERMANENT_RECIPIENT_FAILURE,
        error_code="550",
    )
    for n in range(1, 51):
        _attempt(world, ACCEPTED if n <= 15 else smtp_refusal)

    assert world.outcomes[:15] == ["SENT"] * 15
    assert world.outcomes[15] == "RETRY_SCHEDULED"  # requeued, not FAILED
    assert world.outcomes[16:] == ["DEFERRED"] * 34
    assert world.provider_calls == 16 and len(world.holds) == 1
    assert world.suppressed == []


# ---------------------------------------------------------------------------
# A hold that cannot be written never undoes the caller's work
# ---------------------------------------------------------------------------


def _db_error(sqlstate: str) -> Exception:
    from sqlalchemy.exc import OperationalError

    orig = Exception("db")
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return OperationalError("INSERT", {}, orig)


def test_guarded_hold_logs_a_failure_and_returns_false(caplog) -> None:
    place = MagicMock(side_effect=_db_error("23503"))
    with caplog.at_level("ERROR"):
        assert (
            blocks.guarded_hold(
                MagicMock(), place, workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4()
            )
            is False
        )
    assert place.call_count == 1
    assert [r.message for r in caplog.records] == ["mailbox_hold_failed"]


def test_guarded_hold_tries_a_deadlock_victim_once_more() -> None:
    place = MagicMock(side_effect=[_db_error("40P01"), True])
    assert blocks.guarded_hold(
        MagicMock(), place, workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4()
    )
    assert place.call_count == 2


def test_a_dsn_sender_block_whose_hold_fails_still_suppresses_nobody(caplog) -> None:
    world = _World()
    sync = object.__new__(ReplySyncService)
    sync.session = MagicMock()
    normalized = MagicMock()
    normalized.delivery_report = _dsn(GMAIL_69585_DSN)
    normalized.provider_message_id = "dsn-x"
    bounce = MagicMock()
    with (
        patch("app.modules.replies.service.enter_worker_scope"),
        patch("app.modules.replies.service.BounceService", bounce),
        patch(
            "app.modules.replies.service.hold_mailbox_for_block",
            side_effect=_db_error("40001"),
        ),
        caplog.at_level("ERROR"),
    ):
        sync._record_bounce(
            workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4(), normalized=normalized
        )
    bounce.return_value.record.assert_not_called()
    assert world.suppressed == []
    assert "mailbox_hold_failed" in [r.message for r in caplog.records]


def test_control_characters_never_reach_the_database() -> None:
    assert safe_response_text("550\x00 5.7.1\x07 x") == "550 5.7.1 x"
    reason = blocks.block_reason("a\x00b")
    assert "\x00" not in reason


# ---------------------------------------------------------------------------
# Controlled test sends (mailboxes/service.py): same text and hold as campaigns
# ---------------------------------------------------------------------------


def _controlled_test(exc: Exception | None):
    """One controlled test send through the real SMTP adapter; the repo is a mock."""
    from app.core.crypto import encrypt_credentials
    from app.modules.mailboxes.repository import MailboxRepository
    from app.modules.mailboxes.service import MailboxService
    from tests.test_smtp_provider import _credential

    ws, mailbox = uuid.uuid4(), uuid.uuid4()
    repo = MagicMock(spec=MailboxRepository)
    repo.get_mailbox.return_value = {
        "id": mailbox, "original_address": "quickicp@gmail.com", "sender_display_name": None,
        "connection_state": "CONNECTED", "health_state": "HEALTHY", "policy_state": "ENABLED",
        "policy_reason": None, "current_connection_generation": 1, "provider": "SMTP",
    }
    repo.is_address_suppressed.return_value = False
    cred = _credential()
    ciphertext, key_id, nonce = encrypt_credentials(
        {"password": cred.pop("password")}, ws, mailbox, "SMTP"
    )
    repo.get_mailbox_connection.return_value = {
        "credential_ciphertext": ciphertext, "nonce": nonce, "encryption_key_id": key_id,
        "expires_at": None, "protected_config": cred,
    }
    provider = SmtpProvider()
    ProviderRegistry.register("SMTP", provider)
    conn = MagicMock() if exc is None else _Conn(exc)
    try:
        with patch.object(provider, "_connect_and_auth", return_value=conn):
            result = MailboxService(repo=repo).send_controlled_test_email(
                workspace_id=ws, user_id=uuid.uuid4(), mailbox_id=mailbox,
                recipient_email="someone@example.com",
            )
    finally:
        ProviderRegistry.reset()
    return result, repo, ws, mailbox


def test_a_blocked_controlled_test_saves_the_text_holds_the_mailbox_and_says_refused() -> None:
    result, repo, ws, mailbox = _controlled_test(
        smtplib.SMTPDataError(550, GMAIL_69585.split(" ", 1)[1].encode())
    )
    saved = repo.update_message_and_attempt_result.call_args.kwargs
    assert saved["status"] == "FAILED"
    assert saved["error_category"] == ErrorCategory.SENDER_BLOCKED
    assert "answer/69585" in saved["provider_response"]
    repo.hold_mailbox_for_block.assert_called_once_with(
        workspace_id=ws, mailbox_id=mailbox, evidence_key=f"test:{result.message_id}",
        server_text=saved["provider_response"],
    )
    assert result.status == "FAILED" and result.error_category == "SENDER_BLOCKED"
    assert result.error_message.startswith(
        "Refused: Your email provider is blocking this mailbox"
    )
    assert "answer/69585" in result.error_message


def test_a_refused_recipient_on_a_controlled_test_saves_the_text_but_never_holds() -> None:
    result, repo, _, _ = _controlled_test(
        smtplib.SMTPRecipientsRefused({"someone@example.com": (550, b"5.1.1 Unknown user or alias")})
    )
    saved = repo.update_message_and_attempt_result.call_args.kwargs
    assert saved["provider_response"] == "550 5.1.1 Unknown user or alias"
    repo.hold_mailbox_for_block.assert_not_called()
    assert result.error_message == (
        "Refused: The recipient address does not exist. "
        "Provider said: 550 5.1.1 Unknown user or alias"
    )


def test_an_accepted_or_unknown_controlled_test_never_holds() -> None:
    accepted, repo, _, _ = _controlled_test(None)
    assert accepted.status == "SENT"
    repo.hold_mailbox_for_block.assert_not_called()

    unknown, repo, _, _ = _controlled_test(smtplib.SMTPServerDisconnected("gone"))
    assert unknown.status == "UNKNOWN_OUTCOME"
    assert unknown.error_message.startswith("Outcome unknown:")
    repo.hold_mailbox_for_block.assert_not_called()


def test_a_controlled_test_hold_that_fails_is_logged_and_the_send_still_reports(caplog) -> None:
    from app.modules.mailboxes.repository import MailboxRepository

    session = MagicMock()
    session.get_bind.return_value.dialect.name = "sqlite"
    with patch.object(blocks, "hold_mailbox_for_block", side_effect=_db_error("23503")), \
            caplog.at_level("ERROR"):
        held = MailboxRepository(session).hold_mailbox_for_block(
            workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4(),
            evidence_key="test:x", server_text=GMAIL_69585,
        )
    assert held is False
    assert [r.message for r in caplog.records] == ["mailbox_hold_failed"]
