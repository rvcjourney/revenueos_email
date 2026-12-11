"""The reconcile sweep must not loop on messages it can never settle, against a
REAL throwaway PostgreSQL (pgserver, local temp dir; never Supabase). Nothing is
ever sent: an SMTP mailbox cannot be looked up, so the provider is never called."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.modules.sending.reconciliation_service import ReconciliationService
from tests.support.pause_support import add_message, msg, today_at, world
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import _insert

pytestmark = pytest.mark.filterwarnings("ignore")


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


def unknown_with_attempt(su, w, i: int, meta: dict) -> uuid.UUID:
    now = today_at(10)
    mid = add_message(su, w, i, status="UNKNOWN_OUTCOME", due_at=now - timedelta(hours=1))
    su.execute("SET session_replication_role = replica")  # skip the connection FK
    su.execute("UPDATE public.messages SET rfc_message_id=%s WHERE id=%s", [f"<u{i}@acme.test>", mid])
    _insert(
        su,
        "message_attempts",
        id=uuid.uuid4(),
        workspace_id=w.ws,
        message_id=mid,
        mailbox_id=w.mailbox_id,
        ordinal=1,
        invocation_owner="test",
        credential_generation=1,
        authorization_deadline=datetime.now(UTC) + timedelta(minutes=5),
        dispatch_generation=1,
        evidence_state="UNKNOWN",
        reconciliation_metadata=meta,
    )
    su.execute("SET session_replication_role = origin")
    return mid


def audits(su, mid: uuid.UUID) -> int:
    return su.execute(
        "SELECT count(*) FROM public.audit_events WHERE target_id=%s", [mid]
    ).fetchone()[0]


def test_smtp_unknown_outcome_is_audited_once_and_never_reselected(session_factory, su) -> None:
    w = world(su, members=2)
    fresh = unknown_with_attempt(su, w, 0, {})
    gave_up = unknown_with_attempt(su, w, 1, {"lookup_result": "gave_up", "check_count": 20})

    results = []
    for _ in range(3):
        session = session_factory()
        try:
            results.append(
                ReconciliationService(session).reconcile_unknown_messages(workspace_id=w.ws)
            )
        finally:
            session.close()

    assert [r["unsupported"] for r in results] == [1, 0, 0]
    assert audits(su, fresh) == 1
    assert audits(su, gave_up) == 0
    # Left unconfirmed, never re-sent.
    assert msg(su, fresh)["status"] == "UNKNOWN_OUTCOME"
    assert msg(su, gave_up)["status"] == "UNKNOWN_OUTCOME"
