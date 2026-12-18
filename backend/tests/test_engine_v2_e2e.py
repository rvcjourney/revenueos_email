"""E2e (prompt e2-5): fixes from the first real v2 samples. Offline: a scripted
fake model, no network, no database.

B  follow-ups are approved emails (thin_emails), never one already written for
   the person (by key; older emails by opening), persona first, then any other,
   least recently used first; none left -> no_unused_approved_email.
C  a lead fact must be concrete; address lines are no fact; vague or own-industry
   buyers, and a search place contradicted by the question, are hard problems.
D  no preheader in v2 (v1 unchanged).
"""

from __future__ import annotations

import pytest

from app.modules.personalization import dry_run
from app.modules.personalization.config_schema import (
    PersonalizationConfig,
    ThinEmail,
)
from app.modules.personalization.engine_v2 import (
    WRITER_SYSTEM_PROMPT,
    CheckContext,
    NoApprovedEmailLeft,
    approved_key,
    check_draft,
    hard_problems,
    pick_approved,
    pick_fact,
    recent_from,
)
from app.modules.personalization.evidence import (
    build_pack,
    is_address,
    is_concrete,
    score_line,
)
from app.modules.personalization.ports import PreviousEmail
from app.modules.personalization.version import ENGINE_V2_PROMPT_VERSION
from tests.test_engine_v2 import (
    KAVACH_BODY,
    OBJECTIVE,
    PRODUCT,
    PROSPECTS,
    THIN_EMAILS,
    ScriptedModel,
    SiteResearch,
    _config,
    _ctx,
    _inputs,
    _kavach,
    _kavach_ctx,
    _service,
)

IDEAS_LINE = (
    "Certified and trained technical support team to help you transform your "
    "product development idea into reality"
)
PRESSURE_LINE = "30+ years of expertise in high pressure water jetting systems"
ADDRESS = "Plot No. 45, GIDC Estate, Vatva, Ahmedabad, Gujarat 382445, India"


def test_prompt_version_is_e2_5() -> None:
    assert ENGINE_V2_PROMPT_VERSION == "e2-5"


# -- C: concrete lead facts ----------------------------------------------------


@pytest.mark.parametrize("line", [IDEAS_LINE, IDEAS_LINE.title()])
def test_a_marketing_line_is_no_fact_in_any_case(line: str) -> None:
    assert not is_concrete(line, "Ideas Design Solutions")
    assert score_line(line, "Ideas Design Solutions") is None


def test_thirty_years_stays_a_size_fact_and_an_address_is_no_fact() -> None:
    assert score_line(PRESSURE_LINE, "PressureJet Systems")[0] == "SIZE"
    assert is_address(ADDRESS) and score_line(ADDRESS, "PressureJet Systems") is None


@pytest.mark.parametrize(
    "line",
    [
        "We provide quality solutions and services to our customers.",
        "Serving customers and clients across many businesses.",
        "Our Technical Support Team delivers Quality Solutions.",
        "Certified and awarded for excellence.",
    ],
)
def test_generic_lines_are_not_concrete(line: str) -> None:
    assert score_line(line, "Acme Tools") is None


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("Acme makes closed-die crankshafts for tractor makers.", "CUSTOMERS"),
        ("We supply 14 OEMs across India.", "CUSTOMERS"),
        ("We are hiring sales engineers for our new Pune plant.", "GROWTH"),
        ("Launching a new range of borewell pumps.", "GROWTH"),
    ],
)
def test_concrete_lines_keep_their_type(line: str, kind: str) -> None:
    assert score_line(line, "Acme")[0] == kind


def test_certified_is_never_growth() -> None:
    rated = score_line("ISO 9001 certified plant in Rajkot since 1995.", "Acme")
    assert rated is not None and rated[0] == "SIZE"


def _fixture(fid: str) -> dict:
    return next(p for p in PROSPECTS if p["id"] == fid)


def _pack(fid: str):
    p = _fixture(fid)
    return build_pack(
        p["person"]["company"], [tuple(x) for x in p["pages"]], "2026-12-18"
    )


def test_real_ideas_design_is_thin_and_gets_an_approved_email() -> None:
    assert _pack("real-ideas-design").level == "THIN"
    rows = _dry_rows(["real-ideas-design", "real-thin-no-site"])
    assert all(r["path"] == "approved thin email" and r["cost_rs"] == 0 for r in rows)


def test_real_pressurejet_writes_from_thirty_years_not_the_address() -> None:
    pack = _pack("real-pressurejet")
    fact = pick_fact(pack.facts)
    assert pack.level == "BASIC" and fact.type == "SIZE" and "30+ years" in fact.text
    assert not any("382445" in f.text for f in pack.facts)
    (row,) = _dry_rows(["real-pressurejet"])
    assert row["tags"]["fact_type"] == "SIZE" and row["facts_used"]


def _dry_rows(ids: list[str]) -> list[dict]:
    from tests.test_engine_v2 import _engine

    return dry_run.run_v2(
        [_fixture(i) for i in ids],
        PRODUCT,
        model=ScriptedModel(),
        engine=_engine(),
        max_rs=10,
    )


# -- C: buyers, search and question -------------------------------------------


@pytest.mark.parametrize(
    "buyers",
    [
        "buyers of precision engineering solutions",
        "manufacturers seeking innovative solutions",
        "manufacturers",
    ],
)
def test_vague_their_buyers_is_a_hard_problem(buyers: str) -> None:
    check = check_draft(_kavach(buyers=buyers), _kavach_ctx())
    assert "vague_buyers" in check.codes, check.hard


def test_a_specific_buyer_type_passes() -> None:
    assert check_draft(_kavach(buyers="factories"), _kavach_ctx()).hard == ()


def test_an_own_industry_search_is_a_hard_problem() -> None:
    body = [
        *KAVACH_BODY[:2],
        'With QuickICP, you type "manufacturers in industrial machinery in Pune" '
        "and get the names.",
        KAVACH_BODY[3],
    ]
    ctx = _kavach_ctx()
    ctx = CheckContext(**{**ctx.__dict__, "own_industry": ("industrial", "machinery")})
    check = check_draft(_kavach(body, buyers="factories"), ctx)
    assert "own_industry_buyers" in check.codes, check.hard


def test_the_real_place_contradiction_is_a_hard_problem() -> None:
    """Lead in Ahmedabad, Gujarat; search in Surat; question outside Gujarat."""
    body = [
        "Your team supplies 14 OEMs across India. Who is next?",
        "A plant may be adding a second line this year and still buy from others.",
        'With QuickICP, you type "purchase heads at auto component makers in Surat" '
        "and get names.",
        "Which city outside Gujarat would you like to reach first?",
    ]
    ctx = _ctx(fact="We supply 14 OEMs across India.", city="Ahmedabad")
    codes = {c for c, _ in hard_problems(body, ctx)}
    assert "search_contradicts_question" in codes
    fine = [*body[:3], "Which city would you like to reach first?"]
    assert "search_contradicts_question" not in {c for c, _ in hard_problems(fine, ctx)}
    for word in ("beyond", "other than", "apart from"):
        q = [*body[:3], f"Which city {word} Gujarat comes next?"]
        assert "search_contradicts_question" in {c for c, _ in hard_problems(q, ctx)}


def test_the_writer_prompt_says_the_new_rules() -> None:
    assert (
        "never says outside, beyond, other than or apart from" in WRITER_SYSTEM_PROMPT
    )
    assert "one specific customer type" in WRITER_SYSTEM_PROMPT


# -- B: which approved email ---------------------------------------------------


def _emails() -> list[ThinEmail]:
    return [ThinEmail.model_validate(e) for e in THIN_EMAILS]


def _thin_ctx(**kw) -> CheckContext:
    return _ctx(fact="", **kw)


def test_pick_approved_persona_first_then_any_other_then_none() -> None:
    emails = _emails()
    persona = emails[0].personas[0]
    mine = [e for e in emails if persona in e.personas]
    others = [e for e in emails if persona not in e.personas]
    used: list[tuple[str | None, str]] = []
    picked = []
    for _ in range(len(emails)):
        email, how = pick_approved(emails, persona, _thin_ctx(), used)
        picked.append((email, how))
        used.append((approved_key(email), email.body))
    assert [e for e, _ in picked[: len(mine)]] == mine
    assert {h for _, h in picked[: len(mine)]} == {"persona"}
    assert {id(e) for e, _ in picked[len(mine) :]} == {id(e) for e in others}
    assert pick_approved(emails, persona, _thin_ctx(), used) is None


def test_an_older_email_without_a_key_is_matched_by_its_opening() -> None:
    emails = _emails()
    persona = emails[0].personas[0]
    first, _ = pick_approved(emails, persona, _thin_ctx())
    sent_text = f"Hi Ravi,\n{first.body}\nRegards,\nQuickICP"
    again, _ = pick_approved(emails, persona, _thin_ctx(), [(None, sent_text)])
    assert again is not first


def test_least_recently_used_first() -> None:
    emails = _emails()
    persona = emails[0].personas[0]
    mine = [e for e in emails if persona in e.personas]
    assert len(mine) >= 2
    # The first was used just now, the second long ago: an unused one wins; with
    # only those two, the one used longer ago wins.
    recent = tuple(recent_from(e.subject, e.body) for e in mine[:2])
    choice, _ = pick_approved(mine[:2], persona, _thin_ctx(recent=recent))
    assert choice is mine[1]


def test_a_follow_up_makes_no_ai_call_and_counts_email_one() -> None:
    model = ScriptedModel()
    service = _service(model, research=SiteResearch(text=""))
    one = service.attempt(_inputs())
    assert one.tags["approved_why"] == "thin"
    previous = PreviousEmail(
        one.subject, dry_run.html_to_text(one.body_html), "thin-persona", (), (), 3
    )
    two = service.attempt(
        _inputs(
            step_position=2,
            previous=previous,
            earlier=((one.tags["approved_key"], previous.body_text),),
        )
    )
    assert model.v2_calls == [] and two.tags["approved_why"] == "follow_up"
    assert two.tags["approved_key"] != one.tags["approved_key"]
    assert two.subject == one.subject  # the thread's subject


def test_no_approved_email_left_fails_with_a_clear_code() -> None:
    only = THIN_EMAILS[:1]
    service = _service(ScriptedModel())
    key = approved_key(ThinEmail.model_validate(only[0]))
    previous = PreviousEmail("S", "Hi, x", "x", (), (), 3)
    with pytest.raises(NoApprovedEmailLeft) as err:
        service.attempt(
            _inputs(
                objective=_config(thin_emails=only),
                step_position=2,
                previous=previous,
                earlier=((key, "Hi, x"),),
            )
        )
    assert err.value.code == "no_unused_approved_email" and err.value.permanent


def test_no_approved_emails_configured_fails_every_follow_up() -> None:
    with pytest.raises(NoApprovedEmailLeft):
        _service(ScriptedModel()).attempt(
            _inputs(
                objective=_config(thin_emails=[]),
                step_position=2,
                previous=PreviousEmail("S", "Hi, x", "x", (), (), 3),
            )
        )


# -- D: no preheader in v2 ----------------------------------------------------

PREHEADER = "Grow your dealer network efficiently"


@pytest.mark.parametrize("site", ["", None])
def test_v2_never_carries_the_plan_preheader(site) -> None:
    research = SiteResearch(text="") if site == "" else SiteResearch()
    written = _service(ScriptedModel(), research=research).attempt(
        _inputs(reference_preheader=PREHEADER)
    )
    reference = _service(ScriptedModel()).reference_fallback(
        _inputs(reference_preheader=PREHEADER)
    )
    for outcome in (written, reference):
        assert PREHEADER not in outcome.body_html


def test_v1_keeps_its_preheader() -> None:
    v1 = PersonalizationConfig.model_validate(
        {k: v for k, v in OBJECTIVE.items() if k != "product"}
    )
    reference = _service(ScriptedModel()).reference_fallback(
        _inputs(objective=v1, reference_preheader=PREHEADER)
    )
    assert PREHEADER in reference.body_html
