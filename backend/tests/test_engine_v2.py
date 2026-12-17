"""E2: email engine v2 -- playbook, labelled writer, code checks, similarity, judge,
one rewrite, fallback, tags, the per-workspace switch and the v1/v2 dry run.
Offline: a scripted fake model, no network, no database."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace

import pytest

from app.core.errors import AppError
from app.modules.personalization import dry_run
from app.modules.personalization.config_schema import (
    PersonalizationConfig,
    compute_approval_digest,
)
from app.modules.personalization.cost import engine_version, validate_email_engine
from app.modules.personalization.engine_v2 import (
    CheckContext,
    Draft,
    EngineV2,
    check_draft,
    recent_from,
)
from app.modules.personalization.fake_model import FakeModel
from app.modules.personalization.playbook import MemoryPlaybookStore, persona_of
from app.modules.personalization.ports import (
    ModelTimeout,
    PreviousEmail,
    RecentEmail,
    ResearchOutcome,
)
from app.modules.personalization.schemas import PersonalizationConfigIn
from app.modules.personalization.service import (
    GenerationInputs,
    PersonalizationService,
)
from app.modules.personalization.version import (
    ENGINE_V2_PROMPT_VERSION,
    PROMPT_VERSION,
    prompt_version_for,
)

PRODUCT, PROSPECTS = dry_run.load(dry_run.FIXTURES)
OBJECTIVE = PRODUCT["objective"]
WS = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
CAMPAIGN = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
SITE = "https://shaktiforgings.in/"
SITE_TEXT = "\n".join(
    [
        "Shakti Forgings | Crankshaft forgings since 1988",
        "Shakti Forgings makes closed-die forged crankshafts for tractor makers.",
        "We supply 14 OEMs across India and export forgings to 9 countries.",
    ]
)
PERSON = {
    "first_name": "Rohit",
    "last_name": "Kale",
    "title": "Head of Sales",
    "company": "Shakti Forgings Pvt Ltd",
    "company_industry": "Automotive",
    "company_website": "https://shaktiforgings.in",
    "city": "Pune",
}

HYPOTHESES = (
    "Teams that sell to {ind} buyers often lose hours finding the right companies "
    "and the person who decides there.",
    "In {city}, many {ind} sales teams still build target lists by hand from "
    "directories and old contacts.",
    "When a {ind} firm wants new regions, the slow part is usually knowing which "
    "companies to call first and who signs.",
    "For a {title}, the week can go on research before a single useful "
    "conversation with a buyer in {city}.",
)
SUBJECTS = (
    "Finding {ind} buyers",
    "{city} target lists",
    "The slow part of regions",
    "Research before the conversation",
)
QUESTIONS = (
    "Would trying it free on one {ind} market help your team?",
    "Is finding the right {ind} buyers taking selling time for you too?",
    "Could a free try on your {city} region be worth ten minutes?",
    "Should I send the sign-up link so your team can test it on {ind} buyers?",
)


# -- a scripted fake model -------------------------------------------------------


@dataclass
class _Completion:
    content: str
    model: str = "gpt-4o-mini"
    input_tokens: int = 2000
    output_tokens: int = 500
    latency_ms: int = 7


def _statements(paragraphs, labels):
    return [
        {"sentence": p, "kind": k, "source_id": s}
        for p, (k, s) in zip(paragraphs, labels, strict=True)
    ]


def good_draft(prospect: dict, n: int = 0) -> dict:
    """A draft that passes every code check for the prospect it was asked about."""
    person = prospect["person"]
    fmt = {
        "ind": next(
            (
                f["text"].split(": ", 1)[1]
                for f in prospect["LEAD_FACTS"]
                if f["text"].startswith("Company industry")
            ),
            "B2B",
        ).lower(),
        "city": next(
            (
                f["text"].split(": ", 1)[1]
                for f in prospect["LEAD_FACTS"]
                if f["text"].startswith("City")
            ),
            "your region",
        ),
        "title": person.get("title", "sales leader"),
    }
    greeting = f"Hi {person.get('first_name', '')},".replace("Hi ,", "Hi,")
    paragraphs, labels = [greeting], [("OTHER", "")]
    if prospect["EVIDENCE"]:
        e = prospect["EVIDENCE"][0]
        paragraphs.append(f"Your site says: {e['text'].rstrip('.')}.")
        labels.append(("FACT", e["id"]))
    hypothesis = HYPOTHESES[n % 4].format(**fmt)
    paragraphs.append(hypothesis)
    labels.append(("HYPOTHESIS", "playbook"))
    if not prospect["EVIDENCE"]:
        paragraphs.append(HYPOTHESES[(n + 1) % 4].format(**fmt))
        labels.append(("HYPOTHESIS", "playbook"))
    paragraphs.append(
        "With QuickICP you describe the buyer in plain words and get matching "
        "companies and the people to contact."
    )
    labels.append(("CLAIM", "C1"))
    paragraphs.append(QUESTIONS[(n // 4) % 4].format(**fmt))
    labels.append(("OTHER", ""))
    subject = SUBJECTS[n % 4].format(**fmt)
    return {
        "brief": {
            k: "x"
            for k in (
                "why_they_care",
                "why_now",
                "main_objection",
                "smallest_next_step",
            )
        },
        "angles": [
            {"name": f"angle {i}", "evidence_ids": [], "strength": 5, "reason": "r"}
            for i in range(3)
        ],
        "chosen_angle": f"time lost before the first call {n}",
        "subjects": [
            {"text": subject, "strategy": "problem", "body_payoff": hypothesis},
        ]
        + [
            {"text": "Another plain subject", "strategy": s, "body_payoff": "nope"}
            for s in ("outcome", "insight", "question", "curiosity")
        ],
        "body": {
            "paragraphs": paragraphs,
            "framework": "observation-implication-offer",
            "techniques": ["relevance"],
            "cta_type": "interest_question",
            "statements": _statements(paragraphs, labels),
        },
    }


def judge_json(score: int = 8, hard_fail=(), generic=False) -> str:
    return json.dumps(
        {
            "hard_fail": list(hard_fail),
            "scores": {
                k: score
                for k in (
                    "relevance",
                    "value",
                    "subject",
                    "credibility",
                    "persuasion",
                    "human_tone",
                    "cta",
                    "clarity",
                    "originality",
                )
            },
            "could_send_to_100_others": generic,
            "answers": {
                k: "a"
                for k in (
                    "why_open",
                    "why_continue",
                    "why_care",
                    "why_different",
                    "step_easy",
                )
            },
            "weakest_part": "subject",
            "fix": "Name their export market in the subject.",
        }
    )


PLAYBOOK = json.dumps(
    {
        "cares_about": ["pipeline"],
        "pains": ["list building takes time"],
        "angles": [{"name": "time before the first call", "why": "w"}],
        "objections": ["we have a list"],
        "avoid": ["feature lists"],
        "cta": "interest question",
    }
)


class ScriptedModel(FakeModel):
    """v1 `generate` from FakeModel; v2 calls (`_complete`) by schema name. A
    script entry per schema overrides the default answer (a callable gets the
    prospect data and returns the content, or raises)."""

    def __init__(self, **scripts) -> None:
        super().__init__()
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.v2_calls: list[tuple[str, str | None]] = []
        self.writer_messages: list = []
        self.n = 0

    def _complete(self, *, messages, schema, max_tokens, workspace_ref, model=None):
        name = schema["name"]
        self.v2_calls.append((name, model))
        script = self.scripts.get(name) or []
        step = script.pop(0) if script else None
        if name == "segment_playbook":
            return _Completion(step or PLAYBOOK, input_tokens=600, output_tokens=300)
        if name == "email_judgement":
            if isinstance(step, Exception):
                raise step
            return _Completion(step or judge_json(), output_tokens=150)
        self.writer_messages.append(messages)
        prospect = json.loads(messages[2]["content"])["PROSPECT"]
        self.n += 1
        if isinstance(step, Exception):
            raise step
        content = step(prospect) if callable(step) else step
        return _Completion(content or json.dumps(good_draft(prospect, self.n - 1)))

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.v2_calls if n == name)


class SiteResearch:
    def __init__(self, text: str = SITE_TEXT, url: str = SITE) -> None:
        self.outcome = ResearchOutcome(
            status="OK" if text else "NONE",
            source_url=url if text else None,
            text=text,
        )

    def research(self, *, workspace_id, company_website):
        return self.outcome


def _engine(**kw) -> EngineV2:
    return EngineV2(
        writer_model="gpt-4o-mini",
        judge_model="gpt-4o-mini-judge",
        playbook_model="gpt-4o",
        playbooks=kw.pop("playbooks", MemoryPlaybookStore()),
        today=lambda: "2026-12-17",
        **kw,
    )


def _service(model, research=None, **kw) -> PersonalizationService:
    return PersonalizationService(
        model=model,
        research=research or SiteResearch(),
        min_facts=2,
        engine_v2=_engine(**kw),
    )


def _config(**product_changes) -> PersonalizationConfig:
    obj = {**OBJECTIVE, "engine": "v2"}
    obj["product"] = {**obj["product"], **product_changes}
    return PersonalizationConfig.model_validate(obj)


def _inputs(**kw) -> GenerationInputs:
    base = {
        "workspace_id": WS,
        "frozen_variables": PERSON,
        "objective": _config(),
        "reference_subject": PRODUCT["reference_subject"],
        "reference_body_html": PRODUCT["reference_body_html"],
        "reference_preheader": None,
        "step_position": 1,
        "campaign_id": CAMPAIGN,
    }
    base.update(kw)
    return GenerationInputs(**base)


def _draft(data: dict) -> Draft:
    from app.modules.personalization.engine_v2 import parse_draft

    return parse_draft(json.dumps(data))


# -- persona, switch, digest --------------------------------------------------


@pytest.mark.parametrize(
    ("title", "persona"),
    [
        ("Managing Director", "owner"),
        ("Founder & CEO", "owner"),
        ("Head of Sales", "sales_head"),
        ("VP - Sales & Marketing", "marketing"),
        ("Director Sales", "sales_head"),
        ("Business Development Manager", "bd"),
        ("Area Sales Manager - Pune", "territory"),
        ("Country Manager India", "country_head"),
        ("Head of Marketing", "marketing"),
        ("Accountant", "other"),
        ("", "other"),
    ],
)
def test_persona_from_title(title: str, persona: str) -> None:
    assert persona_of(title) == persona


def test_engine_setting_defaults_to_v1_and_is_validated() -> None:
    assert engine_version(None) == "v1"
    assert engine_version({"email_engine": {"version": "v3"}}) == "v1"
    assert engine_version({"email_engine": {"version": "v2"}}) == "v2"
    assert validate_email_engine({"version": "v2", "monthly_budget_rs": 100}) == {
        "version": "v2",
        "monthly_budget_rs": 100,
    }
    for bad in ({"version": "v9"}, {"monthly_budget_rs": 0}, {"model": "x"}, "v2"):
        with pytest.raises(AppError):
            validate_email_engine(bad)


def test_a_v1_objective_keeps_its_bytes_digest_and_prompt_version() -> None:
    v1 = {k: v for k, v in OBJECTIVE.items() if k != "product"}
    config = PersonalizationConfig.model_validate(v1)
    assert config.canonical() == v1  # no product / engine keys appear
    assert prompt_version_for(config.canonical()) == PROMPT_VERSION
    v2 = _config().canonical()
    assert v2["engine"] == "v2" and prompt_version_for(v2) == ENGINE_V2_PROMPT_VERSION
    steps = [
        {"position": 1, "kind": "EMAIL", "email_subject": "s", "email_body_html": "b"}
    ]
    # Switching to v2 needs fresh sample approval.
    assert compute_approval_digest(config=v1, steps=steps, model="m") != (
        compute_approval_digest(config=v2, steps=steps, model="m")
    )


class TestPutConfigStampsTheEngine:
    def _service(self, defaults, stored=None):
        from tests.test_personalization_api import _campaign
        from tests.test_personalization_api import _service as api_service

        sequence = {
            "id": uuid.uuid4(),
            "version": 1,
            "personalization_config": stored or OBJECTIVE,
        }
        service = api_service(campaign=_campaign(), sequence=sequence)
        service.session.execute.return_value.scalar.return_value = defaults
        service.campaigns.set_sequence_personalization_config.return_value = sequence
        return service

    def _saved(self, service, config) -> dict:
        from tests.test_personalization_api import CAMPAIGN_ID, CTX

        service.put_config(CTX, CAMPAIGN_ID, PersonalizationConfigIn(config=config))
        return service.campaigns.set_sequence_personalization_config.call_args.kwargs[
            "config"
        ]

    def test_v2_workspace_with_product_data_gets_v2(self) -> None:
        service = self._service({"email_engine": {"version": "v2"}})
        saved = self._saved(service, PersonalizationConfig.model_validate(OBJECTIVE))
        assert saved["engine"] == "v2" and saved["product"]["name"] == "QuickICP"

    def test_v1_workspace_never_gets_v2_and_a_client_cannot_choose_it(self) -> None:
        service = self._service({"email_engine": {"version": "v1"}})
        saved = self._saved(service, _config())  # the client sent engine v2
        assert "engine" not in saved

    def test_v2_needs_product_data(self) -> None:
        bare = {k: v for k, v in OBJECTIVE.items() if k != "product"}
        service = self._service({"email_engine": {"version": "v2"}}, stored=bare)
        saved = self._saved(service, PersonalizationConfig.model_validate(bare))
        assert "engine" not in saved and "product" not in saved

    def test_an_edit_without_product_data_keeps_the_stored_product(self) -> None:
        service = self._service({"email_engine": {"version": "v2"}})
        bare = {k: v for k, v in OBJECTIVE.items() if k != "product"}
        saved = self._saved(service, PersonalizationConfig.model_validate(bare))
        assert saved["product"]["name"] == "QuickICP" and saved["engine"] == "v2"


# -- code checks --------------------------------------------------------------


def _ctx(**kw) -> CheckContext:
    product = OBJECTIVE["product"]
    ids = {
        "F1": "Company: Shakti Forgings Pvt Ltd",
        "F2": "Job title: Head of Sales",
        "E1": "We supply 14 OEMs across India and export forgings to 9 countries.",
        **{f"P{i}": t for i, t in enumerate(product["facts"], 1)},
    }
    base = dict(
        company="Shakti Forgings Pvt Ltd",
        first_name="Rohit",
        product_name="QuickICP",
        step=1,
        ids=ids,
        claim_ids=frozenset({"C1", "C2", "C3", "P1", "P2", "P3", "P4", "P5"}),
        allowed_corpus="\n".join(ids.values()),
        forbidden=("1000+ businesses",),
        never_say=("guaranteed",),
        signup_url=product["signup_url"],
        link_allowed=True,
        sample_offer=False,
    )
    base.update(kw)
    return CheckContext(**base)


def _prospect(evidence=True) -> dict:
    return {
        "person": {"first_name": "Rohit", "title": "Head of Sales"},
        "LEAD_FACTS": [
            {"id": "F1", "text": "Company industry: Automotive"},
            {"id": "F2", "text": "City: Pune"},
        ],
        "EVIDENCE": [
            {
                "id": "E1",
                "text": "We supply 14 OEMs across India and export "
                "forgings to 9 countries.",
            }
        ]
        if evidence
        else [],
    }


def _edit(data: dict, index: int, text: str, kind="HYPOTHESIS", source="playbook"):
    body = data["body"]
    body["paragraphs"][index] = text
    body["statements"][index] = {"sentence": text, "kind": kind, "source_id": source}
    return data


def test_a_good_draft_passes_and_picks_the_first_valid_subject() -> None:
    check = check_draft(_draft(good_draft(_prospect())), _ctx())
    assert check.codes == () and check.strategy == "problem"
    assert check.subject == "Finding automotive buyers"


@pytest.mark.parametrize(
    ("index", "text", "kind", "source", "code"),
    [
        (
            2,
            "Shakti Forgings Pvt Ltd and Bharat Gears Limited often share buyers.",
            "HYPOTHESIS",
            "playbook",
            "wrong_company",
        ),
        (
            1,
            "As a Head of Sales at Shakti Forgings, you often need new buyers.",
            "HYPOTHESIS",
            "playbook",
            "as_a_role_opening",
        ),
        (
            3,
            "QuickICP finds every buyer in India for you instantly.",
            "CLAIM",
            "C9",
            "unapproved_claim",
        ),
        (
            1,
            "Your site says you grew 40 percent last year.",
            "FACT",
            "E1",
            "unsupported_number",
        ),
        (1, "Your team builds lists by hand.", "FACT", "", "fact_without_source"),
        (
            2,
            "Your team builds every list by hand today.",
            "HYPOTHESIS",
            "playbook",
            "guess_as_fact",
        ),
        (
            3,
            "Over 1000+ businesses use QuickICP every day already.",
            "CLAIM",
            "C1",
            "forbidden_claim",
        ),
        (
            2,
            "Our leading platform helps teams sell more and grow every quarter.",
            "HYPOTHESIS",
            "playbook",
            "banned_word",
        ),
        (
            2,
            "Teams often lose time. Want to know more?",
            "HYPOTHESIS",
            "playbook",
            "cta_count",
        ),
        (
            2,
            "Teams often want a sample list of ten companies first.",
            "HYPOTHESIS",
            "playbook",
            "sample_offer_off",
        ),
        (
            2,
            "Teams often sign up at https://evil.example.com/x first.",
            "HYPOTHESIS",
            "playbook",
            "unsupported_url",
        ),
    ],
)
def test_each_code_check(index, text, kind, source, code) -> None:
    data = _edit(good_draft(_prospect()), index, text, kind, source)
    assert code in check_draft(_draft(data), _ctx()).codes


def test_unlabelled_sentences_length_greeting_and_meeting() -> None:
    data = good_draft(_prospect())
    data["body"]["statements"].pop(2)
    assert "unlabelled_statement" in check_draft(_draft(data), _ctx()).codes
    short = good_draft(_prospect())
    short["body"]["paragraphs"] = short["body"]["paragraphs"][:1] + ["Want a look?"]
    assert "too_short" in check_draft(_draft(short), _ctx()).codes
    long = _edit(good_draft(_prospect()), 2, "Teams often " + "lose time " * 50 + ".")
    assert "too_long" in check_draft(_draft(long), _ctx()).codes
    nogreet = good_draft(_prospect())
    nogreet["body"]["paragraphs"][0] = "Hello there,"
    assert "greeting_missing" in check_draft(_draft(nogreet), _ctx()).codes
    meet = good_draft(_prospect())
    meet["body"]["paragraphs"][-1] = "Can we schedule a 15-minute call this week?"
    meet["body"]["statements"][-1]["sentence"] = meet["body"]["paragraphs"][-1]
    assert "meeting_request" in check_draft(_draft(meet), _ctx()).codes
    # The sign-up link only where link_policy allows it.
    link = _edit(
        good_draft(_prospect()),
        1,
        f"Teams often start free at {OBJECTIVE['product']['signup_url']} today.",
    )
    assert check_draft(_draft(link), _ctx()).codes == ()
    assert (
        "link_not_allowed" in check_draft(_draft(link), _ctx(link_allowed=False)).codes
    )


@pytest.mark.parametrize(
    ("subject", "code"),
    [
        ("QuickICP for forgings", "subject_product_name"),
        ("Hours before calls!", "subject_exclamation"),
        ("FINDING buyers fast", "subject_caps"),
        ("Re: finding buyers", "subject_reply_prefix"),
        ("one two three four five six seven", "subject_length"),
        ("After 2,000 customers", "subject_number"),
        ("Shakti Forgings Pvt Ltd: buyers", "subject_company_prefix"),
        ("Leading lists fast", "subject_banned_word"),
    ],
)
def test_subject_rules(subject: str, code: str) -> None:
    from app.modules.personalization.engine_v2 import subject_codes

    data = good_draft(_prospect())
    body = "\n".join(data["body"]["paragraphs"])
    payoff = data["subjects"][0]["body_payoff"]
    assert code in subject_codes(
        {"text": subject, "strategy": "problem", "body_payoff": payoff}, body, _ctx()
    )


def test_no_valid_subject_and_unanswered_subject() -> None:
    data = good_draft(_prospect())
    for s in data["subjects"]:
        s["text"] = "QuickICP rocks!"
    assert "no_valid_subject" in check_draft(_draft(data), _ctx()).codes
    data = good_draft(_prospect())
    data["subjects"] = [{**data["subjects"][0], "body_payoff": "not in the body"}]
    assert "subject_not_answered" in check_draft(_draft(data), _ctx()).codes


def test_similarity_with_recent_emails_of_the_workspace_and_batch() -> None:
    data = good_draft(_prospect())
    body = "\n".join(data["body"]["paragraphs"])
    check = check_draft(_draft(data), _ctx())
    twin = recent_from(check.subject, body)
    codes = check_draft(_draft(data), _ctx(recent=(twin,))).codes
    assert {"opening_similar", "body_similar", "no_valid_subject"} <= set(codes)
    other = RecentEmail(
        "Quarterly tax filing",
        "GST rules changed again.",
        "Hi, GST rules changed again. Want the summary?",
    )
    assert check_draft(_draft(data), _ctx(recent=(other,))).codes == ()


def test_follow_up_brings_a_new_point() -> None:
    data = good_draft(_prospect())
    body = "\n".join(data["body"]["paragraphs"][1:])
    ctx = _ctx(step=2, previous_body=body, previous_angles=(data["chosen_angle"],))
    codes = check_draft(_draft(data), ctx).codes
    assert "repeats_previous" in codes and "same_angle" in codes
    filler = _edit(
        good_draft(_prospect()), 2, "Just checking in, teams often lose time."
    )
    assert "filler_followup" in check_draft(_draft(filler), _ctx(step=2)).codes
    # Email 1 may say "call" in its own sentences; only follow-ups forbid filler.
    assert "filler_followup" not in check_draft(_draft(filler), _ctx()).codes


# -- the engine ---------------------------------------------------------------


def test_writes_judges_and_logs_one_email() -> None:
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.prompt_version == "e2-1"
    assert model.v2_calls == [
        ("segment_playbook", "gpt-4o"),
        ("email_v2", "gpt-4o-mini"),
        ("email_judgement", "gpt-4o-mini-judge"),
    ]
    tags = outcome.tags
    assert tags["persona"] == "sales_head" and tags["evidence_level"] == "RICH"
    assert tags["subject_strategy"] == "problem" and tags["cta_type"] == (
        "interest_question"
    )
    assert tags["judge"]["total"] == 80 and tags["judge"]["passed"] is True
    assert tags["rewrites"] == 0 and tags["codes"] == []
    # Playbook (gpt-4o: dearest price) + writer + judge, all in the email's cost.
    assert outcome.cost_micros == tags["cost_micros"] > 0
    assert outcome.input_tokens == 600 + 2000 + 2000
    assert len(json.dumps(tags)) < 4096  # the 0052 column check
    assert any(f.source == "WEBSITE" for f in outcome.facts_used)
    assert "QuickICP" in outcome.body_html and "Rohit" in outcome.body_html
    # Fixed instructions and the campaign block come before the prospect data.
    messages = model.writer_messages[0]
    assert "CAMPAIGN" in messages[1]["content"] and "PROSPECT" in messages[2]["content"]
    assert "Shakti" not in messages[1]["content"]


def test_the_playbook_is_made_once_per_campaign_and_persona() -> None:
    model, store = ScriptedModel(), MemoryPlaybookStore()
    service = _service(model, playbooks=store)
    service.attempt(_inputs())
    second = service.attempt(_inputs(frozen_variables={**PERSON, "first_name": "Ana"}))
    assert model.count("segment_playbook") == 1 and second.tags["playbook_cached"]
    service.attempt(_inputs(frozen_variables={**PERSON, "title": "Founder"}))
    service.attempt(_inputs(campaign_id=uuid.uuid4()))
    assert model.count("segment_playbook") == 3  # new persona, new campaign


def _bad(prospect):
    data = good_draft(prospect)
    return json.dumps(_edit(data, 2, "Our leading platform helps every team grow."))


def test_one_rewrite_fixes_a_failed_draft() -> None:
    model = ScriptedModel(email_v2=[_bad])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["rewrites"] == 1
    assert model.count("email_v2") == 2 and model.count("email_judgement") == 1
    fix = json.loads(model.writer_messages[1][2]["content"])["PROSPECT"]
    assert any("platform" in f for f in fix["fix_these_problems"])


def test_two_failed_drafts_fall_back_to_the_approved_email_with_their_cost() -> None:
    model = ScriptedModel(email_v2=[_bad, _bad])
    outcome = _service(model).attempt(_inputs())
    assert (
        outcome.kind == "FALLBACK" and outcome.subject == PRODUCT["reference_subject"]
    )
    assert "banned_word" in outcome.tags["fallback_reason"]
    assert model.count("email_judgement") == 0  # never judged: failed the free checks
    assert outcome.cost_micros > 0 and outcome.prompt_version == "e2-1"


def test_no_rewrite_from_the_budget_warning_share() -> None:
    model = ScriptedModel(email_v2=[_bad])
    outcome = _service(model).attempt(_inputs(allow_rewrite=False))
    assert outcome.kind == "FALLBACK" and model.count("email_v2") == 1


def test_a_failed_judgement_gets_one_rewrite_with_the_judges_fix() -> None:
    model = ScriptedModel(email_judgement=[judge_json(6), judge_json(8)])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["rewrites"] == 1
    fix = json.loads(model.writer_messages[1][2]["content"])["PROSPECT"]
    assert "Name their export market in the subject." in fix["fix_these_problems"]
    model = ScriptedModel(
        email_judgement=[
            judge_json(9, hard_fail=["guess_as_fact"]),
            judge_json(9, generic=True),
        ]
    )
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "FALLBACK"
    assert outcome.tags["fallback_reason"] == ["judge_generic"]


def test_a_judge_error_falls_back_instead_of_sending_unjudged() -> None:
    model = ScriptedModel(email_judgement=[ModelTimeout(), ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "FALLBACK"
    assert outcome.tags["fallback_reason"] == ["judge_model_timeout"]


def test_a_first_writer_error_is_left_to_the_runner() -> None:
    with pytest.raises(ModelTimeout):
        _service(ScriptedModel(email_v2=[ModelTimeout()])).attempt(_inputs())


def test_follow_ups_get_code_checks_only() -> None:
    model = ScriptedModel()
    previous = PreviousEmail(
        "Before the first call", "Hi Rohit, an older email.", "older angle", (), (), 3
    )
    outcome = _service(model).attempt(_inputs(step_position=2, previous=previous))
    assert outcome.kind == "GENERATED" and model.count("email_judgement") == 0
    sent = json.loads(model.writer_messages[0][2]["content"])["PROSPECT"]
    assert sent["previous_emails"][0]["angle"] == "older angle"


def test_thin_evidence_writes_an_honest_email_without_website_facts() -> None:
    model = ScriptedModel()
    outcome = _service(model, research=SiteResearch(text="")).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["evidence_level"] == "THIN"
    assert all(f.source == "LEAD" for f in outcome.facts_used)
    sent = json.loads(model.writer_messages[0][2]["content"])["PROSPECT"]
    assert sent["EVIDENCE"] == [] and sent["evidence_level"] == "THIN"


def test_link_policy_and_sample_offer_are_settings() -> None:
    model = ScriptedModel()
    _service(model).attempt(_inputs(objective=_config(link_policy="none")))
    sent = json.loads(model.writer_messages[0][2]["content"])["PROSPECT"]
    assert sent["link"] == {"allowed_in_this_email": False, "signup_url": None}
    campaign = json.loads(model.writer_messages[0][1]["content"])["CAMPAIGN"]
    assert campaign["product"]["sample_list_offer"] is False
    model = ScriptedModel()
    _service(model).attempt(_inputs(objective=_config(link_policy="follow_ups")))
    sent = json.loads(model.writer_messages[0][2]["content"])["PROSPECT"]
    assert sent["link"]["allowed_in_this_email"] is False


def test_v1_campaigns_never_reach_engine_v2() -> None:
    model = ScriptedModel()
    v1 = PersonalizationConfig.model_validate(
        {k: v for k, v in OBJECTIVE.items() if k != "product"}
    )
    research = SiteResearch()
    research.outcome = replace(
        research.outcome, snippets=("Shakti Forgings makes crankshafts.",)
    )
    outcome = _service(model, research=research).attempt(_inputs(objective=v1))
    assert model.v2_calls == [] and model.calls == 1
    assert outcome.prompt_version == PROMPT_VERSION and outcome.tags is None


# -- the runner ---------------------------------------------------------------


def test_the_runner_sends_a_v2_email_and_stores_its_tags() -> None:
    from app.modules.personalization.budget import AllowAllLimiter
    from app.modules.personalization.jit import GenerationRunner, RunnerConfig
    from tests.support.personalization_fakes import Clock, FakeStore

    clock = Clock()
    store = FakeStore(clock)
    store.config = _config().canonical()
    store.enrollment["frozen_variables"] = PERSON
    model = ScriptedModel()
    recent_calls = []

    def recent_emails(self, **kw):
        recent_calls.append(kw)
        return [
            {
                "content_subject": "Old subject here",
                "content_body_html": "<p>Hi,</p><p>GST rules changed.</p>",
            }
        ]

    from tests.support import personalization_fakes

    personalization_fakes.FakeRepo.recent_emails = recent_emails
    try:
        runner = GenerationRunner(
            db=store,
            service=_service(model),
            rpm=AllowAllLimiter(),
            config=RunnerConfig(),
            clock=clock,
        )
        summary = runner.run_chunk(
            workspace_id=WS, campaign_id=CAMPAIGN, lease_owner="w"
        )
    finally:
        del personalization_fakes.FakeRepo.recent_emails
    assert summary.generated == 1 and store.message["status"] == "SCHEDULED"
    g = store.generation
    assert g["prompt_version"] == "e2-1" and g["tags"]["engine"] == "v2"
    assert store.attempts[0]["prompt_version"] == "e2-1"
    assert store.tokens["cost"] == g["tags"]["cost_micros"]
    assert len(recent_calls) == 1
    sent = json.loads(model.writer_messages[0][2]["content"])["PROSPECT"]
    assert sent["avoid"]["recent_subjects"] == ["Old subject here"]


# -- the dry run ----------------------------------------------------------------


def test_dry_run_v2_over_the_twenty_fixtures_offline() -> None:
    model = ScriptedModel()
    rows = dry_run.run_v2(PROSPECTS, PRODUCT, model=model, engine=_engine(), max_rs=100)
    assert len(rows) == 20 and all("cost_rs" in r for r in rows)
    by_id = {r["id"]: r for r in rows}
    # The same evidence levels the E1b pack gives from the saved pages.
    for p in PROSPECTS:
        assert by_id[p["id"]]["evidence_level"] == p["expect"]["level"], p["id"]
    assert "judge" not in by_id["follow-up-2"] and "judge" not in by_id["follow-up-3"]
    assert all(r["cost_rs"] > 0 for r in rows)
    written = [r for r in rows if r["kind"] == "GENERATED"]
    assert len(written) >= 8, [r["path"] for r in rows]
    # The fake writer repeats itself, so the batch's own emails catch the rest:
    # every fallback is the similarity check (or the subjects it then rejects).
    similar = {"body_similar", "opening_similar", "no_valid_subject"}
    for r in rows:
        if r["kind"] == "FALLBACK":
            assert set(r["tags"]["fallback_reason"]) <= similar, r["path"]
    # Playbooks are cached per persona across the batch.
    personas = {r["tags"]["persona"] for r in rows}
    assert model.count("segment_playbook") == len(personas)
    v1 = dry_run.run(PROSPECTS, PRODUCT, writer=FakeModel(), judge=model, max_rs=100)
    report = {
        "v1": {"models": {}, "summary": dry_run.summary(v1), "rows": v1},
        "v2": {"models": {}, "summary": dry_run.summary(rows), "rows": rows},
    }
    table = dry_run.side_by_side(report)
    assert len(table.splitlines()) == 1 + 20 + 2 and "rich-auto-parts" in table
