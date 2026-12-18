"""E2/E2b/E2c: email engine v2 -- a code-picked lead fact, angle and buyer fact, a
short writer call (their_buyers first), hard and soft code checks, one rewrite
on hard problems only, a timeout retried once, a code-added link line, approved
THIN emails by persona (no AI), the judge as a log-only option, tags, the
per-workspace switch and the dry run. Offline: a scripted fake model, no
network, no database."""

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
    SUBJECT_TYPES,
    WRITER_SCHEMA,
    WRITER_SYSTEM_PROMPT,
    CheckContext,
    Draft,
    EngineV2,
    check_draft,
    hard_problems,
    parse_draft,
    pick_buyer_fact,
    pick_fact,
    recent_from,
    strip_sign_off,
    third_person,
    tidy,
)
from app.modules.personalization.evidence import EvidenceFact
from app.modules.personalization.fake_model import FakeModel
from app.modules.personalization.playbook import persona_of
from app.modules.personalization.ports import (
    ModelRateLimited,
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
THIN_EMAILS = OBJECTIVE["product"]["thin_emails"]
LINK_LINE = "Try it free, no card needed: https://signup.example.com/quickicp"
# No sign_off in the fixture and no mailbox name in _inputs: "Regards," + product.
SIGN_OFF = "Regards,\nQuickICP"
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


def _buyers(prospect: dict) -> str:
    """Who buys from them, from the buyer fact (else the lead fact): its last two
    words, like a writer naming "tractor makers"."""
    fact = prospect.get("BUYER_FACT") or prospect["THE_FACT"]
    words = [w for w in fact["text"].split() if not any(c.isdigit() for c in w)]
    return " ".join(w.strip(".,") for w in words[-2:]).lower()


def good_draft(prospect: dict, n: int = 0) -> dict:
    """A draft that passes every hard check for the prospect it was asked about."""
    fact = prospect["THE_FACT"]
    city = _lead(prospect, "City", "your area")
    buyers = _buyers(prospect)
    body = [
        f"Your website says: {fact['text']} {OPENINGS[n % 4]}",
        MIDDLES[n % 4].format(city=city),
        f'With QuickICP, you type "purchase heads at {buyers} in Nagpur with 50+ '
        'staff" and see which firms match, who decides there and how to reach them.',
        QUESTIONS[n % 4],
    ]
    return {
        "their_buyers": buyers,
        "fact_id": fact["id"],
        "subjects": [
            {"text": "Who could be your next buyer this year?", "type": "next_buyer"},
            {
                "text": f"The {buyers} in {city} who have not heard",
                "type": "their_buyers",
            },
            {"text": "Where your next market could be", "type": "next_market"},
            {"text": "What the next stage of growth needs", "type": "growth"},
            {"text": "The next customer like your best one", "type": "next_buyer"},
        ],
        "body": body,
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
    {"text": "The buyers in country number 10", "type": "their_buyers"},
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
        _draft(body, ({"text": subject or "x", "type": "their_buyers"},)), ctx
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
        ([*BODY, "https://evil.example.com/x"], "link_in_body"),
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


def test_the_writer_never_writes_the_link() -> None:
    url = OBJECTIVE["product"]["signup_url"]
    assert hard_problems(BODY, _ctx()) == []
    codes = {c for c, _ in hard_problems([*BODY[:3], f"{BODY[3]} {url}"], _ctx())}
    assert "link_in_body" in codes
    assert "link_in_body" in {c for c, _ in hard_problems([*BODY, "www.x.in"], _ctx())}


def test_subjects_hard_rules_skip_a_subject_and_soft_rules_only_rank() -> None:
    subjects = (
        {"text": "We help you get orders fast", "type": "growth"},
        {"text": "QuickICP for your sales team today", "type": "next_buyer"},
        {"text": "Your next buyer is waiting here!", "type": "next_buyer"},
        {"text": "Your 25 export markets and the next one", "type": "next_market"},
        {"text": "Next country", "type": "their_buyers"},  # too short: soft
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
    draft = replace(_draft(plain, SUBJECTS[:1]), their_buyers="forging buyers")
    soft = check_draft(draft, _ctx(evidence=FACT)).soft
    assert {"too_short", "no_guess_wording", "subject_types"} <= set(soft)
    text = "\n".join(BODY)
    recent = (recent_from("Old subject", text),)
    check = check_draft(_draft(), _ctx(recent=recent))
    assert check.near_duplicate and "body_similar" in check.soft and check.hard == ()
    follow = check_draft(
        _draft(), _ctx(step=2, previous_body=text, subject_fixed="Re: x")
    )
    # The same email again is hard since E2d; some overlap only scores.
    assert "repeats_previous_point" in follow.codes and follow.subject == "Re: x"
    overlap = _with(1, "A new firm in Nagpur may buy from someone else, probably.")
    partly = check_draft(
        _draft(overlap),
        _ctx(
            step=2,
            previous_body="\n".join(_with(0, "Hi, a new start here.")),
            subject_fixed="x",
        ),
    )
    assert "repeats_previous" in partly.soft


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
    assert outcome.prompt_version == ENGINE_V2_PROMPT_VERSION == "e2-5"
    assert model.v2_calls == [("email_v2", "gpt-4o-mini")] and model.max_tokens == [450]
    tags = outcome.tags
    assert tags["fact_type"] == "REACH" and tags["angle"] == "reach-next-place"
    assert tags["persona"] == "sales_head" and tags["rewrites"] == 0
    assert tags["codes"] == [] and "judge" not in tags  # the judge is off by default
    assert outcome.cost_micros == tags["cost_micros"] > 0
    assert len(json.dumps(tags)) < 4096  # the 0052 column check
    # The site's "We supply" reaches the writer as the company (E2d).
    assert [f.text for f in outcome.facts_used] == [
        "Shakti Forgings supplies 14 OEMs across India and export forgings to 9 "
        "countries."
    ]
    assert "<p>Hi Rohit,</p>" in outcome.body_html and "QuickICP" in outcome.body_html
    # Fixed part first (cached): instructions, then product data and examples.
    messages = model.writer_messages[0]
    campaign = json.loads(messages[1]["content"])["CAMPAIGN"]
    assert (
        campaign["STYLE_EXAMPLES"] == EXAMPLES
        and "Shakti" not in messages[1]["content"]
    )
    prospect = _prospect_of(model)
    assert prospect["THE_FACT"]["text"].startswith("Shakti Forgings supplies 14 OEMs")
    assert "EVIDENCE" not in prospect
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
    # The bad middle also makes it too short: that is in the same one rewrite.
    assert fix["problems"] == [
        "Remove 'leading'.",
        "The body is too short: write 75 to 120 words.",
    ]
    assert "Our leading tool may help every team." in fix["draft"]["body"]
    assert _tokens(model.writer_messages[1]) < 2500


def test_two_failed_drafts_send_an_approved_email_with_their_cost() -> None:
    """E2e correction 1: the rejected draft's codes are info only; the final
    approved email is valid (no failure codes) and says it was used."""
    model = ScriptedModel(email_v2=[_bad, _bad])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.failure_codes == ()
    tags = outcome.tags
    assert tags["thin"] == "approved" and tags["approved_why"] == "draft_rejected"
    assert tags["rejected_draft_codes"] == ["banned_word", "too_short"]
    assert "fallback_reason" not in tags and tags["codes"] == []
    assert outcome.facts_used == () and tags["fact_type"] is None
    sent = [e for e in THIN_EMAILS if e["subject"] == outcome.subject]
    assert sent and tags["approved_key"]
    assert outcome.cost_micros > 0 and outcome.prompt_version == "e2-5"


def test_two_failed_drafts_without_approved_emails_send_the_reference() -> None:
    model = ScriptedModel(email_v2=[_bad, _bad])
    outcome = _service(model).attempt(_inputs(objective=_config(thin_emails=[])))
    assert (
        outcome.kind == "FALLBACK" and outcome.subject == PRODUCT["reference_subject"]
    )
    assert outcome.tags["fallback_reason"] == ["banned_word"]
    assert outcome.failure_codes == ()


def _plain_draft(prospect):
    """Long enough, but no guess wording (a soft problem only)."""
    data = good_draft(prospect)
    data["body"][1] = (
        "A company in Nagpur that opened a new unit last month needs a supplier "
        "for its first big order, and its purchase team picks one within weeks "
        "of the start."
    )
    return json.dumps(data)


def test_soft_problems_never_rewrite_or_fall_back() -> None:
    model = ScriptedModel(email_v2=[_plain_draft])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and model.count("email_v2") == 1
    assert "no_guess_wording" in outcome.tags["soft"]
    assert outcome.tags["angle"] != "thin-persona"


def _short(prospect):
    data = good_draft(prospect)
    data["body"] = data["body"][2:]  # no fact, no guess: short and plain
    return json.dumps(data)


def test_too_short_is_rewritten_then_replaced_by_an_approved_email() -> None:
    model = ScriptedModel(email_v2=[_short, _short])
    outcome = _service(model).attempt(_inputs())
    assert model.count("email_v2") == 2 and outcome.tags["rewrites"] == 1
    assert "too short" in _prospect_of(model, 1)["FIX"]["problems"][-1]
    assert outcome.kind == "GENERATED" and outcome.tags["thin"] == "approved"
    assert outcome.tags["rejected_draft_codes"] == ["too_short"]


def test_too_short_fixed_by_the_rewrite_is_sent() -> None:
    model = ScriptedModel(email_v2=[_short])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["rewrites"] == 1
    assert outcome.tags["angle"] != "thin-persona"
    assert "too_short" not in outcome.tags["soft"]


def test_too_short_without_approved_emails_sends_the_reference() -> None:
    model = ScriptedModel(email_v2=[_short, _short])
    outcome = _service(model).attempt(_inputs(objective=_config(thin_emails=[])))
    assert outcome.kind == "FALLBACK"
    assert outcome.tags["fallback_reason"] == ["too_short"]


def test_no_rewrite_from_the_budget_warning_share() -> None:
    model = ScriptedModel(email_v2=[_bad])
    outcome = _service(model).attempt(_inputs(allow_rewrite=False))
    assert model.count("email_v2") == 1 and outcome.tags["rewrites"] == 0
    assert outcome.kind == "GENERATED"
    assert outcome.tags["approved_why"] == "draft_rejected"


def test_a_rewrite_error_keeps_nothing_unchecked() -> None:
    model = ScriptedModel(email_v2=[_bad, ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert outcome.tags["rewrite_error"] == "model_timeout"
    assert outcome.kind == "GENERATED"
    assert outcome.tags["approved_why"] == "draft_rejected"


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
    # E2e: a follow-up is an approved email, never AI-written.
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs(step_position=2, previous=previous))
    assert outcome.kind == "GENERATED" and outcome.tags["angle"] == "thin-persona"
    assert model.count("email_v2") == 0 and outcome.tags["approved_why"] == "follow_up"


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


def test_a_timeout_is_retried_once_then_the_reference_is_sent() -> None:
    model = ScriptedModel(email_v2=[ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["timeouts"] == 1
    assert model.count("email_v2") == 2
    model = ScriptedModel(email_v2=[ModelTimeout(), ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "FALLBACK" and model.count("email_v2") == 2
    assert outcome.tags["fallback_reason"] == ["model_timeout"]
    assert outcome.subject == PRODUCT["reference_subject"]


def test_other_first_writer_errors_are_left_to_the_runner() -> None:
    with pytest.raises(ModelRateLimited):
        _service(ScriptedModel(email_v2=[ModelRateLimited()])).attempt(_inputs())


def test_link_line_is_added_by_code_per_link_policy() -> None:
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs())
    assert "link" not in _prospect_of(model)  # the writer never sees it
    assert outcome.body_html.count("https://signup.example.com/quickicp") == 2
    assert "<p>Try it free, no card needed: <a href=" in outcome.body_html
    assert outcome.tags["link"] is True
    for policy, step in (("none", 1), ("follow_ups", 1)):
        model = ScriptedModel()
        objective = _config(link_policy=policy)
        out = _service(model).attempt(_inputs(objective=objective, step_position=step))
        assert "signup.example.com" not in out.body_html and out.tags["link"] is False
    campaign = json.loads(model.writer_messages[0][1]["content"])["CAMPAIGN"]
    assert campaign["product"]["sample_list_offer"] is False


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
    # No sign_off in the product data -> "Regards," + the product name.
    assert store.message["body"].endswith("<p>Regards,<br>QuickICP</p>")


# -- the dry run ----------------------------------------------------------------


def test_dry_run_v2_over_every_fixture_offline() -> None:
    model, printed = ScriptedModel(), []
    rows = dry_run.run_v2(
        PROSPECTS,
        PRODUCT,
        model=model,
        engine=_engine(),
        max_rs=100,
        echo=printed.append,
    )
    assert len(rows) == 23 and all("cost_rs" in r for r in rows)
    by_id = {r["id"]: r for r in rows}
    for p in PROSPECTS:
        assert by_id[p["id"]]["evidence_level"] == p["expect"]["level"], p["id"]
    written = [r for r in rows if r["kind"] == "GENERATED"]
    assert len(written) >= 16, [r["path"] for r in rows]
    # Every draft is kept and printed in full, rejected ones too, with progress.
    assert all(r["drafts"] for r in rows)
    assert len(printed) == 23 and printed[0].startswith("=" * 78)
    assert (
        "[1/23] rich-auto-parts" in printed[0] and "subject [next_buyer]" in printed[0]
    )
    assert "hard: none" in printed[0]
    # THIN evidence: the approved email for the persona, no AI, no fake fact.
    thin = [r for r in rows if r["evidence_level"] == "THIN"]
    assert thin and all(r["facts_used"] == [] and r["cost_rs"] == 0 for r in thin)
    assert all(r["path"] == "approved thin email" for r in thin), thin
    summary = dry_run.summary(rows)
    assert summary["written"] == len(written) and summary["emails"] == 23
    assert summary["approved_thin"] == len(thin)
    follow_ups = [r for r in rows if r["step"] > 1]
    assert follow_ups and all(r["path"] == "approved follow-up" for r in follow_ups)
    assert all(r["cost_rs"] == 0 for r in follow_ups)
    v1 = dry_run.run(PROSPECTS, PRODUCT, writer=FakeModel(), judge=model, max_rs=100)
    report = {
        "v1": {"models": {}, "summary": dry_run.summary(v1), "rows": v1},
        "v2": {"models": {}, "summary": summary, "rows": rows},
    }
    table = dry_run.side_by_side(report)
    assert len(table.splitlines()) == 1 + 23 + 2 and "rich-auto-parts" in table


# -- E2c: the real bad drafts of the gpt-4o-mini dry run ------------------------

KAVACH = next(p for p in PROSPECTS if p["id"] == "rich-software")
KAVACH_FACTS = (
    "Kavach builds payroll and attendance software used by 3,000+ factories.\n"
    "Offices in Pune, Chennai and Ahmedabad support customers in 12 states."
)


def _kavach_ctx(**kw) -> CheckContext:
    return _ctx(
        fact="Offices in Pune, Chennai and Ahmedabad support customers in 12 states.",
        company="Kavach Infosoft",
        evidence=KAVACH_FACTS,
        own_industry=("software",),
        city="Ahmedabad",
        **kw,
    )


KAVACH_BODY = [
    "Kavach has offices in Pune, Chennai and Ahmedabad and serves 12 states. "
    "Which state is number 13?",
    "It may be a factory near Pune that still runs payroll on Excel and opened a "
    "second shed this year, but nobody from your team has called it yet.",
    'With QuickICP, you type "HR heads at factories in Indore with 200+ workers" '
    "and get the names, verified emails and phone numbers.",
    "Which state has the most factories you have not reached?",
]
KAVACH_SUBJECTS = (
    {"text": "The factories in state number 13", "type": "their_buyers"},
)


def _kavach(body=KAVACH_BODY, buyers="factories", subjects=KAVACH_SUBJECTS) -> Draft:
    return Draft("E2", tuple(subjects), tuple(body), buyers)


def test_1_their_buyers_come_from_the_evidence_never_own_industry() -> None:
    check = check_draft(_kavach(), _kavach_ctx())
    assert check.hard == (), check.hard
    # The real bad draft: a payroll software maker's buyers as "software buyers".
    bad = _kavach(
        [
            *KAVACH_BODY[:2],
            'With QuickICP, you type "software buyers in Pune" and get the names.',
            KAVACH_BODY[3],
        ],
        buyers="software buyers in Pune",
        subjects=({"text": "Software buyers in Pune this year", "type": "growth"},),
    )
    codes = check_draft(bad, _kavach_ctx()).codes
    assert "own_industry_buyers" in codes
    invented = check_draft(replace(_kavach(), their_buyers="hospitals"), _kavach_ctx())
    assert {"buyers_not_in_evidence", "search_not_their_buyers"} <= set(invented.codes)


def test_1_the_writer_gets_the_lead_fact_and_the_buyer_fact() -> None:
    model = ScriptedModel()
    research = SiteResearch()
    research.outcome = dry_run._research_of(KAVACH["pages"])
    _service(model, research=research).attempt(
        _inputs(frozen_variables=KAVACH["person"])
    )
    prospect = _prospect_of(model)
    assert prospect["THE_FACT"]["type"] == "REACH"
    assert "3,000+ factories" in prospect["BUYER_FACT"]["text"]
    schema = model.writer_messages[0][0]["content"]
    assert "their_buyers" in schema and "software buyers" in schema
    facts = [_fact(1, "REACH"), _fact(2, "OFFERING", 9), _fact(3, "CUSTOMERS", 1)]
    assert pick_buyer_fact(facts, facts[0]).id == "E3"
    assert pick_buyer_fact(facts[:1], facts[0]) is None


@pytest.mark.parametrize(
    "search",
    ["'factories in Indore'", "‘factories in Indore’", "“factories in Indore”"],
)
def test_2_single_double_and_curly_quotes_are_example_searches(search: str) -> None:
    body = [*KAVACH_BODY[:2], f"You type {search} and get the names.", KAVACH_BODY[3]]
    assert check_draft(_kavach(body), _kavach_ctx()).hard == ()


def test_2_manufacturers_in_pune_in_single_quotes_is_no_unsupported_name() -> None:
    body = [
        *KAVACH_BODY[:2],
        "You type 'manufacturers in Pune' and they're all there.",
        KAVACH_BODY[3],
    ]
    # The real false block: the quoted search was not seen and Pune's
    # 'manufacturers' raised unsupported_name.
    assert hard_problems(body, _kavach_ctx()) == []


@pytest.mark.parametrize(
    "words",
    [
        "factories needing payroll software",
        "factories looking for an HR tool",
        "factories that want payroll help",
        "factories with expansion underway",
        "factories ready to buy",
        "factories interested in payroll",
    ],
)
def test_2_no_intent_words_inside_the_example_search(words: str) -> None:
    body = [*KAVACH_BODY[:2], f'You type "{words} in Indore" and see.', KAVACH_BODY[3]]
    assert "search_intent" in check_draft(_kavach(body), _kavach_ctx()).codes


def test_2_next_place_angle_needs_another_city() -> None:
    body = [
        *KAVACH_BODY[:2],
        'You type "factories in Ahmedabad" and see.',
        *KAVACH_BODY[3:],
    ]
    assert check_draft(_kavach(body), _kavach_ctx()).hard == ()
    next_place = check_draft(_kavach(body), _kavach_ctx(next_place=True))
    assert next_place.codes == ("search_same_place",)
    no_place = [
        *KAVACH_BODY[:2],
        'You type "factories with 200+ workers".',
        *KAVACH_BODY[3:],
    ]
    # Since E2d a search without a named place blocks (search_shape).
    assert "search_shape" in check_draft(_kavach(no_place), _kavach_ctx()).codes


def test_3_subjects_curious_questions_and_specific_first() -> None:
    subjects = (
        {"text": "Curious about your next factory buyer?", "type": "growth"},
        {"text": "Who could be your next factory buyer", "type": "next_buyer"},
        {"text": "Who are the buyers in Vadodara now?", "type": "next_market"},
        {"text": "Which factories near Pune have not heard?", "type": "their_buyers"},
    )
    check = check_draft(_kavach(subjects=subjects), _kavach_ctx())
    assert check.subject == subjects[3]["text"] and check.hard == ()
    only_generic = check_draft(_kavach(subjects=subjects[:3]), _kavach_ctx())
    assert only_generic.subject == subjects[2]["text"]
    assert "subject_generic" in only_generic.soft
    none = check_draft(_kavach(subjects=subjects[:2]), _kavach_ctx())
    assert none.codes == ("no_valid_subject",) and "Curious" in none.hard[0][1]
    prompt = WRITER_SYSTEM_PROMPT
    assert '"curious"' in prompt and "curiosity" not in SUBJECT_TYPES


@pytest.mark.parametrize(
    "middle",
    [
        "Many companies find it hard to reach new buyers.",
        "Many teams spend hours on lists.",
        "It is hard. Many firms miss the new ones.",
        "Many businesses grow by referral.",
        "Sales teams often struggle to find the right person.",
        "Teams may face many challenges with new markets.",
    ],
)
def test_4_vague_middle_paragraphs_are_blocked(middle: str) -> None:
    body = [KAVACH_BODY[0], middle, *KAVACH_BODY[2:]]
    assert "vague_middle" in check_draft(_kavach(body), _kavach_ctx()).codes


def test_5_link_line_wording_comes_from_project_data() -> None:
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs())
    text = dry_run.html_to_text(outcome.body_html)
    assert text.rstrip().endswith(f"{LINK_LINE}\n\n{SIGN_OFF}")
    assert "link" not in WRITER_SCHEMA["schema"]["properties"]
    other = _config(link_text="Start free:")
    outcome = _service(ScriptedModel()).attempt(_inputs(objective=other))
    text = dry_run.html_to_text(outcome.body_html)
    assert text.rstrip().endswith(
        f"Start free: https://signup.example.com/quickicp\n\n{SIGN_OFF}"
    )


@pytest.mark.parametrize(
    ("title", "persona", "subject"),
    [
        ("Managing Director", "owner", "Where will your next big customer come from?"),
        (
            "Country Head India",
            "country_head",
            "Where will your next big customer come from?",
        ),
        ("Sales Head", "sales_head", "The work that happens before a good sales call"),
        (
            "Business Development Manager",
            "bd",
            "The work that happens before a good sales call",
        ),
        (
            "Territory Manager",
            "territory",
            "The work that happens before a good sales call",
        ),
        (
            "Relationship Manager",
            "other",
            "The work that happens before a good sales call",
        ),
        ("Marketing Manager", "marketing", "Who actually reads your campaign emails?"),
    ],
)
def test_6_thin_evidence_sends_the_approved_email_with_no_ai(
    title: str, persona: str, subject: str
) -> None:
    model = ScriptedModel()
    person = {**PERSON, "title": title}
    outcome = _service(model, research=SiteResearch(text="")).attempt(
        _inputs(frozen_variables=person)
    )
    assert model.v2_calls == [] and outcome.cost_micros == 0
    assert outcome.kind == "GENERATED" and outcome.subject == subject
    assert outcome.tags["persona"] == persona and outcome.tags["thin"] == "approved"
    assert outcome.facts_used == () and outcome.tags["angle"] == "thin-persona"
    text = dry_run.html_to_text(outcome.body_html)
    assert text.startswith("Hi Rohit,")
    assert text.rstrip().endswith(f"{LINK_LINE}\n\n{SIGN_OFF}")


def test_6_the_seven_thin_emails_pass_every_hard_check() -> None:
    assert ProductData.model_validate(OBJECTIVE["product"]).thin_emails[2].personas == [
        "marketing"
    ]
    for email in THIN_EMAILS:
        draft = Draft(
            "",
            ({"text": email["subject"], "type": "thin"},),
            tuple(email["body"].split("\n")),
        )
        check = check_draft(draft, _ctx(fact="", company="Om Tools"))
        assert check.hard == (), (email["subject"], check.hard)


def test_6_no_thin_email_for_the_persona_sends_another_approved_one() -> None:
    model = ScriptedModel()
    objective = _config(thin_emails=THIN_EMAILS[2:3])  # marketing only
    outcome = _service(model, research=SiteResearch(text="")).attempt(
        _inputs(objective=objective)
    )
    assert outcome.kind == "GENERATED" and model.v2_calls == []
    assert outcome.tags["approved_persona"] == "other"
    assert outcome.subject == THIN_EMAILS[2]["subject"]


def test_6_no_approved_email_at_all_sends_the_reference() -> None:
    model = ScriptedModel()
    outcome = _service(model, research=SiteResearch(text="")).attempt(
        _inputs(objective=_config(thin_emails=[]))
    )
    assert outcome.kind == "FALLBACK" and model.v2_calls == []
    assert outcome.tags["fallback_reason"] == ["thin_no_email"]


def test_7_a_follow_up_never_reuses_the_previous_question_or_search() -> None:
    previous = "\n".join(["Hi Neha,", *KAVACH_BODY])
    ctx = _kavach_ctx(step=2, previous_body=previous, subject_fixed="Re: x")
    codes = check_draft(_kavach(), ctx).codes
    assert {"repeats_previous_question", "repeats_previous_search"} <= set(codes)
    new_point = [
        "One more thought on your 12 states.",
        "A factory that opened a second shed probably hires 50 new workers first, "
        "and its HR head may still count attendance on paper.",
        'You can ask QuickICP for "HR heads at factories in Nagpur with 200+ workers".',
        "Would Nagpur be a good place to test this?",
    ]
    assert check_draft(_kavach(new_point), ctx).hard == ()
    assert "never reuse its question or its search" in WRITER_SYSTEM_PROMPT


def test_9_double_punctuation_is_cleaned_in_code() -> None:
    assert tidy("Which city has the most factories??") == (
        "Which city has the most factories?"
    )
    assert tidy("Is Indore next?.") == "Is Indore next?"
    assert tidy("Good,, then.") == "Good, then."
    data = good_draft(_prospect_of_first())
    data["body"][-1] = "Which state is next??"
    data["subjects"][0]["text"] = "Who buys next??"
    draft = parse_draft(json.dumps(data))
    assert draft.paragraphs[-1] == "Which state is next?"
    assert draft.subjects[0]["text"] == "Who buys next?"


def _prospect_of_first() -> dict:
    model = ScriptedModel()
    _service(model).attempt(_inputs())
    return _prospect_of(model)


# -- E2d: the real bad drafts of dry run c ------------------------------------


def test_d1_we_about_the_prospect_is_the_wrong_speaker() -> None:
    # The real bad draft: their site's first person copied as the sender's.
    body = _with(0, "We supply 14 OEMs across India. So which is OEM number 15?")
    ctx = _ctx(evidence=FACT)
    assert "wrong_speaker" in {c for c, _ in hard_problems(body, ctx)}
    ours = _with(0, "Our 14 OEMs across India are a strong base. Who is next?")
    assert "wrong_speaker" in {c for c, _ in hard_problems(ours, ctx)}
    fine = _with(0, "Shakti Forgings supplies 14 OEMs across India. Who is next?")
    assert hard_problems(fine, ctx) == []
    # "we" about the sender, or the country "US", is no fact about them.
    assert hard_problems(_with(1, "We may see a buyer in Pune grow now."), ctx) == []
    assert hard_problems(_with(1, "It may be a buyer in the US."), ctx) == []


def test_d1_their_site_first_person_reaches_the_writer_as_the_company() -> None:
    name = "Shakti Forgings Pvt Ltd"
    assert third_person("We supply 14 OEMs across India.", name) == (
        "Shakti Forgings supplies 14 OEMs across India."
    )
    assert third_person("We are an ISO 9001 forge.", name) == (
        "Shakti Forgings is an ISO 9001 forge."
    )
    assert third_person("We've grown to 9 countries.", "Kavach") == (
        "Kavach has grown to 9 countries."
    )
    assert third_person("Our plant also serves tractor makers.", "Kavach") == (
        "Kavach's plant also serves tractor makers."
    )
    assert third_person("Talk to us. We also export.", "Om Tools") == (
        "Talk to Om Tools. Om Tools also exports."
    )
    assert third_person("Exports to the US.", name) == "Exports to the US."
    model = ScriptedModel()
    _service(model).attempt(_inputs())
    sent = json.dumps(_prospect_of(model))
    assert "We supply" not in sent and "Shakti Forgings supplies 14 OEMs" in sent


@pytest.mark.parametrize(
    "search",
    [
        "contractors with 50+ projects in Pune",
        "dairy farms in Gujarat with 10+ acres",
        "forging buyers in cities near Pune",
        "tractor makers in states where Shakti isn't present",
        "tractor makers with 200+ employees",  # no place
        "tractor makers in India",  # a country, not a city, state or region
    ],
)
def test_d2_example_search_names_a_place_and_sizes_only_in_employees(
    search: str,
) -> None:
    body = _with(2, f'With QuickICP, you type "{search}" and get the people.')
    assert "search_shape" in {c for c, _ in hard_problems(body, _ctx())}


def test_d2_good_searches_narrowing_lines_and_quoted_remarks_pass() -> None:
    for search in (
        "pump manufacturers in Pune with 50+ employees",
        "purchase heads at auto component makers in Chennai",
        "steel fabricators across Gujarat with 100+ workers",
    ):
        body = _with(2, f'With QuickICP, you type "{search}" and get the people.')
        assert hard_problems(body, _ctx()) == [], search
    narrowing = _with(
        2,
        'You type "forging buyers in Nagpur". Then narrow it, like "only companies '
        'with more than 20 employees".',
    )
    assert hard_problems(narrowing, _ctx()) == []
    remark = _with(
        1, 'The desk may say "please send an email", and it ends there probably.'
    )
    assert hard_problems(remark, _ctx()) == []


def test_d3_customer_number_is_the_fact_number_plus_one() -> None:
    fact = "ProArc: 2,000+ customers use our cutting machines."
    ok = _with(0, "2,000+ customers use your machines. Who is customer number 2,001?")
    assert "customer_number" not in {c for c, _ in hard_problems(ok, _ctx(fact=fact))}
    bad = _with(0, "2,000+ customers use your machines. Who is customer number 2,500?")
    assert "customer_number" in {c for c, _ in hard_problems(bad, _ctx(fact=fact))}
    guessed = _with(0, "You supply 14 OEMs. Who is customer number 101?")
    assert "customer_number" in {c for c, _ in hard_problems(guessed, _ctx())}


def test_d3_a_year_from_the_fact_drops_only_that_subject() -> None:
    fact = "Shakti Forgings has made crankshafts since 1988 for 14 OEMs."
    subjects = (
        {"text": "Since 1988, who buys your crankshafts next?", "type": "growth"},
        {"text": "The OEM number 15 for your crankshafts", "type": "their_buyers"},
    )
    body = _with(0, "Shakti Forgings supplies 14 OEMs. So which is OEM number 15?")
    check = check_draft(_draft(body, subjects), _ctx(fact=fact))
    assert check.hard == () and check.subject == subjects[1]["text"]
    only_year = check_draft(_draft(body, subjects[:1]), _ctx(fact=fact))
    assert only_year.codes == ("no_valid_subject",)
    assert "1988" in only_year.hard[0][1]


def test_d4a_a_bad_unchosen_subject_only_drops_that_subject() -> None:
    # The real false block: one "packaging buyer" subject failed the whole email.
    evidence = "Shakti Forgings makes crankshafts for tractor makers.\n" + FACT
    ctx = _ctx(evidence=evidence, own_industry=("packaging",))
    subjects = (
        {"text": "Packaging buyers in Pune this year", "type": "their_buyers"},
        {"text": "Which tractor makers buy your crankshafts next?", "type": "growth"},
    )
    draft = replace(_draft(subjects=subjects), their_buyers="tractor makers")
    body = _with(2, 'You type "tractor makers in Nagpur" and get the people.')
    check = check_draft(replace(draft, paragraphs=tuple(body)), ctx)
    assert check.hard == (), check.hard
    assert check.subject == subjects[1]["text"]


@pytest.mark.parametrize(
    ("evidence", "buyers", "search"),
    [
        ("Seeds and tools for every farm in Punjab.", "farmers", "farmers in Punjab"),
        (
            "A distribution network of 40 partners in Gujarat.",
            "dealers",
            "dealers in Gujarat",
        ),
        (
            "Pumps sold through dealers in 11 states.",
            "distributors",
            "distributors in Gujarat",
        ),
    ],
)
def test_d4b_word_families_from_the_evidence_are_accepted(
    evidence: str, buyers: str, search: str
) -> None:
    body = _with(2, f'With QuickICP, you type "{search}" and get the people.')
    subjects = ({"text": f"The {buyers} who have not heard of you", "type": "x"},)
    draft = replace(_draft(body, subjects), their_buyers=buyers)
    codes = check_draft(draft, _ctx(fact=evidence, evidence=evidence)).codes
    assert not {"buyers_not_in_evidence", "search_not_their_buyers"} & set(codes)


def _new_point(prospect: dict) -> str:
    data = good_draft(prospect, 2)
    data["body"][0] = "One more thought on your 9 export countries."
    data["body"][2] = data["body"][2].replace("in Nagpur", "in Indore")
    return json.dumps(data)


def test_d5_a_follow_up_keeps_the_thread_subject_and_makes_a_new_point() -> None:
    first = _service(ScriptedModel()).attempt(_inputs())
    first_text = dry_run.html_to_text(first.body_html)
    for subject in (first.subject, f"Re: {first.subject}"):
        prev = PreviousEmail(subject, first_text, first.angle, (), (), 3)
        model = ScriptedModel(email_v2=[_new_point])
        outcome = _service(model).attempt(_inputs(step_position=2, previous=prev))
        assert outcome.kind == "GENERATED" and outcome.subject == first.subject
    # The same point again (its opening restated) blocks.
    ctx = _ctx(step=2, previous_body="\n".join(BODY), subject_fixed="x")
    again = [BODY[0], "A new firm in Nagpur may buy soon, probably.", *BODY[2:]]
    assert "repeats_previous_point" in check_draft(_draft(again), ctx).codes
    assert "makes ONE new point" in WRITER_SYSTEM_PROMPT


def test_d6_the_dry_run_prints_the_email_exactly_as_sent() -> None:
    printed: list[str] = []
    rows = dry_run.run_v2(
        PROSPECTS[:1],
        PRODUCT,
        model=ScriptedModel(),
        engine=_engine(),
        max_rs=100,
        echo=printed.append,
    )
    sent = rows[0]["sent"]
    assert sent.startswith(f"Subject: {rows[0]['subject']}\n\nHi ")
    assert LINK_LINE in sent and "\n--\n" in sent and "Unsubscribe: " in sent
    assert ">>> as sent:" in printed[0] and f"  > {LINK_LINE}" in printed[0]


def test_d7_several_thin_emails_per_persona_least_used_first() -> None:
    owner = {**PERSON, "title": "Managing Director"}
    service = _service(ScriptedModel(), research=SiteResearch(text=""))
    recent: list = []
    subjects = []
    for _ in range(4):
        out = service.attempt(_inputs(frozen_variables=owner, recent=tuple(recent)))
        assert out.kind == "GENERATED" and out.tags["thin"] == "approved"
        subjects.append(out.subject)
        recent.insert(0, recent_from(out.subject, dry_run.html_to_text(out.body_html)))
    assert subjects == [
        "Where will your next big customer come from?",
        "If your biggest customer stopped ordering tomorrow?",
        "The buyers in the next city don't know you",
        "Where will your next big customer come from?",
    ]
    # A thin follow-up: the thread's subject, and not the email already sent.
    first_text = dry_run.html_to_text(
        service.attempt(_inputs(frozen_variables=owner)).body_html
    )
    prev = PreviousEmail(subjects[0], first_text, "thin-persona", (), (), 3)
    out = service.attempt(
        _inputs(frozen_variables=owner, step_position=2, previous=prev)
    )
    assert out.kind == "GENERATED" and out.subject == subjects[0]
    assert "If your biggest customer" not in out.body_html  # the body is email A
    assert "one or two customers bring" in out.body_html
    assert len(ProductData.model_validate(OBJECTIVE["product"]).thin_emails) == 7


# -- E2e: the sign-off ---------------------------------------------------------

SIGNED = "Best regards,\nNaitik\nQuickICP"


def _text_of(outcome) -> str:
    return dry_run.html_to_text(outcome.body_html).rstrip()


def test_e1_sign_off_follows_the_link_line_in_every_v2_email() -> None:
    signed = _config(sign_off=SIGNED)
    end = f"{LINK_LINE}\n\n{SIGNED}"
    written = _service(ScriptedModel()).attempt(_inputs(objective=signed))
    assert written.kind == "GENERATED" and _text_of(written).endswith(end)
    assert "<p>Best regards,<br>Naitik<br>QuickICP</p>" in written.body_html
    thin = _service(ScriptedModel(), research=SiteResearch(text="")).attempt(
        _inputs(objective=signed)
    )
    assert thin.tags["thin"] == "approved" and _text_of(thin).endswith(end)
    prev = PreviousEmail("Earlier", "Hi Rohit, an older email.", "x", (), (), 3)
    follow = _service(ScriptedModel(email_v2=[_new_point])).attempt(
        _inputs(objective=signed, step_position=2, previous=prev)
    )
    assert follow.kind == "GENERATED" and _text_of(follow).endswith(end)
    assert "sign-off" in WRITER_SYSTEM_PROMPT  # the writer is told code adds it


@pytest.mark.parametrize(
    "tail",
    [
        ["Best regards,", "Naitik"],
        ["Thanks,\nNaitik Shah"],
        ["Regards"],
        ["Cheers, Naitik"],
    ],
)
def test_e1_a_sign_off_written_by_the_model_is_removed(tail: list[str]) -> None:
    def signed_draft(prospect):
        data = good_draft(prospect)
        data["body"] += tail
        return json.dumps(data)

    model = ScriptedModel(email_v2=[signed_draft])
    outcome = _service(model).attempt(_inputs(objective=_config(sign_off="Naitik")))
    assert outcome.kind == "GENERATED" and outcome.tags["rewrites"] == 0
    text = _text_of(outcome)
    assert text.endswith(f"{LINK_LINE}\n\nNaitik") and text.count("Naitik") == 1
    # A question that starts like a closing is the ask, not a sign-off.
    assert strip_sign_off(("Thanks for reading. Which city is next?",)) == (
        "Thanks for reading. Which city is next?",
    )


def test_e1_an_approved_thin_email_with_its_own_sign_off_gets_one() -> None:
    thin = [{**THIN_EMAILS[0], "body": THIN_EMAILS[0]["body"] + "\nRegards,\nOm"}]
    outcome = _service(ScriptedModel(), research=SiteResearch(text="")).attempt(
        _inputs(
            frozen_variables={**PERSON, "title": "Managing Director"},
            objective=_config(thin_emails=thin, sign_off=SIGNED),
        )
    )
    text = _text_of(outcome)
    assert text.endswith(SIGNED) and "Om" not in text.split(LINK_LINE)[0][-20:]
    assert text.count("regards") + text.count("Regards") == 1


def test_e1_sign_off_is_plain_text_up_to_200_characters() -> None:
    product = OBJECTIVE["product"]
    ok = ProductData.model_validate({**product, "sign_off": " Regards, \n Naitik "})
    assert ok.sign_off == "Regards,\nNaitik"
    assert ProductData.model_validate(product).sign_off == ""
    for bad in (
        "<b>Naitik</b>",
        "Regards,<br>Naitik",
        "Naitik &amp; team",
        "Naitik\nhttps://quickicp.example",
        "Naitik\nwww.quickicp.in",
        "Naitik\nquickicp.com",
        "Naitik\nnaitik@quickicp.in",
        "x" * 201,
    ):
        with pytest.raises(ValueError):
            ProductData.model_validate({**product, "sign_off": bad})


def test_e2_sign_off_is_the_configured_text_else_regards_and_the_product() -> None:
    outcome = _service(ScriptedModel()).attempt(_inputs())
    assert _text_of(outcome).endswith(f"{LINK_LINE}\n\n{SIGN_OFF}")  # product name
    own = _service(ScriptedModel()).attempt(
        _inputs(objective=_config(sign_off="Thanks,\nPriya at QuickICP"))
    )
    assert _text_of(own).endswith(f"{LINK_LINE}\n\nThanks,\nPriya at QuickICP")


def test_e3_the_reference_fallback_gets_one_sign_off_never_two() -> None:
    no_approved = _config(thin_emails=[])
    bad = ScriptedModel(email_v2=[_bad, _bad])
    plain = _service(bad).attempt(_inputs(objective=no_approved))
    assert plain.kind == "FALLBACK"
    assert _text_of(plain).endswith(
        "Is list building taking selling time in your "
        "team too?\n\nRegards,\nQuickICP"
    )
    signed_ref = PRODUCT["reference_body_html"] + "<p>Warm regards,<br>Naitik</p>"
    again = _service(ScriptedModel(email_v2=[_bad, _bad])).attempt(
        _inputs(reference_body_html=signed_ref, objective=no_approved)
    )
    text = _text_of(again)
    assert again.kind == "FALLBACK" and text.endswith("Warm regards,\nNaitik")
    assert "Regards,\nQuickICP" not in text
    # Also the budget and attempts-exhausted paths of the runner (one function).
    service = _service(ScriptedModel())
    assert _text_of(service.reference_fallback(_inputs())).endswith(SIGN_OFF)
    # v1 references are untouched.
    v1 = PersonalizationConfig.model_validate(
        {k: v for k, v in OBJECTIVE.items() if k != "product"}
    )
    v1_ref = service.reference_fallback(_inputs(objective=v1))
    assert "Regards" not in v1_ref.body_html


def test_e5_an_approved_follow_up_keeps_the_thread_subject() -> None:
    for prev_subject in (
        "Which tractor makers buy next?",
        "Re: Which tractor makers buy next?",
    ):
        prev = PreviousEmail(prev_subject, "Hi Rohit, an older email.", "x", (), (), 3)
        outcome = _service(ScriptedModel()).attempt(
            _inputs(step_position=2, previous=prev)
        )
        assert outcome.kind == "GENERATED"
        assert outcome.tags["approved_why"] == "follow_up"
        assert outcome.subject == "Which tractor makers buy next?"
    threaded = _service(ScriptedModel()).attempt(
        _inputs(step_position=2, previous=prev, thread_subject="Re: Which tractor")
    )
    assert threaded.subject == "Re: Which tractor"
    first = _service(ScriptedModel(email_v2=[_bad, _bad])).attempt(
        _inputs(objective=_config(thin_emails=[]))
    )
    assert first.subject == PRODUCT["reference_subject"]


def test_e6_the_dry_run_prints_the_sign_off_as_sent() -> None:
    printed: list[str] = []
    product = json.loads(json.dumps(PRODUCT))
    product["objective"]["product"]["sign_off"] = SIGNED
    rows = dry_run.run_v2(
        PROSPECTS[:1],
        product,
        model=ScriptedModel(),
        engine=_engine(),
        max_rs=100,
        echo=printed.append,
    )
    assert f"{LINK_LINE}\n\n{SIGNED}\n\n--\n" in rows[0]["sent"]
    assert "  > Best regards,\n  > Naitik\n  > QuickICP" in printed[0]
