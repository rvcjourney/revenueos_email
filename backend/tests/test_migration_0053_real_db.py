"""0053 on a real, throwaway PostgreSQL (pgserver): the objective size check goes
from 16384 to 32768 bytes, existing rows are kept, and the file runs twice.
Never the live database."""

# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
from __future__ import annotations

import json

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from tests.support.real_pg import MIGRATIONS, _migration_sql, throwaway_database
from tests.support.real_seed import seed_world

pytestmark = pytest.mark.filterwarnings("ignore")
CHECK = "campaign_sequences_personalization_config_check"


def _config_of(size: int) -> str:
    """A JSON object whose text form is about `size` bytes."""
    return json.dumps({"objective": "x" * (size - 20)})


def _set(conn, sequence_id, size: int) -> None:
    conn.execute(
        "UPDATE campaign_sequences SET personalization_config = %s::jsonb WHERE id = %s",
        [_config_of(size), sequence_id],
    )


def test_0053_widens_the_check_keeps_rows_and_runs_twice() -> None:
    sql = _migration_sql(MIGRATIONS / "0053_personalization_config_32k.sql")
    with (
        throwaway_database(up_to=52) as uri,
        psycopg.connect(uri, autocommit=True) as conn,
    ):
        w = seed_world(conn, running=False)
        conn.execute("SET session_replication_role = replica")  # no guard trigger
        _set(conn, w.sequence_id, 16_000)  # a row under the old limit
        with pytest.raises(psycopg.errors.CheckViolation):
            _set(conn, w.sequence_id, 20_000)

        conn.execute(sql)
        conn.execute(sql)  # safe to run twice

        (definition,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
            [CHECK],
        ).fetchone()
        assert "32768" in definition and "jsonb_typeof" in definition
        (kept,) = conn.execute(
            "SELECT octet_length(personalization_config::text) FROM campaign_sequences"
            " WHERE id = %s",
            [w.sequence_id],
        ).fetchone()
        assert 15_900 < kept < 16_100
        _set(conn, w.sequence_id, 20_000)
        with pytest.raises(psycopg.errors.CheckViolation):
            _set(conn, w.sequence_id, 33_000)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE campaign_sequences SET personalization_config = '[1]'::jsonb"
                " WHERE id = %s",
                [w.sequence_id],
            )
