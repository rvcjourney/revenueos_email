"""Daily allocator and sending-limit cooldown on real PostgreSQL (migration 0050):
the real roles, grants, RLS and the safety-hold counter trigger."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.db.context import enter_worker_scope
from app.modules.safety.holds_service import hold_kind
from app.modules.safety.limits import hold_mailbox_for_limit, resume_due_limit_holds
from app.modules.scheduler.allocation_service import AllocationService
from app.modules.scheduler.repository import SchedulerRepository
from tests.support.pause_support import add_message, force_status, world
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World

pytestmark = pytest.mark.filterwarnings("ignore")

LIMIT_TEXT = "550 5.4.5 Daily user sending limit exceeded. For more information on Gmail sending limits go to"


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


def allocator_settings(w: World) -> Settings:
    return Settings.current().model_copy(
        update={"allocator_workspace_ids": [w.ws], "allocator_daily_variation": 0.0}
    )


def give_cap(su, w: World, cap: int) -> None:
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, "
        "window_seconds, limit_value, window_kind, min_spacing_seconds, timezone) "
        "VALUES (%s,%s,'MAILBOX','MESSAGE',86400,%s,'CALENDAR_DAY',60,'UTC')",
        [w.ws, w.mailbox_id, cap],
    )


def morning() -> datetime:
    # Seeded campaigns send 09:00-17:00 UTC every day.
    return datetime.now(UTC).replace(hour=8, minute=0, second=0, microsecond=0)


def allocate(session_factory, w: World, now: datetime) -> int:
    with session_factory() as s:
        written = AllocationService(s, allocator_settings(w)).allocate_mailbox(
            workspace_id=w.ws, mailbox_id=w.mailbox_id, now=now
        )
        s.commit()
    return written


def slots(su, w: World) -> dict[uuid.UUID, datetime]:
    rows = su.execute(
        "SELECT id, allocated_at FROM public.messages WHERE workspace_id=%s AND allocated_at IS NOT NULL",
        [w.ws],
    ).fetchall()
    return dict(rows)


def found(session_factory, w: World, at: datetime) -> set[uuid.UUID]:
    with session_factory() as s:
        got = SchedulerRepository(s).find_due_messages(
            limit=500, authoritative_now=at, settings=allocator_settings(w)
        )
        s.rollback()
    return {c.id for c in got if c.workspace_id == w.ws}


def claimable(session_factory, w: World, message: uuid.UUID, at: datetime) -> bool:
    with session_factory() as s:
        result = SchedulerRepository(s).claim_due_message(
            workspace_id=w.ws, message_id=message, authoritative_now=at,
            settings=allocator_settings(w),
        )
        s.rollback()
    return result.claimed


class TestAllocator:
    def test_a_pass_allocates_up_to_the_cap_as_the_worker_role(self, session_factory, su) -> None:
        w = world(su, members=5)
        give_cap(su, w, 3)
        msgs = [add_message(su, w, i, due_at=morning() - timedelta(days=1)) for i in range(5)]

        assert allocate(session_factory, w, morning()) == 3
        got = slots(su, w)
        assert len(got) == 3 and set(got) <= set(msgs)
        start = morning().replace(hour=9)
        assert all(start <= at < start.replace(hour=17) for at in got.values())
        # A second pass the same day adds nothing: the day's budget is allocated.
        assert allocate(session_factory, w, morning() + timedelta(minutes=5)) == 0
        send_on = su.execute(
            "SELECT DISTINCT send_on FROM public.messages WHERE workspace_id=%s AND send_on IS NOT NULL",
            [w.ws],
        ).fetchall()
        assert send_on == [(morning().date(),)]

    def test_only_the_allocated_slot_is_claimable(self, session_factory, su) -> None:
        w = world(su, members=3)
        give_cap(su, w, 1)
        msgs = [add_message(su, w, i, due_at=morning() - timedelta(days=1)) for i in range(3)]
        allocate(session_factory, w, morning())
        (chosen, at), = slots(su, w).items()
        others = set(msgs) - {chosen}

        assert found(session_factory, w, at - timedelta(minutes=1)) == set()  # not before its slot
        assert found(session_factory, w, at + timedelta(minutes=1)) == {chosen}
        assert claimable(session_factory, w, chosen, at + timedelta(minutes=1))
        for other in others:  # due, but without a slot: never claimed in allocator mode
            assert not claimable(session_factory, w, other, at + timedelta(minutes=1))

        # A slot missed by more than the grace (a pause, a hold) is never sent late.
        late = at + timedelta(minutes=Settings.current().allocator_claim_grace_minutes + 1)
        assert found(session_factory, w, late) == set()
        assert not claimable(session_factory, w, chosen, late)

    def test_legacy_mode_ignores_allocations(self, session_factory, su) -> None:
        w = world(su, members=1)
        message = add_message(su, w, 0, due_at=morning() - timedelta(days=1))
        with session_factory() as s:
            got = SchedulerRepository(s).find_due_messages(limit=500, authoritative_now=morning(),
                                                           settings=Settings.current())
            s.rollback()
        assert message in {c.id for c in got}

    def test_a_paused_campaign_is_neither_allocated_nor_claimed(self, session_factory, su) -> None:
        w = world(su, members=2)
        give_cap(su, w, 5)
        msgs = [add_message(su, w, i, due_at=morning() - timedelta(days=1)) for i in range(2)]
        allocate(session_factory, w, morning())
        at = max(slots(su, w).values())
        force_status(su, w, "PAUSED")

        assert allocate(session_factory, w, morning() + timedelta(minutes=1)) == 0
        assert found(session_factory, w, at) == set()
        assert not any(claimable(session_factory, w, m, at) for m in msgs)

    def test_discovery_names_only_listed_workspaces_with_unallocated_work(self, session_factory, su) -> None:
        w, other = world(su, members=1), world(su, members=1)
        add_message(su, w, 0, due_at=morning() - timedelta(days=1))
        add_message(su, other, 0, due_at=morning() - timedelta(days=1))
        with session_factory() as s:
            pairs = SchedulerRepository(s).find_allocator_mailboxes(settings=allocator_settings(w), now=morning())
            s.rollback()
        assert (w.ws, w.mailbox_id) in pairs
        assert all(ws != other.ws for ws, _ in pairs)


def hold(su, w: World, identity: str, reason: str, created: datetime, status: str = "ACTIVE") -> uuid.UUID:
    hold_id = uuid.uuid4()
    su.execute(
        "INSERT INTO public.safety_holds (id, workspace_id, source_work_identity, target_kind, "
        "target_mailbox_id, status, reason, created_at, resolved_at) "
        "VALUES (%s,%s,%s,'MAILBOX',%s,%s,%s,%s,%s)",
        [hold_id, w.ws, identity, w.mailbox_id, status, reason, created,
         created + timedelta(hours=1) if status == "RESOLVED" else None],
    )
    return hold_id


def run_resume(session_factory, w: World, now: datetime) -> int:
    with session_factory() as s:
        enter_worker_scope(s, workspace_id=w.ws, role_name="app_worker_general")
        n = resume_due_limit_holds(s, workspace_id=w.ws, now=now)
        s.commit()
    return n


def hold_row(su, hold_id: uuid.UUID):
    return su.execute(
        "SELECT status, resume_at FROM public.safety_holds WHERE id=%s", [hold_id]
    ).fetchone()


def pending(su, w: World) -> int:
    return su.execute(
        "SELECT pending_safety_count FROM public.mailboxes WHERE id=%s", [w.mailbox_id]
    ).fetchone()[0]


class TestLimitHold:
    def test_the_existing_live_5_4_5_block_hold_resumes_by_itself(self, session_factory, su) -> None:
        """The hold on live today: identity auto-block:..., reason with the 5.4.5 text."""
        w = world(su, members=1)
        force_status(su, w, "PAUSED")
        created = datetime.now(UTC) - timedelta(hours=30)
        reason = f"Your email provider blocked this mailbox ... Provider said: {LIMIT_TEXT}"
        assert hold_kind(f"auto-block:{w.mailbox_id}:x", reason) == "SENDING_LIMIT"
        h = hold(su, w, f"auto-block:{w.mailbox_id}:attempt-1", reason, created)
        assert pending(su, w) == 1

        # Before the 24 hours are up it only shows when it will resume.
        assert run_resume(session_factory, w, created + timedelta(hours=23)) == 0
        assert hold_row(su, h) == ("ACTIVE", created + timedelta(hours=24))

        assert run_resume(session_factory, w, datetime.now(UTC)) == 1
        assert hold_row(su, h)[0] == "RESOLVED"
        assert pending(su, w) == 0
        # Resuming the mailbox never restarts a paused campaign.
        status = su.execute("SELECT status FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0]
        assert status == "PAUSED"

    def test_a_real_block_still_waits_for_a_person(self, session_factory, su) -> None:
        w = world(su, members=1)
        h = hold(su, w, f"auto-block:{w.mailbox_id}:a",
                 "Provider said: 550 5.7.1 Message rejected. See https://support.google.com/mail/answer/69585",
                 datetime.now(UTC) - timedelta(days=3))
        assert run_resume(session_factory, w, datetime.now(UTC)) == 0
        assert hold_row(su, h) == ("ACTIVE", None)

    def test_repeats_double_the_wait_then_need_a_person(self, session_factory, su) -> None:
        w = world(su, members=1)
        now = datetime.now(UTC)
        # Two earlier limit holds in the last 14 days -> 24h x 4 = 96h (the maximum).
        for i, days in enumerate((10, 6)):
            hold(su, w, f"auto-limit:{w.mailbox_id}:old{i}", "limit", now - timedelta(days=days), status="RESOLVED")
        third = hold(su, w, f"auto-limit:{w.mailbox_id}:third", "limit", now - timedelta(hours=1))
        run_resume(session_factory, w, now)
        assert hold_row(su, third) == ("ACTIVE", now - timedelta(hours=1) + timedelta(hours=96))

        # A fourth would wait 192h, past the 96h maximum: a person must release it.
        su.execute("UPDATE public.safety_holds SET status='RESOLVED', resolved_at=now() WHERE id=%s", [third])
        with session_factory() as s:
            enter_worker_scope(s, workspace_id=w.ws, role_name="app_worker_send")
            assert hold_mailbox_for_limit(
                s, workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="fourth",
                server_text=LIMIT_TEXT, now=now,
            )
            s.commit()
        fourth = su.execute(
            "SELECT status, resume_at, reason FROM public.safety_holds WHERE source_work_identity=%s",
            [f"auto-limit:{w.mailbox_id}:fourth"],
        ).fetchone()
        assert fourth[0] == "ACTIVE" and fourth[1] is None and "a person must release" in fourth[2]
        assert run_resume(session_factory, w, now + timedelta(days=30)) == 0

    @pytest.mark.parametrize("role", ["app_worker_send", "app_worker_general"])
    def test_the_roles_that_place_holds_can_set_resume_at(self, session_factory, su, role) -> None:
        w = world(su, members=1)
        now = datetime.now(UTC)
        with session_factory() as s:
            enter_worker_scope(s, workspace_id=w.ws, role_name=role)
            assert hold_mailbox_for_limit(
                s, workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="e",
                server_text=LIMIT_TEXT, now=now,
            )
            # A second refusal while held places nothing new.
            assert not hold_mailbox_for_limit(
                s, workspace_id=w.ws, mailbox_id=w.mailbox_id, evidence_key="f",
                server_text=LIMIT_TEXT, now=now,
            )
            s.commit()
        row = su.execute(
            "SELECT resume_at FROM public.safety_holds WHERE workspace_id=%s", [w.ws]
        ).fetchall()
        assert row == [(now + timedelta(hours=24),)]
        assert pending(su, w) == 1

    def test_another_workspace_cannot_resume_this_hold(self, session_factory, su) -> None:
        mine, theirs = world(su, members=1), world(su, members=1)
        h = hold(su, mine, f"auto-limit:{mine.mailbox_id}:x", "limit", datetime.now(UTC) - timedelta(days=2))
        with session_factory() as s:
            enter_worker_scope(s, workspace_id=theirs.ws, role_name="app_worker_general")
            assert resume_due_limit_holds(s, workspace_id=mine.ws, now=datetime.now(UTC)) == 0
            s.commit()
        assert hold_row(su, h)[0] == "ACTIVE"

    def test_allocation_columns_are_not_writable_by_the_api_role(self, session_factory, su) -> None:
        w = world(su, members=1)
        message = add_message(su, w, 0, due_at=morning())
        from sqlalchemy.exc import DBAPIError

        with pytest.raises(DBAPIError):
            with session_factory() as s:
                s.execute(text("SET LOCAL ROLE app_api"))
                s.execute(text("SELECT set_config('app.workspace_id', :w, true)"), {"w": str(w.ws)})
                s.execute(text("UPDATE public.messages SET allocated_at = now() WHERE id = :id"), {"id": str(message)})


# --- the send path with a calendar-day cap, and a 5.4.5 refusal (0050 constraint) ---

def _ready_to_send(su, w: World) -> uuid.UUID:
    message = add_message(su, w, 0, due_at=datetime.now(UTC) - timedelta(minutes=5))
    give_cap(su, w, 50)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "INSERT INTO public.mailbox_connections (workspace_id, mailbox_id, generation, auth_mechanism, "
        "credential_ciphertext, encryption_key_id, nonce) "
        "SELECT workspace_id, id, current_connection_generation, 'OAUTH', decode('01', 'hex'), 'k1', "
        "decode('000102030405060708090a0b', 'hex') FROM public.mailboxes WHERE id=%s ON CONFLICT DO NOTHING",
        [w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")
    return message


class TestSendPath:
    def test_an_accepted_send_debits_todays_calendar_bucket(self, session_factory, su) -> None:
        from tests.test_campaign_pause_safety_real_db import _claim, _execute, fake_provider

        w = world(su, members=1)
        message = _ready_to_send(su, w)
        outcome = _execute(session_factory, su, _claim(session_factory, w, message, datetime.now(UTC)),
                           fake_provider())
        assert outcome.outcome == "SENT", outcome.reason
        row = su.execute(
            "SELECT s.window_kind, s.bucket_start_at, s.bucket_end_at, s.authorized_at "
            "FROM public.capacity_debit_scopes s WHERE s.workspace_id=%s", [w.ws]
        ).fetchone()
        kind, start, end, at = row
        assert kind == "CALENDAR_DAY" and start <= at < end and end - start == timedelta(days=1)
        assert start.astimezone(UTC).time().hour == 0  # the policy's timezone is UTC here

    def test_a_5_4_5_refusal_is_saved_as_a_sending_limit_and_holds_the_mailbox(self, session_factory, su) -> None:
        from app.modules.mailboxes.providers.base import ErrorCategory, ProviderSendResult
        from tests.test_campaign_pause_safety_real_db import _claim, _execute, fake_provider

        w = world(su, members=1)
        message = _ready_to_send(su, w)
        provider = fake_provider()
        provider.send_message.return_value = ProviderSendResult(
            status="DEFINITIVELY_REJECTED", error_category=ErrorCategory.SENDING_LIMIT,
            error_code="550", provider_response=LIMIT_TEXT,
        )
        outcome = _execute(session_factory, su, _claim(session_factory, w, message, datetime.now(UTC)), provider)

        assert (outcome.outcome, outcome.reason) == ("RETRY_SCHEDULED", "SENDING_LIMIT")
        assert su.execute(
            "SELECT error_category FROM public.message_attempts WHERE message_id=%s", [message]
        ).fetchone()[0] == "SENDING_LIMIT"
        assert su.execute(
            "SELECT status, hold_reason, retry_count FROM public.messages WHERE id=%s", [message]
        ).fetchone() == ("RETRY_SCHEDULED", "sending_limit", 0)
        held = su.execute(
            "SELECT source_work_identity, resume_at IS NOT NULL FROM public.safety_holds WHERE workspace_id=%s",
            [w.ws],
        ).fetchall()
        assert len(held) == 1 and held[0][0].startswith("auto-limit:") and held[0][1]
        assert pending(su, w) == 1
