"""Automatic mailbox protection on a REAL PostgreSQL, as the real roles.

The evaluator reads as `app_worker_general` and writes as `app_worker_sync`; people
list and release holds as `app_api`. Row-level security, column grants and the
safety-counter trigger are all enforced. Nothing here touches a shared database.
"""

# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.main import app
from app.modules.safety.evaluator import MailboxSafetyEvaluator
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def scalar(su, sql: str, params: list | None = None):
    return su.execute(sql, params or []).fetchone()[0]


def add_sent(su, w: World, *, sent: int, bounced: int, age: timedelta = timedelta(hours=1),
             mailbox_id: uuid.UUID | None = None) -> None:
    """`sent` emails accepted `age` ago from the mailbox, `bounced` of them with a BOUNCED event."""
    mailbox = mailbox_id or w.mailbox_id
    accepted = NOW - age
    su.execute("SET session_replication_role = replica")
    for i in range(sent):
        message = uuid.uuid4()
        su.execute(
            """INSERT INTO public.messages
               (id, workspace_id, purpose, campaign_id, enrollment_id, sequence_id, step_id,
                mailbox_id, address_id, status, due_at, anchor_at, accepted_at, rendered_at,
                content_subject, content_body_html, content_digest, frozen_destination,
                frozen_sender_address)
               VALUES (%s,%s,'CAMPAIGN',%s,%s,%s,%s,%s,%s,'SENT',%s,%s,%s,%s,
                       'Hello','<p>Hi</p>',%s,'lead@target.test','sender@acme.test')""",
            [message, w.ws, w.campaign_id, uuid.uuid4(), w.sequence_id, w.step1, mailbox,
             w.address_ids[0], accepted, accepted, accepted, accepted, "a" * 64],
        )
        if i < bounced:
            su.execute(
                """INSERT INTO public.message_events
                   (workspace_id, message_id, kind, bounce_type, source, first_occurred_at, last_occurred_at)
                   VALUES (%s,%s,'BOUNCED','HARD','test',%s,%s)""",
                [w.ws, message, accepted, accepted],
            )
    su.execute("SET session_replication_role = origin")


def new_mailbox(su, w: World) -> uuid.UUID:
    mailbox_id = uuid.uuid4()
    su.execute(
        "INSERT INTO public.mailboxes (id, workspace_id, provider, original_address) VALUES (%s,%s,'SMTP',%s)",
        [mailbox_id, w.ws, f"other-{mailbox_id.hex[:6]}@acme.test"],
    )
    return mailbox_id


def evaluate(session_factory, w: World, mailbox_id=None, now: datetime = NOW):
    with session_factory() as session:
        result = MailboxSafetyEvaluator(session).evaluate(
            workspace_id=w.ws, mailbox_id=mailbox_id or w.mailbox_id, now=now
        )
        session.commit()
    return result


def holds(su, w: World, mailbox_id=None, status: str | None = None):
    sql = "SELECT source_work_identity, status, reason FROM public.safety_holds WHERE workspace_id=%s AND target_mailbox_id=%s"
    params: list = [w.ws, mailbox_id or w.mailbox_id]
    if status:
        sql += " AND status=%s"
        params.append(status)
    return su.execute(sql + " ORDER BY created_at", params).fetchall()


def pending(su, w: World, mailbox_id=None) -> int:
    return scalar(
        su, "SELECT pending_safety_count FROM public.mailboxes WHERE workspace_id=%s AND id=%s",
        [w.ws, mailbox_id or w.mailbox_id],
    )


class TestEvaluator:
    def test_a_critical_bounce_rate_holds_the_mailbox(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)  # 10%

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.level, result.held) == (40, 4, "CRITICAL", True)
        [(identity, status, reason)] = holds(su, w)
        assert identity.startswith(f"auto-bounce:{w.mailbox_id}:2026-03-10T")
        assert status == "ACTIVE" and "10.0%" in reason and "4 of 40" in reason
        assert pending(su, w) == 1  # the send gate reads this counter

    def test_a_held_mailbox_is_reported_to_the_send_gate(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)

        evaluate(session_factory, w)

        # gates.check_safety_holds refuses to send when this is above zero.
        assert pending(su, w) > 0

    @pytest.mark.parametrize(
        ("sent", "bounced", "why"),
        [
            (19, 19, "too few sends for the rate to mean anything"),
            (100, 5, "exactly 5% is not above the threshold"),
            (100, 3, "a warning level, not critical"),
            (100, 0, "no bounces"),
        ],
    )
    def test_it_leaves_a_mailbox_alone_below_the_threshold(self, su, session_factory, sent, bounced, why):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=sent, bounced=bounced)

        result = evaluate(session_factory, w)

        assert result.held is False, why
        assert holds(su, w) == [] and pending(su, w) == 0

    def test_just_above_five_percent_is_held(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=100, bounced=6)

        assert evaluate(session_factory, w).held is True

    def test_sends_older_than_seven_days_do_not_count(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=30, bounced=30, age=timedelta(days=8))  # a bad old list
        add_sent(su, w, sent=100, bounced=0)

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.held) == (100, 0, False)

    def test_repeating_it_places_one_hold(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)

        first = evaluate(session_factory, w)
        second = evaluate(session_factory, w, now=NOW + timedelta(minutes=5))

        assert (first.held, second.held) == (True, False)
        assert len(holds(su, w)) == 1 and pending(su, w) == 1

    def test_an_unreleased_hold_from_yesterday_is_not_doubled_today(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)

        again = evaluate(session_factory, w, now=NOW + timedelta(days=1))

        assert again.held is False
        assert len(holds(su, w)) == 1 and pending(su, w) == 1

    def test_only_the_affected_mailbox_is_held(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        healthy = new_mailbox(su, w)
        add_sent(su, w, sent=40, bounced=4)
        add_sent(su, w, sent=60, bounced=0, mailbox_id=healthy)

        evaluate(session_factory, w)
        evaluate(session_factory, w, mailbox_id=healthy)

        assert len(holds(su, w)) == 1
        assert holds(su, w, healthy) == [] and pending(su, w, healthy) == 0

    def test_another_workspaces_sends_are_not_counted(self, su, session_factory):
        mine = seed_world(su, running=False, members=1)
        theirs = seed_world(su, running=False, members=1)
        add_sent(su, theirs, sent=40, bounced=40)
        add_sent(su, mine, sent=40, bounced=0)

        result = evaluate(session_factory, mine)

        assert (result.sent, result.bounced, result.held) == (40, 0, False)
        assert holds(su, theirs) == []

    def test_a_mailbox_with_no_sends_is_fine(self, su, session_factory):
        w = seed_world(su, running=False, members=1)

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.level, result.held) == (0, 0, None, False)


class TestReleaseAndEvaluateTogether:
    def _release(self, su, w: World, at: datetime) -> None:
        su.execute(
            "UPDATE public.safety_holds SET status='RESOLVED', resolved_at=%s WHERE workspace_id=%s",
            [at, w.ws],
        )

    def test_after_a_release_only_new_sends_count_and_old_numbers_never_re_hold(
        self, su, session_factory
    ):
        """A person who releases a hold is not overridden by the numbers they
        already looked at, today or tomorrow."""
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)
        self._release(su, w, NOW + timedelta(hours=1))
        assert pending(su, w) == 0

        same_day = evaluate(session_factory, w, now=NOW + timedelta(hours=3))
        next_day = evaluate(session_factory, w, now=NOW + timedelta(days=1))

        assert (same_day.sent, same_day.held) == (0, False)
        assert next_day.held is False
        assert pending(su, w) == 0

    def test_a_resync_hold_released_by_sync_does_not_reset_the_window(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        su.execute(
            """INSERT INTO public.safety_holds
               (workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason, resolved_at)
               VALUES (%s,%s,'MAILBOX',%s,'RESOLVED','resync done',%s)""",
            [w.ws, f"resync:{w.mailbox_id}:1", w.mailbox_id, NOW - timedelta(minutes=30)],
        )

        result = evaluate(session_factory, w)

        assert (result.sent, result.held) == (40, True)

    def test_it_fires_again_the_same_day_after_five_new_sends(self, su, session_factory):
        """15 Dec: released at 8/22, then 28 more failed with no second hold."""
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)
        self._release(su, w, NOW + timedelta(hours=1))

        add_sent(su, w, sent=4, bounced=4, age=-timedelta(hours=2))
        too_few = evaluate(session_factory, w, now=NOW + timedelta(hours=3))
        add_sent(su, w, sent=1, bounced=0, age=-timedelta(hours=2))
        enough = evaluate(session_factory, w, now=NOW + timedelta(hours=3, minutes=5))

        assert (too_few.sent, too_few.held) == (4, False)
        assert (enough.sent, enough.bounced, enough.held) == (5, 4, True)
        assert len(holds(su, w)) == 2 and len(holds(su, w, status="ACTIVE")) == 1
        assert pending(su, w) == 1
        [(_, _, reason)] = holds(su, w, status="ACTIVE")
        assert "since the last release" in reason


@pytest.fixture()
def client_as(session_factory):
    def make(w: World, user: uuid.UUID, role: str) -> TestClient:
        def override_db():
            with session_factory() as session:
                session.execute(text("SET LOCAL ROLE app_api"))
                session.execute(
                    text("SELECT set_config('app.user_id', :u, true), set_config('app.workspace_id', :w, true)"),
                    {"u": str(user), "w": str(w.ws)},
                )
                yield session
                session.commit()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
            workspace_id=w.ws, user_id=user, role_code=role
        )
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def held_world(su, session_factory) -> tuple[World, uuid.UUID]:
    w = seed_world(su, running=False, members=1)
    add_sent(su, w, sent=40, bounced=4)
    evaluate(session_factory, w)
    hold_id = scalar(su, "SELECT id FROM public.safety_holds WHERE workspace_id=%s", [w.ws])
    return w, hold_id


def holds_url(w: World, mailbox_id=None) -> str:
    return f"/api/v1/workspaces/{w.ws}/mailboxes/{mailbox_id or w.mailbox_id}/safety-holds"


class TestHoldEndpoints:
    def test_a_member_can_see_why_the_mailbox_is_held(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.member, "MEMBER").get(holds_url(w))

        assert response.status_code == 200, response.text
        [hold] = response.json()
        assert hold["id"] == str(hold_id)
        assert hold["kind"] == "HIGH_BOUNCE_RATE" and hold["status"] == "ACTIVE"
        assert "10.0%" in hold["reason"]

    def test_a_manager_releases_the_hold_and_it_is_audited(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{hold_id}/release")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "RESOLVED" and response.json()["resolved_at"]
        assert pending(su, w) == 0  # the mailbox can send again
        assert holds(su, w, status="ACTIVE") == []
        audit = su.execute(
            "SELECT actor_kind, actor_id, action, target_type, target_id, after_state "
            "FROM public.audit_events WHERE workspace_id=%s AND action='mailbox.safety_hold_released'",
            [w.ws],
        ).fetchall()
        assert len(audit) == 1
        kind, actor, _, target_type, target, state = audit[0]
        assert (kind, actor, target_type, target) == ("USER", w.manager, "mailbox", w.mailbox_id)
        assert state["hold_id"] == str(hold_id) and state["kind"] == "HIGH_BOUNCE_RATE"

    def test_the_listing_is_empty_after_the_release(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)
        client = client_as(w, w.manager, "MANAGER")
        client.post(f"{holds_url(w)}/{hold_id}/release")

        assert client.get(holds_url(w)).json() == []

    def test_releasing_twice_is_harmless_and_audited_once(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)
        client = client_as(w, w.manager, "MANAGER")

        first = client.post(f"{holds_url(w)}/{hold_id}/release")
        second = client.post(f"{holds_url(w)}/{hold_id}/release")

        assert (first.status_code, second.status_code) == (200, 200)
        assert second.json()["status"] == "RESOLVED"
        assert scalar(
            su, "SELECT count(*) FROM public.audit_events WHERE workspace_id=%s AND action='mailbox.safety_hold_released'",
            [w.ws],
        ) == 1
        assert pending(su, w) == 0

    def test_a_member_cannot_release(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.member, "MEMBER").post(f"{holds_url(w)}/{hold_id}/release")

        assert response.status_code == 403
        assert pending(su, w) == 1

    def test_an_unknown_hold_is_a_404(self, su, session_factory, client_as):
        w, _ = held_world(su, session_factory)

        response = client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{uuid.uuid4()}/release")

        assert response.status_code == 404

    def test_a_hold_cannot_be_released_through_another_mailbox_or_workspace(self, su, session_factory, client_as):
        mine, hold_id = held_world(su, session_factory)
        theirs = seed_world(su, running=False, members=1)

        # Their manager, their workspace, my hold id on their mailbox.
        wrong_mailbox = client_as(theirs, theirs.manager, "MANAGER").post(
            f"{holds_url(theirs)}/{hold_id}/release"
        )
        # Their manager reaching for my mailbox.
        wrong_workspace = client_as(theirs, theirs.manager, "MANAGER").post(
            f"{holds_url(theirs, mine.mailbox_id)}/{hold_id}/release"
        )

        assert (wrong_mailbox.status_code, wrong_workspace.status_code) == (404, 404)
        assert pending(su, mine) == 1 and len(holds(su, mine, status="ACTIVE")) == 1

    def test_listing_an_unknown_mailbox_is_a_404(self, su, session_factory, client_as):
        w = seed_world(su, running=False, members=1)

        assert client_as(w, w.manager, "MANAGER").get(holds_url(w, uuid.uuid4())).status_code == 404


class TestSenderBlockHoldsAsTheSendWorker:
    """0049: the send worker (app_worker_send) places a sender-block hold and reads
    the streak, under RLS, and the counter trigger stops the mailbox."""

    def _dsn_bounces(self, su, w: World, destinations: list[str], detail: str) -> None:
        at = datetime.now(UTC) - timedelta(minutes=5)
        su.execute("SET session_replication_role = replica")
        for destination in destinations:
            message = uuid.uuid4()
            su.execute(
                """INSERT INTO public.messages
                   (id, workspace_id, purpose, campaign_id, enrollment_id, sequence_id, step_id,
                    mailbox_id, address_id, status, due_at, anchor_at, accepted_at, rendered_at,
                    content_subject, content_body_html, content_digest, frozen_destination,
                    frozen_sender_address)
                   VALUES (%s,%s,'CAMPAIGN',%s,%s,%s,%s,%s,%s,'SENT',%s,%s,%s,%s,
                           'Hello','<p>Hi</p>',%s,%s,'sender@acme.test')""",
                [message, w.ws, w.campaign_id, uuid.uuid4(), w.sequence_id, w.step1, w.mailbox_id,
                 w.address_ids[0], at, at, at, at, "a" * 64, destination],
            )
            su.execute(
                """INSERT INTO public.message_events
                   (workspace_id, message_id, kind, bounce_type, bounce_code, source, detail,
                    first_occurred_at, last_occurred_at)
                   VALUES (%s,%s,'BOUNCED','HARD','5.7.1','DSN',%s,%s,%s)""",
                [w.ws, message, detail, at, at],
            )
        su.execute("SET session_replication_role = origin")

    def test_send_worker_holds_once_and_the_counter_stops_the_mailbox(self, su, session_factory):
        from app.modules.sending.repository import SendingRepository

        w = seed_world(su, running=False, members=1)
        with session_factory() as session:
            repo = SendingRepository(session)
            first = repo.hold_mailbox_for_block(
                workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="attempt-1",
                server_text="550 5.7.1 Message rejected ... answer/69585",
            )
            second = repo.hold_mailbox_for_block(
                workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="attempt-2",
                server_text="again",
            )
            session.commit()

        assert (first, second) == (True, False)
        [(identity, status, reason)] = holds(su, w)
        assert identity == f"auto-block:{w.mailbox_id}:attempt-1" and status == "ACTIVE"
        assert reason.startswith("Your email provider is blocking this mailbox")
        assert pending(su, w) == 1

    def test_unclear_dsns_from_three_domains_hold_two_do_not(self, su, session_factory):
        from app.modules.sending.repository import SendingRepository

        w = seed_world(su, running=False, members=1)
        self._dsn_bounces(su, w, ["a@one.in", "b@two.in"], "550 5.7.1 Message rejected")
        self._dsn_bounces(su, w, ["c@three.in"], "550 5.1.1 Unknown user or alias")  # clear: not counted

        def streak() -> bool:
            with session_factory() as session:
                held = SendingRepository(session).hold_if_unclear_streak(
                    workspace_id=w.ws, mailbox_id=w.mailbox_id, window_minutes=30, min_domains=3,
                )
                session.commit()
            return held

        assert streak() is False and pending(su, w) == 0
        self._dsn_bounces(su, w, ["d@four.in"], "550 5.7.1 Message rejected")
        assert streak() is True and pending(su, w) == 1

    def _sending_test_message(self, su):
        w = seed_world(su, running=False, members=1, enroll_first=True)
        message, attempt = w.message1_id, uuid.uuid4()
        su.execute("SET session_replication_role = replica")
        su.execute(
            """UPDATE public.messages SET status='SENDING', due_at=now(), anchor_at=now(),
               rendered_at=now(), content_subject='Hello', content_body_html='<p>Hi</p>',
               content_digest=%s, frozen_destination='lead0@target0.test',
               frozen_sender_address='sender@acme.test' WHERE id=%s""",
            ["a" * 64, message],
        )
        su.execute(
            """INSERT INTO public.message_attempts (id, workspace_id, message_id, mailbox_id, ordinal,
               invocation_owner, credential_generation, authorization_deadline, dispatch_generation,
               started_at)
               VALUES (%s,%s,%s,%s,1,'api_test_send',1,now()+interval '1 minute',1,
                       now()-interval '1 minute')""",
            [attempt, w.ws, message, w.mailbox_id],
        )
        su.execute("SET session_replication_role = origin")
        return w, message, attempt

    def test_a_controlled_test_saves_the_text_and_holds_under_the_api_scope(
        self, su, session_factory
    ):
        """The test-send endpoint runs inside an API transaction (app_api plus the
        workspace context); its result write and hold switch to app_worker_send,
        which 0049 granted provider_response and safety_holds INSERT."""
        from app.db.context import enter_api_scope
        from app.modules.mailboxes.repository import MailboxRepository

        w, message, attempt = self._sending_test_message(su)
        reply = "550 5.7.1 Message rejected ... https://support.google.com/mail/answer/69585"

        with session_factory() as session:
            enter_api_scope(session, user_id=w.owner, workspace_id=w.ws)
            repo = MailboxRepository(session)
            repo.update_message_and_attempt_result(
                workspace_id=w.ws, message_id=message, attempt_id=attempt, status="FAILED",
                evidence_state="REJECTED", error_category="SENDER_BLOCKED", error_code="550",
                provider_response=reply,
            )
            assert repo.hold_mailbox_for_block(
                workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key=f"test:{message}",
                server_text=reply,
            ) is True
            session.commit()

        assert scalar(
            su, "SELECT provider_response FROM public.message_attempts WHERE id=%s", [attempt]
        ) == reply
        [(identity, status, reason)] = holds(su, w)
        assert identity == f"auto-block:{w.mailbox_id}:test:{message}" and status == "ACTIVE"
        assert "answer/69585" in reason
        assert pending(su, w) == 1

    def test_an_unknown_controlled_test_is_saved_as_not_complete(self, su, session_factory):
        from app.db.context import enter_api_scope
        from app.modules.mailboxes.repository import MailboxRepository

        w, message, attempt = self._sending_test_message(su)
        with session_factory() as session:
            enter_api_scope(session, user_id=w.owner, workspace_id=w.ws)
            MailboxRepository(session).update_message_and_attempt_result(
                workspace_id=w.ws, message_id=message, attempt_id=attempt,
                status="UNKNOWN_OUTCOME", evidence_state="UNKNOWN",
                error_category="TEMPORARY_PROVIDER_ERROR", error_code="timeout",
            )
            session.commit()
        assert su.execute(
            "SELECT evidence_state, completed_at FROM public.message_attempts WHERE id=%s",
            [attempt],
        ).fetchone() == ("UNKNOWN", None)

    def test_a_2000_character_server_reply_still_places_the_hold_on_both_paths(
        self, su, session_factory
    ):
        """safety_holds.reason is CHECKed to 1-500 characters; the server's words
        are cut to fit, never the hold."""
        from app.db.context import enter_worker_scope
        from app.modules.safety import blocks
        from app.modules.sending.repository import SendingRepository

        reply = "550-5.7.1 Message rejected\x00 answer/69585 " + "x" * 2000
        w = seed_world(su, running=False, members=1)
        with session_factory() as session:  # SMTP path, send worker role
            assert SendingRepository(session).hold_mailbox_for_block(
                workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="long", server_text=reply,
            ) is True
            session.commit()
        [(_, _, reason)] = holds(su, w)
        assert 1 <= len(reason) <= 500 and "answer/69585" in reason and reason.endswith("again.")

        other = seed_world(su, running=False, members=1)
        with session_factory() as session:  # DSN path, reply-sync bounce role
            enter_worker_scope(session, workspace_id=other.ws, role_name="app_worker_general")
            assert blocks.guarded_hold(
                session,
                lambda: blocks.hold_mailbox_for_block(
                    session, workspace_id=other.ws, mailbox_id=other.mailbox_id,
                    evidence_key="dsn:long", server_text=reply,
                ),
                workspace_id=other.ws, mailbox_id=other.mailbox_id,
            ) is True
            session.commit()
        [(_, _, reason)] = holds(su, other)
        assert 1 <= len(reason) <= 500
        assert pending(su, other) == 1

    def test_a_failed_hold_is_logged_and_keeps_the_rest_of_the_transaction(
        self, su, session_factory, caplog
    ):
        from sqlalchemy import text as sql

        from app.modules.sending.repository import SendingRepository

        w = seed_world(su, running=False, members=1)
        with session_factory() as session:
            repo = SendingRepository(session)
            repo.count_sender_block_attempts(workspace_id=w.ws, message_id=uuid.uuid4())
            placed = repo.hold_mailbox_for_block(  # no such mailbox: the FK refuses it
                workspace_id=w.ws, mailbox_id=uuid.uuid4(), evidence_key="x", server_text="y",
            )
            still_usable = session.execute(sql("SELECT 1")).scalar_one()
            session.commit()

        assert placed is False and still_usable == 1
        assert any(r.message == "mailbox_hold_failed" for r in caplog.records)
        assert holds(su, w) == []
