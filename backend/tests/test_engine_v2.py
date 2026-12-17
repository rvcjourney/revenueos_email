"""E2/E2b: email engine v2 -- one code-picked fact and angle, a short writer call,
hard and soft code checks, one rewrite on hard problems only, cached THIN
variants, the judge as a log-only option, tags, the per-workspace switch and the
dry run. Offline: a scripted fake model, no network, no database."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace

import pytest

from app.core.errors import AppError
from app.modules.personalization import dry_run
from app.modules.personalization.config_schema import (
    PersonalizationConfig,
    ProductData,
    compute_approval_digest,
)
from app.modules.personalization.cost import engine_version, validate_email_engine
from app.modules.personalization.engine_v2 import (
    ANGLES,
    CheckContext,
    Draft,
    EngineV2,
    check_draft,
    hard_problems,
    pick_fact,
    recent_from,
)
from app.modules.personalization.evidence import EvidenceFact
from app.modules.personalization.fake_model import FakeModel
from app.modules.personalization.playbook import MemoryPlaybookStore, persona_of
from app.modules.personalization.ports import (
    ModelTimeout,
    PreviousEmail,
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
EXAMPLES = OBJECTIVE["product"]["style_examples"]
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
OPENINGS = (
    "That is a strong base. So who is the next buyer like them?",
    "Good work so far. Where will the next one come from?",
    "Most firms stop there. Which buyer comes after that?",
    "A clear record. What is the next step from here?",
)
MIDDLES = (
    "It may be a company in {city} that is growing right now but has never heard "
    "from your team. Many such buyers are found only after they have bought from "
    "someone else, often through a friend of a friend.",
    "Often the right buyer is close by and simply does not know you exist. Teams "
    "probably meet them at an exhibition, a year later than they could have.",
    "Many sales teams know their regular buyers well. A firm that opened a new "
    "unit last month is easy to overlook, and its supplier is often chosen early.",
    "Most months the team is busy with existing buyers. New names may come only "
    "from referrals, so some months are full and some are quiet.",
)
QUESTIONS = (
    "Which kind of buyer would you like to reach first?",
    "Which city has the most buyers you have not met yet?",
    "Which type of company should your team call first?",
    "Which new type of buyer would you add this year?",
)


# -- a scripted fake model -------------------------------------------------------


@dataclass
class _Completion:
    content: str
    model: str = "gpt-4o-mini"
    input_tokens: int = 1800
    output_tokens: int = 300
    latency_ms: int = 7


def _lead(prospect: dict, label: str, default: str) -> str:
    return next(
        (
            t.split(": ", 1)[1]
            for t in prospect.get("LEAD_FACTS", [])
            if t.startswith(label)
        ),
        default,
    )


def good_draft(prospect: dict, n: int = 0) -> dict:
    """A draft that passes every hard check for the prospect it was asked about."""
    fact = prospect["THE_FACT"]
    city = _lead(prospect, "City", "your area")
    industry = _lead(prospect, "Company industry", "industrial").lower()
    body = [
        f"Your website says: {fact['text']} {OPENINGS[n % 4]}",
        MIDDLES[n % 4].format(city=city),
        f'With QuickICP, you type "{industry} buyers in {city} with 50+ staff" and '
        "see which firms match, who decides there and how to reach them.",
        QUESTIONS[n % 4],
    ]
    if prospect["link"]["allowed"]:
        body.append(prospect["link"]["url"])
    return {
        "fact_id": fact["id"],
        "subjects": [
            {"text": "Who could be your next buyer this year?", "type": "next_buyer"},
            {"text": f"The buyers in {city} who have not heard", "type": "curiosity"},
            {"text": "Where your next market could be", "type": "next_market"},
            {"text": "What the next stage of growth needs", "type": "growth"},
            {"text": "The next customer like your best one", "type": "next_buyer"},
        ],
        "body": body,
    }


def variants_json(prospect: dict) -> str:
    link = [prospect["link"]["url"]] if prospect["link"]["allowed"] else []
    return json.dumps(
        {
            "variants": [
                {
                    "subjects": [
                        {
                            "text": f"Where will your next {w} come from?",
                            "type": "next_buyer",
                        },
                        {
                            "text": "The buyer next door you have not met",
                            "type": "curiosity",
                        },
                    ],
                    "body": [
                        f"Ask most owners where the next {w} comes from, and the "
                        "answer is a referral. You cannot decide when that happens.",
                        MIDDLES[i].format(city="the next city"),
                        "QuickICP helps you go to them first. You describe the "
                        f'customer you want, like "{w} buyers with 50+ staff", and '
                        "get matching companies with the right people to contact.",
                        QUESTIONS[i],
                        *link,
                    ],
                }
                for i, w in enumerate(("customer", "buyer", "account", "client"))
            ]
        }
    )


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


class ScriptedModel(FakeModel):
    """v1 `generate` from FakeModel; v2 calls (`_complete`) by schema name. A
    script entry per schema overrides the default answer (a callable gets the
    prospect data and returns the content, or raises)."""

    def __init__(self, **scripts) -> None:
        super().__init__()
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.v2_calls: list[tuple[str, str | None]] = []
        self.writer_messages: list = []
        self.max_tokens: list[int] = []
        self.n = 0

    def _complete(self, *, messages, schema, max_tokens, workspace_ref, model=None):
        name = schema["name"]
        self.v2_calls.append((name, model))
        self.max_tokens.append(max_tokens)
        script = self.scripts.get(name) or []
        step = script.pop(0) if script else None
        if isinstance(step, Exception):
            raise step
        if name == "email_judgement":
            return _Completion(step or judge_json(), output_tokens=150)
        self.writer_messages.append(messages)
        prospect = json.loads(messages[2]["content"])["PROSPECT"]
        if name == "email_v2_thin":
            return _Completion(step or variants_json(prospect), output_tokens=1200)
        self.n += 1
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


def _service(model, research=None, engine=None, **kw) -> PersonalizationService:
    return PersonalizationService(
        model=model,
        research=research or SiteResearch(),
        min_facts=2,
        engine_v2=engine or _engine(**kw),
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


def _prospect_of(model: ScriptedModel, i: int = 0) -> dict:
    return json.loads(model.writer_messages[i][2]["content"])["PROSPECT"]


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


# -- the lead fact and the angle ---------------------------------------------


def _fact(i: int, kind: str, score: int = 3) -> EvidenceFact:
    return EvidenceFact(f"E{i}", f"text {i}", kind, SITE, "2026-12-17", "", score)


def test_code_picks_one_fact_by_type_then_score() -> None:
    facts = [_fact(1, "OFFERING", 9), _fact(2, "CUSTOMERS", 3), _fact(3, "REACH", 2)]
    assert pick_fact(facts).id == "E3"
    assert pick_fact([_fact(1, "SIZE", 2), _fact(2, "SIZE", 5)]).id == "E2"
    assert pick_fact([_fact(1, "GROWTH"), *facts]).id == "E1"
    assert pick_fact([]) is None


def test_angles_rotate_within_a_batch_and_skip_the_previous_one() -> None:
    assert set(ANGLES) == {"GROWTH", "REACH", "CUSTOMERS", "SIZE", "OFFERING"}
    engine = _engine()
    first, second = engine.next_angle("REACH"), engine.next_angle("REACH")
    assert first != second and engine.next_angle("REACH") == first
    assert engine.next_angle("GROWTH")[0] == "growth-needs"
    assert engine.next_angle("CUSTOMERS", avoid="customers-next")[0] == (
        "customers-unaware"
    )


# -- code checks --------------------------------------------------------------

FACT = "We supply 14 OEMs across India and export forgings to 9 countries."


def _ctx(
    fact: str = FACT, company: str = "Shakti Forgings Pvt Ltd", **kw
) -> CheckContext:
    product = OBJECTIVE["product"]
    corpus = "\n".join(
        [
            company,
            "Rohit",
            "Head of Sales",
            "Automotive",
            "Pune",
            fact,
            kw.get("previous_body") or "",
            product["name"],
            *product["facts"],
            *product["approved_claims"],
            product["offer"],
            *product["deliverables"],
        ]
    )
    base = dict(
        company=company,
        product_name="QuickICP",
        step=1,
        corpus=corpus,
        fact_text=fact,
        forbidden=("1000+ businesses",),
        never_say=("guaranteed", "sample list"),
        signup_url=product["signup_url"],
        link_allowed=True,
        sample_offer=False,
    )
    base.update(kw)
    return CheckContext(**base)


BODY = [
    "Your website says you supply 14 OEMs and export to 9 countries. So which is "
    "country number 10?",
    "It may be a buyer in Pune who is growing right now, but has never heard from "
    "your team. Many are found only after they have bought from someone else.",
    'With QuickICP, you type "forging buyers in Germany with 200+ staff" and get '
    "the companies and the right people to call.",
    "Which market would you like to open next?",
]
SUBJECTS = (
    {"text": "Which country could buy your forgings next?", "type": "next_market"},
    {"text": "The buyers in country number 10", "type": "curiosity"},
)


def _draft(body=BODY, subjects=SUBJECTS) -> Draft:
    return Draft("E1", tuple(subjects), tuple(body))


def _split(example: str) -> tuple[str | None, list[str]]:
    lines = [line for line in example.split("\n") if line.strip()]
    subject = (
        lines[0].removeprefix("Subject: ") if lines[0].startswith("Subject:") else None
    )
    return subject, [line for line in lines if not line.startswith(("Subject:", "Hi "))]


# (company, its one evidence fact, step, the previous email) per approved example.
APPROVED = [
    ("ProArc", "ProArc: 2,000+ customers use our cutting machines.", 1, None),
    ("Kavach", "3,000+ factories use Kavach for payroll and attendance.", 1, None),
    (
        "Crescent Steel",
        "Crescent serves 600 builders and fabricators across 4 states.",
        1,
        None,
    ),
    ("Om Tools", "", 1, None),  # no facts, owner
    (
        "Bharat Lathes",
        "Bharat Lathes sells its lathes through dealers in 11 states.",
        2,
        "Hi, which of your 11 states has the most job shops you have not reached?",
    ),
]


@pytest.mark.parametrize("index", range(5))
def test_the_five_approved_examples_pass_every_hard_check(index: int) -> None:
    company, fact, step, previous = APPROVED[index]
    subject, body = _split(EXAMPLES[index])
    ctx = _ctx(
        fact=fact,
        company=company,
        step=step,
        previous_body=previous,
        subject_fixed=None if subject else "Re: earlier",
    )
    check = check_draft(
        _draft(body, ({"text": subject or "x", "type": "curiosity"},)), ctx
    )
    assert check.hard == (), check.hard
    assert check.subject == (subject or "Re: earlier")


def test_a_draft_may_not_copy_an_example() -> None:
    _, body = _split(EXAMPLES[0])
    ctx = _ctx(examples=tuple(EXAMPLES))
    copied = [
        BODY[0],
        "It may be a fabricator who is adding a new shed right now.",
        *BODY[2:],
    ]
    assert "copies_example" in check_draft(_draft(copied), ctx).codes
    same_search = [
        *BODY[:2],
        'You type "construction companies in Siliguri" and see.',
        BODY[3],
    ]
    assert "copies_example" in check_draft(_draft(same_search), ctx).codes
    assert check_draft(_draft(), ctx).hard == ()


def test_a_good_draft_passes_and_quoted_searches_and_plus_one_are_allowed() -> None:
    check = check_draft(_draft(), _ctx())
    # "Germany" and "200+" sit in the quoted search; 10 = the fact's 9 plus one.
    assert check.hard == () and check.subject == SUBJECTS[0]["text"]
    assert check.soft == () and check.score == 100


def _with(index: int, text: str) -> list[str]:
    body = list(BODY)
    body[index] = text
    return body


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            _with(1, "It may be a buyer like Tata Motors Ltd who grows now."),
            "wrong_company",
        ),
        (_with(0, "You supply 25 OEMs. So which is next?"), "unsupported_number"),
        (_with(1, "It may be a buyer in Mumbai who grows now."), "unsupported_name"),
        (_with(1, "Many teams may find our leading tool useful."), "banned_word"),
        (_with(1, "We help you get more orders, probably."), "promise"),
        (_with(1, "As a Head of Sales, you may know this."), "as_a_role"),
        (_with(0, "Who? Where? When?"), "too_many_questions"),
        (
            _with(1, "Many teams may like it. Let me know if it is useful."),
            "ask_not_last",
        ),
        (_with(3, "Tell me which market you want next."), "ask_not_last"),
        ([*BODY, "https://evil.example.com/x"], "unsupported_url"),
        (_with(1, "Many teams may see a {{first_name}} list."), "body_placeholder"),
        (_with(1, "Many teams may like a sample of buyers."), "sample_offer_off"),
        (_with(1, "Many say 1000+ businesses use it."), "forbidden_claim"),
        (_with(1, "It is guaranteed to work, probably."), "never_say_violation"),
    ],
)
def test_each_hard_check(body: list[str], code: str) -> None:
    problems = hard_problems(body, _ctx())
    assert code in {c for c, _ in problems}, problems
    # Each problem says exactly what to fix (it goes back on the rewrite).
    assert all(detail for _, detail in problems)


def test_the_link_follows_the_link_policy() -> None:
    url = OBJECTIVE["product"]["signup_url"]
    assert hard_problems([*BODY, url], _ctx()) == []
    codes = {c for c, _ in hard_problems([*BODY, url], _ctx(link_allowed=False))}
    assert codes == {"link_not_allowed"}


def test_subjects_hard_rules_skip_a_subject_and_soft_rules_only_rank() -> None:
    subjects = (
        {"text": "We help you get orders fast", "type": "growth"},
        {"text": "QuickICP for your sales team today", "type": "next_buyer"},
        {"text": "Your next buyer is waiting here!", "type": "next_buyer"},
        {"text": "Your 25 export markets and the next one", "type": "next_market"},
        {"text": "Next country", "type": "curiosity"},  # too short: soft
        {"text": "Which country could buy your forgings next?", "type": "next_market"},
    )
    check = check_draft(_draft(subjects=subjects), _ctx())
    assert check.hard == () and check.subject == subjects[5]["text"]
    only_short = check_draft(_draft(subjects=subjects[:5]), _ctx())
    assert only_short.subject == "Next country" and "subject_length" in only_short.soft
    none = check_draft(_draft(subjects=subjects[:4]), _ctx())
    assert none.codes == ("no_valid_subject",)
    assert "We help" in none.hard[0][1]


def test_soft_checks_length_guess_wording_types_and_similarity() -> None:
    plain = _with(1, "A buyer in Pune is growing right now.")  # no guess word
    soft = check_draft(_draft(plain, SUBJECTS[:1]), _ctx()).soft
    assert {"too_short", "no_guess_wording", "subject_types"} <= set(soft)
    text = "\n".join(BODY)
    recent = (recent_from("Old subject", text),)
    check = check_draft(_draft(), _ctx(recent=recent))
    assert check.near_duplicate and "body_similar" in check.soft and check.hard == ()
    follow = check_draft(
        _draft(), _ctx(step=2, previous_body=text, subject_fixed="Re: x")
    )
    assert "repeats_previous" in follow.soft and follow.subject == "Re: x"


def test_style_examples_are_product_data_at_most_five() -> None:
    product = OBJECTIVE["product"]
    assert ProductData.model_validate(product).style_examples[4].count("\n") >= 3
    with pytest.raises(ValueError):
        ProductData.model_validate({**product, "style_examples": EXAMPLES + ["x"]})
    with pytest.raises(ValueError):
        ProductData.model_validate({**product, "style_examples": ["x" * 1501]})


# -- the engine ---------------------------------------------------------------


def _tokens(messages) -> int:
    # ~4 characters per token for this English/JSON mix (shortcut: no tokenizer).
    return sum(len(m["content"]) for m in messages) // 4


def test_one_short_writer_call_from_one_fact_and_angle() -> None:
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED"
    assert outcome.prompt_version == ENGINE_V2_PROMPT_VERSION == "e2-2"
    assert model.v2_calls == [("email_v2", "gpt-4o-mini")] and model.max_tokens == [450]
    tags = outcome.tags
    assert tags["fact_type"] == "REACH" and tags["angle"] == "reach-next-place"
    assert tags["persona"] == "sales_head" and tags["rewrites"] == 0
    assert tags["codes"] == [] and "judge" not in tags  # the judge is off by default
    assert outcome.cost_micros == tags["cost_micros"] > 0
    assert len(json.dumps(tags)) < 4096  # the 0052 column check
    assert [f.text for f in outcome.facts_used] == [FACT]
    assert "<p>Hi Rohit,</p>" in outcome.body_html and "QuickICP" in outcome.body_html
    # Fixed part first (cached): instructions, then product data and examples.
    messages = model.writer_messages[0]
    campaign = json.loads(messages[1]["content"])["CAMPAIGN"]
    assert (
        campaign["STYLE_EXAMPLES"] == EXAMPLES
        and "Shakti" not in messages[1]["content"]
    )
    prospect = _prospect_of(model)
    assert prospect["THE_FACT"]["text"] == FACT and "EVIDENCE" not in prospect
    assert prospect["THE_ANGLE"].startswith("The next place")
    assert _tokens(messages) < 2500


def _bad(prospect):
    data = good_draft(prospect)
    data["body"][1] = "Our leading tool may help every team."
    return json.dumps(data)


def test_one_rewrite_on_hard_problems_with_the_draft_and_the_exact_problem() -> None:
    model = ScriptedModel(email_v2=[_bad])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["rewrites"] == 1
    fix = _prospect_of(model, 1)["FIX"]
    assert fix["problems"] == ["Remove 'leading'."]
    assert "Our leading tool may help every team." in fix["draft"]["body"]
    assert _tokens(model.writer_messages[1]) < 2500


def test_two_failed_drafts_fall_back_with_their_cost() -> None:
    model = ScriptedModel(email_v2=[_bad, _bad])
    outcome = _service(model).attempt(_inputs())
    assert (
        outcome.kind == "FALLBACK" and outcome.subject == PRODUCT["reference_subject"]
    )
    assert outcome.tags["fallback_reason"] == ["banned_word"]
    assert outcome.cost_micros > 0 and outcome.prompt_version == "e2-2"


def test_soft_problems_never_rewrite_or_fall_back() -> None:
    def short(prospect):
        data = good_draft(prospect)
        data["body"] = data["body"][2:]  # no fact, no guess: short and plain
        return json.dumps(data)

    model = ScriptedModel(email_v2=[short])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and model.count("email_v2") == 1
    assert {"too_short", "no_guess_wording"} <= set(outcome.tags["soft"])


def test_no_rewrite_from_the_budget_warning_share() -> None:
    model = ScriptedModel(email_v2=[_bad])
    outcome = _service(model).attempt(_inputs(allow_rewrite=False))
    assert outcome.kind == "FALLBACK" and model.count("email_v2") == 1


def test_a_rewrite_error_keeps_nothing_unchecked() -> None:
    model = ScriptedModel(email_v2=[_bad, ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert (
        outcome.kind == "FALLBACK" and outcome.tags["rewrite_error"] == "model_timeout"
    )


def test_a_near_duplicate_gets_a_new_angle_and_is_still_sent() -> None:
    same = lambda p: json.dumps(good_draft(p, 0))  # noqa: E731
    model = ScriptedModel(email_v2=[same, same, same])
    service = _service(model)
    first = service.attempt(_inputs())
    recent = (recent_from(first.subject, dry_run.html_to_text(first.body_html)),)
    second = service.attempt(_inputs(recent=recent))
    assert model.count("email_v2") == 3 and second.tags["rewrites"] == 1
    assert _prospect_of(model, 2)["THE_ANGLE"] != _prospect_of(model, 1)["THE_ANGLE"]
    assert "Too close" in _prospect_of(model, 2)["FIX"]["problems"][-1]
    assert second.kind == "GENERATED" and "body_similar" in second.tags["soft"]


def test_angles_rotate_across_a_batch_and_follow_ups_change_angle() -> None:
    model = ScriptedModel()
    service = _service(model)
    angles = [service.attempt(_inputs()).tags["angle"] for _ in range(2)]
    assert angles == ["reach-next-place", "reach-same-place"]
    previous = PreviousEmail(
        "Before", "Hi Rohit, an older email.", "reach-next-place", (), (), 3
    )
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs(step_position=2, previous=previous))
    assert outcome.kind == "GENERATED" and outcome.tags["angle"] == "reach-same-place"
    assert _prospect_of(model)["previous_email"]["body"] == "Hi Rohit, an older email."


def test_the_judge_only_logs_when_turned_on() -> None:
    model = ScriptedModel(email_judgement=[judge_json(2, hard_fail=["guess_as_fact"])])
    outcome = _service(model, judge_enabled=True).attempt(_inputs())
    assert outcome.kind == "GENERATED" and model.count("email_judgement") == 1
    assert outcome.tags["judge"]["passed"] is False
    model = ScriptedModel(email_judgement=[ModelTimeout()])
    outcome = _service(model, judge_enabled=True).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["judge"] == {
        "error": "model_timeout"
    }


def test_a_first_writer_error_is_left_to_the_runner() -> None:
    with pytest.raises(ModelTimeout):
        _service(ScriptedModel(email_v2=[ModelTimeout()])).attempt(_inputs())


def test_thin_evidence_uses_cached_persona_variants_without_fake_facts() -> None:
    model, store = ScriptedModel(), MemoryPlaybookStore()
    service = _service(model, research=SiteResearch(text=""), playbooks=store)
    first = service.attempt(_inputs())
    second = service.attempt(_inputs(frozen_variables={**PERSON, "first_name": "Ana"}))
    assert model.v2_calls == [("email_v2_thin", "gpt-4o")] and model.max_tokens == [
        1800
    ]
    assert first.kind == second.kind == "GENERATED" and first.facts_used == ()
    assert first.tags["angle"] == "thin-persona" and second.tags["variants_cached"]
    assert first.body_html != second.body_html  # the next variant
    assert (
        "THE_FACT" not in _prospect_of(model)
        and _prospect_of(model)["THIN_VARIANTS"] == 4
    )
    service.attempt(_inputs(frozen_variables={**PERSON, "title": "Founder"}))
    assert model.count("email_v2_thin") == 2  # a new persona


def test_thin_variants_that_all_fail_fall_back() -> None:
    bad = json.dumps(
        {
            "variants": [
                {
                    "subjects": [{"text": "We help you get orders", "type": "growth"}],
                    "body": ["Our leading tool helps. Which one?"],
                }
            ]
        }
    )
    model = ScriptedModel(email_v2_thin=[bad])
    outcome = _service(model, research=SiteResearch(text="")).attempt(_inputs())
    assert (
        outcome.kind == "FALLBACK" and "banned_word" in outcome.tags["fallback_reason"]
    )


def test_link_policy_and_sample_offer_are_settings() -> None:
    model = ScriptedModel()
    _service(model).attempt(_inputs(objective=_config(link_policy="none")))
    assert _prospect_of(model)["link"] == {"allowed": False, "url": None}
    campaign = json.loads(model.writer_messages[0][1]["content"])["CAMPAIGN"]
    assert campaign["product"]["sample_list_offer"] is False
    model = ScriptedModel()
    _service(model).attempt(_inputs(objective=_config(link_policy="follow_ups")))
    assert _prospect_of(model)["link"]["allowed"] is False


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
    assert (
        g["prompt_version"] == ENGINE_V2_PROMPT_VERSION and g["tags"]["engine"] == "v2"
    )
    assert store.attempts[0]["prompt_version"] == ENGINE_V2_PROMPT_VERSION
    assert store.tokens["cost"] == g["tags"]["cost_micros"]
    assert len(recent_calls) == 1
    assert _prospect_of(model)["avoid_subjects"] == ["Old subject here"]


# -- the dry run ----------------------------------------------------------------


def test_dry_run_v2_over_the_twenty_fixtures_offline() -> None:
    model, printed = ScriptedModel(), []
    rows = dry_run.run_v2(
        PROSPECTS,
        PRODUCT,
        model=model,
        engine=_engine(),
        max_rs=100,
        echo=printed.append,
    )
    assert len(rows) == 20 and all("cost_rs" in r for r in rows)
    by_id = {r["id"]: r for r in rows}
    for p in PROSPECTS:
        assert by_id[p["id"]]["evidence_level"] == p["expect"]["level"], p["id"]
    written = [r for r in rows if r["kind"] == "GENERATED"]
    assert len(written) >= 16, [r["path"] for r in rows]
    # Every draft is kept and printed in full, rejected ones too, with progress.
    assert all(r["drafts"] for r in rows)
    assert len(printed) == 20 and printed[0].startswith("=" * 78)
    assert (
        "[1/20] rich-auto-parts" in printed[0] and "subject [next_buyer]" in printed[0]
    )
    assert "hard: none" in printed[0]
    # THIN variants: one call per persona across the batch, never a fake fact.
    thin = [r for r in rows if r["evidence_level"] == "THIN"]
    assert all(r["facts_used"] == [] for r in thin)
    assert model.count("email_v2_thin") == len({r["tags"]["persona"] for r in thin})
    summary = dry_run.summary(rows)
    assert summary["written"] == len(written) and summary["emails"] == 20
    v1 = dry_run.run(PROSPECTS, PRODUCT, writer=FakeModel(), judge=model, max_rs=100)
    report = {
        "v1": {"models": {}, "summary": dry_run.summary(v1), "rows": v1},
        "v2": {"models": {}, "summary": summary, "rows": rows},
    }
    table = dry_run.side_by_side(report)
    assert len(table.splitlines()) == 1 + 20 + 2 and "rich-auto-parts" in table
