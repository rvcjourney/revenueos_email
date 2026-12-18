"""Sample previews and just-in-time generation end to end on a real, throwaway
PostgreSQL (pgserver, all migrations), with a scripted fake model: no network,
no paid calls, never the live database.

Regression (2026-12-17): in an engine v2 workspace the preview batch replaced its
own rows with the workspace's recent emails, so the first one read
`audience_member_id` from a recent-email row (NoSuchColumnError) and the whole
batch failed as generation_unavailable.
"""

# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.modules.personalization.budget import AllowAllLimiter
from app.modules.personalization.fake_model import FakeModel
from app.modules.personalization.jit import GenerationRunner, RunnerConfig
from app.modules.personalization.previews import PreviewRunner
from app.modules.personalization.repository import (
    GenerationDb,
    PersonalizationRepository,
)
from app.modules.personalization.service import PersonalizationService
from app.modules.personalization.text_utils import html_to_text
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import CONFIG, FROZEN, World, seed_world
from tests.test_engine_v2 import OBJECTIVE, PERSON, ScriptedModel, SiteResearch, _engine

pytestmark = pytest.mark.filterwarnings("ignore")

V2_CONFIG = {**OBJECTIVE, "engine": "v2"}
THIN_SITE = "https://thin.example.in"
MAILBOX_NAME = "Naitik Shah"  # the mailbox's sender name: never a sign-off
BROKEN_SITE = "https://broken.example.in"


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        host = urlsplit(value).hostname
        print(f"\n[real_db] throwaway PostgreSQL host: {host}")
        assert host in ("127.0.0.1", "localhost", None), host  # None: unix socket
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1])
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


class Research:
    """Website text for everyone, none for THIN_SITE, and an unexpected error
    (not a model or database error) for BROKEN_SITE."""

    def research(self, *, workspace_id: Any, company_website: Any):
        if company_website == BROKEN_SITE:
            raise ValueError("unexpected data for this lead")
        return (
            SiteResearch(text="") if company_website == THIN_SITE else SiteResearch()
        ).outcome


class StepFakeModel(FakeModel):
    """v1 fake that opens each step with another lead fact, as a real writer
    would (the stock fake repeats its opening, which v1 rightly rejects)."""

    def default_output(self, request):
        n = (request.step_position - 1) % max(1, len(request.facts))
        return super().default_output(
            replace(request, facts=request.facts[n:] + request.facts[:n])
        )


def _service(model: Any) -> PersonalizationService:
    return PersonalizationService(
        model=model, research=Research(), min_facts=2, engine_v2=_engine()
    )


def _v2_config(sign_off: str | None) -> dict:
    product = {k: v for k, v in V2_CONFIG["product"].items() if k != "sign_off"}
    if sign_off is not None:
        product["sign_off"] = sign_off
    return {**V2_CONFIG, "product": product}


def _seed_batch(
    su,
    engine: str,
    websites: list[str],
    *,
    config: dict | None = None,
    recent: bool = True,
) -> tuple[World, uuid.UUID, list]:
    """A DRAFT campaign with 3 email steps, one person per website, a PENDING
    sample per person and step, a named mailbox and (v2, `recent`) an earlier
    workspace email."""
    v2 = engine == "v2"
    w = seed_world(
        su,
        running=False,
        enroll_first=False,
        members=len(websites),
        config=config or (V2_CONFIG if v2 else CONFIG),
        frozen=PERSON if v2 else FROZEN,
    )
    su.execute(
        "UPDATE mailboxes SET sender_display_name = %s WHERE id = %s",
        [MAILBOX_NAME, w.mailbox_id],
    )
    su.execute("SET session_replication_role = replica")
    step3 = uuid.uuid4()
    for sid, pos, kind, extra in (
        (
            uuid.uuid4(),
            4,
            "WAIT",
            ", wait_duration_minutes) VALUES (%s,%s,%s,%s,%s,%s, 4320)",
        ),
        (
            step3,
            5,
            "EMAIL",
            ", email_subject, email_body_html) VALUES (%s,%s,%s,%s,%s,%s, 'Last note for {{company}}', '<p>Hi {{first_name}},</p><p>Last note from me on outbound prospecting.</p><p>Would you be open to a quick conversation?</p>')",
        ),
    ):
        su.execute(
            "INSERT INTO sequence_steps (id, workspace_id, sequence_id, campaign_id, position, kind"
            + extra,
            [sid, w.ws, w.sequence_id, w.campaign_id, pos, kind],
        )
    for member, site in zip(w.member_ids, websites, strict=True):
        su.execute(
            "UPDATE campaign_audience_members SET frozen_variables = frozen_variables"
            " || jsonb_build_object('company_website', %s::text) WHERE id = %s",
            [site, member],
        )
    if v2 and recent:
        su.execute(
            """INSERT INTO messages (id, workspace_id, purpose, campaign_id, enrollment_id,
                   sequence_id, step_id, mailbox_id, address_id, status, rendered_at,
                   content_subject, content_body_html, content_digest, renderer_version,
                   frozen_destination, frozen_sender_address)
               VALUES (%s,%s,'CAMPAIGN',%s,%s,%s,%s,%s,%s,'PLANNED', now(),
                   'An older email', '<p>Hi Sam, an older email body.</p>', %s, 2,
                   'sam@older.test', 'sender@acme.test')""",
            [
                uuid.uuid4(),
                w.ws,
                w.campaign_id,
                uuid.uuid4(),
                w.sequence_id,
                w.step1,
                w.mailbox_id,
                w.address_ids[0],
                "a" * 64,
            ],
        )
    batch = uuid.uuid4()
    for member, lead in zip(w.member_ids, w.lead_ids, strict=True):
        for step in (w.step1, w.step2, step3):
            su.execute(
                """INSERT INTO personalization_previews (workspace_id, campaign_id, batch_id,
                       audience_member_id, lead_id, step_id, config_digest, created_by,
                       expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s, now() + interval '7 days')""",
                [w.ws, w.campaign_id, batch, member, lead, step, "e" * 64, w.manager],
            )
    su.execute("SET session_replication_role = origin")
    return w, batch, [w.step1, w.step2, step3]


def _run_batch(session_factory, w: World, batch: uuid.UUID, model: Any):
    runner = PreviewRunner(
        db=GenerationDb(session_factory, w.ws),
        service=_service(model),
        rpm=AllowAllLimiter(),
        max_attempts=2,
        daily_preview_cap=1000,
    )
    return runner.run_batch(
        workspace_id=w.ws, campaign_id=w.campaign_id, batch_id=batch
    )


def _previews(su, batch: uuid.UUID) -> dict[tuple, tuple]:
    rows = su.execute(
        """SELECT p.audience_member_id, ss.position, p.state, p.subject, p.body_html,
                  p.failure_codes, p.tags
           FROM personalization_previews p JOIN sequence_steps ss ON ss.id = p.step_id
           WHERE p.batch_id = %s""",
        [batch],
    ).fetchall()
    return {(r[0], r[1]): r[2:] for r in rows}


@pytest.mark.parametrize("engine", ["v2", "v1"])
def test_three_people_three_steps_every_sample_is_written(
    session_factory, su, engine
) -> None:
    sites = ["https://a.example.in", THIN_SITE, "https://c.example.in"]
    w, batch, _ = _seed_batch(su, engine, sites)
    model = ScriptedModel() if engine == "v2" else StepFakeModel()

    summary = _run_batch(session_factory, w, batch, model)

    rows = _previews(su, batch)
    assert len(rows) == 9
    assert summary.ok == 9 and summary.failed == 0, summary
    for (_, position), (state, subject, body, codes, _) in rows.items():
        assert state == "OK" and subject and body and codes is None, (position, codes)
    if engine == "v2":
        thin = rows[(w.member_ids[1], 1)][4]
        assert thin["thin"] == "approved" and thin["angle"] == "thin-persona", thin


def _run_send(session_factory, su, *, config: dict, website: str):
    """generate_chunk for one PLANNED first email of a RUNNING v2 campaign whose
    mailbox has a sender name. Returns (summary, generation row, message row)."""
    frozen = {**PERSON, "company_website": website}
    w = seed_world(su, config=config, frozen=frozen)  # RUNNING, message PLANNED
    now = datetime.now(UTC)
    su.execute(
        "UPDATE mailboxes SET sender_display_name = %s WHERE id = %s",
        [MAILBOX_NAME, w.mailbox_id],
    )
    su.execute(
        "UPDATE messages SET due_at = %s, anchor_at = %s WHERE id = %s",
        [now + timedelta(minutes=30), now, w.message1_id],
    )
    gid = uuid.uuid4()
    su.execute(
        """INSERT INTO message_generations (id, workspace_id, campaign_id, sequence_id,
               step_id, enrollment_id, message_id, state, max_attempts, next_attempt_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'PENDING',3,%s)""",
        [
            gid,
            w.ws,
            w.campaign_id,
            w.sequence_id,
            w.step1,
            w.enrollment_id,
            w.message1_id,
            now - timedelta(minutes=1),
        ],
    )
    runner = GenerationRunner(
        db=GenerationDb(session_factory, w.ws),
        service=_service(ScriptedModel()),
        rpm=AllowAllLimiter(),
        config=RunnerConfig(
            lease_seconds=300,
            chunk_size=10,
            max_transient_errors=3,
            daily_generation_cap=100,
        ),
    )
    summary = runner.run_chunk(
        workspace_id=w.ws, campaign_id=w.campaign_id, lease_owner="t"
    )
    generation = su.execute(
        "SELECT state, tags FROM message_generations WHERE id = %s", [gid]
    ).fetchone()
    message = su.execute(
        "SELECT status, content_subject, content_body_html, accepted_at"
        " FROM messages WHERE id = %s",
        [w.message1_id],
    ).fetchone()
    return summary, generation, message


def test_send_path_v2_writes_and_saves_the_message_without_sending(
    session_factory, su
) -> None:
    summary, (state, tags), (status, subject, body, accepted) = _run_send(
        session_factory, su, config=V2_CONFIG, website="https://a.example.in"
    )

    assert summary.generated == 1 and summary.failed == 0, summary
    assert state == "SUCCEEDED" and tags["angle"], (state, tags)
    assert subject and body
    assert status == "SCHEDULED" and accepted is None  # handed over, not sent


@pytest.mark.parametrize(
    ("sign_off", "expected"),
    [
        ("Regards,\nQuickICP", "Regards,\nQuickICP"),  # the live config's text
        ("Thanks,\nPriya at QuickICP", "Thanks,\nPriya at QuickICP"),  # from config
        (None, "Regards,\nQuickICP"),  # missing: "Regards," + the product name
    ],
)
@pytest.mark.parametrize("website", ["https://a.example.in", THIN_SITE])
def test_sample_and_real_email_end_with_the_same_sign_off(
    session_factory, su, sign_off, expected, website
) -> None:
    config = _v2_config(sign_off)
    w, batch, _ = _seed_batch(su, "v2", [website], config=config)
    _run_batch(session_factory, w, batch, ScriptedModel())
    sample = _previews(su, batch)[(w.member_ids[0], 1)]
    summary, (_, tags), (_, _, sent_body, _) = _run_send(
        session_factory, su, config=config, website=website
    )

    assert sample[0] == "OK" and summary.generated == 1, (sample, summary)
    thin = website == THIN_SITE
    assert (sample[4].get("thin") == "approved") is thin
    assert (tags.get("thin") == "approved") is thin
    for body in (sample[2], sent_body):
        text = html_to_text(body).rstrip()
        assert text.endswith(expected), text[-120:]
        assert MAILBOX_NAME not in text and "Naitik" not in body


def test_v2_with_no_earlier_emails_completes_every_sample(session_factory, su) -> None:
    w, batch, _ = _seed_batch(
        su,
        "v2",
        ["https://a.example.in", THIN_SITE, "https://c.example.in"],
        recent=False,
    )
    assert not su.execute(
        "SELECT 1 FROM messages WHERE workspace_id = %s", [w.ws]
    ).fetchone()

    summary = _run_batch(session_factory, w, batch, ScriptedModel())

    states = [v[0] for v in _previews(su, batch).values()]
    assert states == ["OK"] * 9 and summary.ok == 9, (states, summary)


def test_one_person_with_bad_data_fails_alone(session_factory, su, caplog) -> None:
    w, batch, _ = _seed_batch(
        su, "v2", ["https://a.example.in", BROKEN_SITE, "https://c.example.in"]
    )

    summary = _run_batch(session_factory, w, batch, ScriptedModel())

    rows = _previews(su, batch)
    bad = w.member_ids[1]
    assert rows[(bad, 1)][0] == "FAILED" and rows[(bad, 1)][3] == ["internal_error"]
    assert all(rows[(bad, p)][3] == ["previous_step_failed"] for p in (3, 5))
    others = [v for (m, _), v in rows.items() if m != bad]
    assert len(others) == 6 and all(v[0] == "OK" for v in others)
    assert summary.ok == 6 and summary.failed == 3
    assert "Unexpected error generating a sample" in caplog.text
    assert "unexpected data for this lead" in caplog.text  # the traceback is logged


def test_a_database_error_for_one_person_rolls_back_and_the_batch_goes_on(
    session_factory, su, monkeypatch
) -> None:
    w, batch, steps = _seed_batch(
        su, "v2", ["https://a.example.in", "https://b.example.in"]
    )
    bad_member = w.member_ids[0]
    bad_ids = {
        r[0]
        for r in su.execute(
            "SELECT id FROM personalization_previews WHERE batch_id=%s"
            " AND audience_member_id=%s AND step_id=%s",
            [batch, bad_member, steps[0]],
        )
    }
    real_finish = PersonalizationRepository.finish_preview

    def finish_preview(self, **kw):
        real_finish(self, **kw)
        if kw["state"] == "OK" and kw["preview_id"] in bad_ids:
            self.session.execute(text("SELECT 1/0"))  # a real Postgres error

    monkeypatch.setattr(PersonalizationRepository, "finish_preview", finish_preview)

    summary = _run_batch(session_factory, w, batch, ScriptedModel())

    rows = _previews(su, batch)
    # The OK write was rolled back with the error; only the failure is stored.
    assert rows[(bad_member, 1)][:2] == ("FAILED", None)
    assert rows[(bad_member, 1)][3] == ["internal_error"]
    assert all(v[0] == "OK" for (m, _), v in rows.items() if m != bad_member)
    assert summary.ok == 3 and summary.failed == 3


# -- E2e: approved follow-ups, the same in samples and real sending -------------

ONE_APPROVED = {
    **V2_CONFIG,
    "product": {
        **V2_CONFIG["product"],
        "thin_emails": V2_CONFIG["product"]["thin_emails"][:1],
    },
}


def _send_follow_up(session_factory, su, *, config, earlier_body, earlier_tags):
    """generate_chunk for email 2 of a RUNNING v2 campaign whose email 1 is
    written but NOT sent yet (SCHEDULED), with `earlier_tags` on its generation.
    Returns (summary, generation state, tags, failure code)."""
    w = seed_world(su, config=config, frozen={**PERSON, "company_website": THIN_SITE})
    now = datetime.now(UTC)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE messages SET status = 'SCHEDULED', rendered_at = now(), due_at = now() + interval '1 day', anchor_at = now(), frozen_destination = 'lead0@target0.test', frozen_sender_address = 'sender@acme.test',"
        " content_subject = 'Email one', content_body_html = %s,"
        " content_digest = %s, renderer_version = 2 WHERE id = %s",
        [earlier_body, "b" * 64, w.message1_id],
    )
    su.execute(
        """INSERT INTO message_generations (id, workspace_id, campaign_id, sequence_id,
               step_id, enrollment_id, message_id, state, max_attempts, next_attempt_at,
               completed_at, tags)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'SUCCEEDED',3, now(), now(), %s)""",
        [
            uuid.uuid4(),
            w.ws,
            w.campaign_id,
            w.sequence_id,
            w.step1,
            w.enrollment_id,
            w.message1_id,
            psycopg.types.json.Jsonb(earlier_tags) if earlier_tags else None,
        ],
    )
    message2 = uuid.uuid4()
    su.execute(
        """INSERT INTO messages (id, workspace_id, purpose, campaign_id, enrollment_id,
               sequence_id, step_id, mailbox_id, address_id, status, due_at, anchor_at)
           VALUES (%s,%s,'CAMPAIGN',%s,%s,%s,%s,%s,%s,'PLANNED',%s,%s)""",
        [
            message2,
            w.ws,
            w.campaign_id,
            w.enrollment_id,
            w.sequence_id,
            w.step2,
            w.mailbox_id,
            w.address_ids[0],
            now + timedelta(minutes=30),
            now - timedelta(days=3),
        ],  # the 2-day wait is over
    )
    su.execute(
        "UPDATE campaign_enrollments SET next_step_id = %s, next_sequence_position = 3"
        " WHERE id = %s",
        [w.step2, w.enrollment_id],
    )
    gid = uuid.uuid4()
    su.execute(
        """INSERT INTO message_generations (id, workspace_id, campaign_id, sequence_id,
               step_id, enrollment_id, message_id, state, max_attempts, next_attempt_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'PENDING',3,%s)""",
        [
            gid,
            w.ws,
            w.campaign_id,
            w.sequence_id,
            w.step2,
            w.enrollment_id,
            message2,
            now - timedelta(minutes=1),
        ],
    )
    su.execute("SET session_replication_role = origin")
    runner = GenerationRunner(
        db=GenerationDb(session_factory, w.ws),
        service=_service(ScriptedModel()),
        rpm=AllowAllLimiter(),
        config=RunnerConfig(
            lease_seconds=300,
            chunk_size=10,
            max_transient_errors=3,
            daily_generation_cap=100,
        ),
    )
    summary = runner.run_chunk(
        workspace_id=w.ws, campaign_id=w.campaign_id, lease_owner="t"
    )
    state, tags, code = su.execute(
        "SELECT state, tags, failure_code FROM message_generations WHERE id = %s", [gid]
    ).fetchone()
    return summary, state, tags, code


def test_follow_ups_are_approved_emails_never_repeated_in_samples(
    session_factory, su
) -> None:
    w, batch, _ = _seed_batch(su, "v2", ["https://a.example.in", THIN_SITE])
    model = ScriptedModel()
    _run_batch(session_factory, w, batch, model)
    rows = _previews(su, batch)
    assert model.count("first_email_blanks") == 1  # only the RICH person's email 1
    for member in w.member_ids:
        tags = [rows[(member, p)][4] for p in (1, 3, 5)]
        assert all(rows[(member, p)][0] == "OK" for p in (1, 3, 5))
        assert [t.get("approved_why") for t in tags[1:]] == ["follow_up", "follow_up"]
        keys = [t.get("approved_key") for t in tags if t.get("approved_key")]
        assert len(keys) == len(set(keys)), keys  # never the same one twice
    # Email 1 of the THIN person was approved: it counts too.
    assert rows[(w.member_ids[1], 1)][4]["approved_why"] == "thin"


def test_samples_and_real_sending_pick_the_same_follow_up(session_factory, su) -> None:
    w, batch, _ = _seed_batch(su, "v2", [THIN_SITE])
    _run_batch(session_factory, w, batch, ScriptedModel())
    rows = _previews(su, batch)
    first, second = rows[(w.member_ids[0], 1)], rows[(w.member_ids[0], 3)]

    summary, state, tags, _ = _send_follow_up(
        session_factory,
        su,
        config=V2_CONFIG,
        earlier_body=first[2],
        earlier_tags=first[4],
    )
    assert summary.generated == 1 and state == "SUCCEEDED", summary
    assert tags["approved_key"] == second[4]["approved_key"] != first[4]["approved_key"]
    # An older email 1 without a key is matched by its opening: the same choice.
    _, state, old, _ = _send_follow_up(
        session_factory, su, config=V2_CONFIG, earlier_body=first[2], earlier_tags=None
    )
    assert state == "SUCCEEDED" and old["approved_key"] == second[4]["approved_key"]


def test_no_unused_approved_email_fails_with_a_visible_code(
    session_factory, su
) -> None:
    w, batch, _ = _seed_batch(su, "v2", [THIN_SITE], config=ONE_APPROVED)
    _run_batch(session_factory, w, batch, ScriptedModel())
    rows = _previews(su, batch)
    member = w.member_ids[0]
    assert rows[(member, 1)][0] == "OK"
    assert rows[(member, 3)][0] == "FAILED"
    assert rows[(member, 3)][3] == ["no_unused_approved_email"]

    summary, state, _, code = _send_follow_up(
        session_factory,
        su,
        config=ONE_APPROVED,
        earlier_body=rows[(member, 1)][2],
        earlier_tags=rows[(member, 1)][4],
    )
    assert state == "FAILED" and code == "no_unused_approved_email", (summary, state)


def test_v2_samples_and_emails_have_no_preheader(session_factory, su) -> None:
    w, batch, _ = _seed_batch(su, "v2", ["https://a.example.in", THIN_SITE])
    su.execute(
        "UPDATE sequence_steps SET email_preheader = 'Grow your dealer network efficiently'"
        " WHERE campaign_id = %s AND kind = 'EMAIL'",
        [w.campaign_id],
    )
    _run_batch(session_factory, w, batch, ScriptedModel())
    bodies = [v[2] for v in _previews(su, batch).values()]
    assert len(bodies) == 6 and not any("Grow your dealer" in b for b in bodies)
    assert not any("display:none" in b.replace(" ", "") for b in bodies)


# -- E2-6: email 1 from an approved template, the same in samples and sending ----


def test_a_sample_and_the_real_email_1_are_the_same_template_email(
    session_factory, su
) -> None:
    site = "https://a.example.in"
    w, batch, _ = _seed_batch(su, "v2", [site], recent=False)
    _run_batch(session_factory, w, batch, ScriptedModel())
    sample = _previews(su, batch)[(w.member_ids[0], 1)]
    summary, (state, tags), (_, subject, body, _) = _run_send(
        session_factory, su, config=V2_CONFIG, website=site
    )

    assert sample[0] == "OK" and state == "SUCCEEDED", (sample, summary)
    assert sample[4]["template_key"] == tags["template_key"] == "3A"
    # The same email; only the greeting's first name differs between the worlds.
    assert sample[1] == subject
    assert sample[2].split("</p>", 1)[1] == body.split("</p>", 1)[1]
    assert sample[4]["blanks"] == tags["blanks"]


def test_templates_rotate_and_a_colleague_gets_another_one_from_the_db(
    session_factory, su
) -> None:
    from app.modules.personalization.first_email import company_key

    w, batch, _ = _seed_batch(su, "v2", ["https://a.example.in"])
    # The workspace's earlier email (renderer 2) was template 3A for a colleague
    # at the same company: its generation's tags say so.
    older, enrollment = su.execute(
        "SELECT id, enrollment_id FROM messages"
        " WHERE workspace_id = %s AND content_subject = 'An older email'",
        [w.ws],
    ).fetchone()
    su.execute("SET session_replication_role = replica")
    su.execute(
        """INSERT INTO message_generations (id, workspace_id, campaign_id, sequence_id,
               step_id, enrollment_id, message_id, state, max_attempts,
               next_attempt_at, tags)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'PENDING',3, now(), %s::jsonb)""",
        [
            uuid.uuid4(),
            w.ws,
            w.campaign_id,
            w.sequence_id,
            w.step1,
            enrollment,
            older,
            json.dumps(
                {"template_key": "3A", "company_key": company_key(PERSON["company"])}
            ),
        ],
    )
    su.execute("SET session_replication_role = origin")
    _run_batch(session_factory, w, batch, ScriptedModel())
    sample = _previews(su, batch)[(w.member_ids[0], 1)]

    assert sample[0] == "OK", sample
    assert sample[4]["template_key"] == "3B"  # 3A: used last, and by a colleague
