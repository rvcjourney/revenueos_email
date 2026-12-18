"""E2-7: fixes from the real-model dry run of e2-6. Buyers are a company type
that matches buyer; no clear buyer -> an approved email with no retry; template
order GROWTH -> CUSTOMERS with a valid count -> REACH (only with a REACH fact)
-> OFFERING/SIZE; the role decides on THIS product; not_business_buyers by the
whole phrase or its last word. Offline: a scripted fake model."""

from __future__ import annotations

import json

import pytest

from app.modules.personalization import dry_run
from app.modules.personalization.config_schema import ProductData
from app.modules.personalization.engine_v2 import pick_fact
from app.modules.personalization.evidence import pack_from_research
from app.modules.personalization.first_email import (
    DEFAULT_PERSON_WORDS,
    FILL_SYSTEM_PROMPT,
    Blanks,
    FillContext,
    build,
    customer_count_of,
    has_customer_count,
    person_words_of,
    values_of,
)
from tests.test_engine_v2 import (
    OBJECTIVE,
    PROSPECTS,
    ScriptedModel,
    SiteResearch,
    _config,
    _inputs,
    _prospect_of,
    _service,
)

PRODUCT = ProductData.model_validate(OBJECTIVE["product"])
TEMPLATES = PRODUCT.first_emails
ROLES = tuple(PRODUCT.buyer_roles)
NOT_BUSINESS = tuple(PRODUCT.not_business_buyers)


def _ctx(company: str, fact_type: str, source: str, *other: str, **kw) -> FillContext:
    return FillContext(
        company=company,
        fact_type=fact_type,
        source=source,
        evidence="\n".join([source, *other]),
        roles=ROLES,
        not_business=NOT_BUSINESS,
        **kw,
    )


def _codes(blanks: Blanks, ctx: FillContext) -> set[str]:
    return {code for code, _ in build(blanks, ctx, TEMPLATES, ()).problems}


def _fixture(fid: str) -> dict:
    return next(p for p in PROSPECTS if p["id"] == fid)


def _run(fid: str, *scripts) -> tuple:
    """The fixture through the real engine; scripts are the model's blanks."""
    p = _fixture(fid)
    research = SiteResearch()
    research.outcome = dry_run._research_of(p["pages"])
    model = ScriptedModel(first_email_blanks=list(scripts))
    outcome = _service(model, research=research).attempt(
        _inputs(frozen_variables=p["person"])
    )
    return outcome, model


def _blanks(**kw) -> object:
    base = dict.fromkeys(
        (
            "fact",
            "buyer",
            "buyers",
            "role",
            "product",
            "new_site",
            "customer_count",
            "main_city",
            "evidence_place",
        ),
        "",
    )
    return lambda prospect: json.dumps({**base, **kw})


def _lead(fid: str):
    p = _fixture(fid)
    research = dry_run._research_of(p["pages"])
    return pick_fact(pack_from_research(p["person"]["company"], research, "x").facts)


# -- 1. buyers are a company type ---------------------------------------------------

PRESSUREJET = _ctx(
    "Pressure Jet Systems",
    "SIZE",
    "Pressure Jet has 30+ years in high pressure water jetting and industrial "
    "cleaning equipment.",
    own_industry="Industrial Machinery",
    city="Ahmedabad",
)
PJ_FACT = (
    "Pressure Jet has 30+ years in high pressure water jetting and industrial "
    "cleaning equipment."
)


def test_plant_heads_is_no_buyer_type() -> None:
    # The real case: "plant heads at plant heads in Ahmedabad".
    bad = Blanks(
        fact=PJ_FACT,
        buyers="plant heads",
        buyer="plant head",
        role="plant heads",
        main_city="Ahmedabad",
    )
    codes = _codes(bad, PRESSUREJET)
    assert {"buyers_person", "buyers_is_role"} <= codes
    good = Blanks(
        **{**bad.as_tags(), "buyers": "chemical plants", "buyer": "chemical plant"}
    )
    assert _codes(good, PRESSUREJET) == set()


@pytest.mark.parametrize(
    "buyers",
    [
        "sales managers",
        "factory owners",
        "purchase directors",
        "design engineers",
        "safety officers",
        "steel buyers",
        "HR heads",
    ],
)
def test_a_person_word_at_the_end_is_no_buyer_type(buyers: str) -> None:
    blanks = Blanks(fact=PJ_FACT, buyers=buyers, buyer=buyers[:-1], role="owners")
    assert "buyers_person" in _codes(blanks, PRESSUREJET), buyers


def test_a_buyer_role_is_never_buyers() -> None:
    ctx = FillContext(**{**PRESSUREJET.__dict__, "roles": ("procurement team",)})
    blanks = Blanks(
        fact=PJ_FACT,
        buyers="procurement team",
        buyer="procurement team",
        role="procurement team",
    )
    assert {"buyers_person", "buyers_is_role"} <= _codes(blanks, ctx)


@pytest.mark.parametrize(
    ("buyers", "buyer"),
    [
        ("corporate offices", "corporate office"),  # office is no officer
        ("OEMs", "OEM"),
        ("farm dealers", "farm dealer"),
        ("chemical plants", "chemical plant"),
    ],
)
def test_company_types_pass(buyers: str, buyer: str) -> None:
    blanks = Blanks(fact=PJ_FACT, buyers=buyers, buyer=buyer, role="plant heads")
    assert not {"buyers_person", "buyers_not_business", "buyer_not_singular"} & (
        _codes(blanks, PRESSUREJET)
    )


def test_person_words_live_in_config_with_a_safe_default() -> None:
    for word in (
        "head",
        "manager",
        "owner",
        "director",
        "engineer",
        "officer",
        "buyer",
    ):
        assert word in DEFAULT_PERSON_WORDS
    assert person_words_of(PRODUCT) == DEFAULT_PERSON_WORDS
    assert "person_words" not in PRODUCT.model_dump(exclude_none=True)  # same digest
    custom = ProductData.model_validate(
        {**OBJECTIVE["product"], "person_words": ["boss"]}
    )
    assert person_words_of(custom) == ("boss",)
    ctx = FillContext(**{**PRESSUREJET.__dict__, "person_words": ("boss",)})
    blanks = Blanks(
        fact=PJ_FACT, buyers="site bosses", buyer="site boss", role="owners"
    )
    assert "buyers_person" in _codes(blanks, ctx)
    with pytest.raises(ValueError):
        ProductData.model_validate({**OBJECTIVE["product"], "person_words": ["x"] * 41})


def test_the_pressurejet_plant_heads_case_ends_in_an_approved_email() -> None:
    plant_heads = _blanks(
        fact=PJ_FACT.replace("Pressure Jet", "Pressurejet"),
        buyers="plant heads",
        buyer="plant head",
        role="plant heads",
    )
    outcome, model = _run("real-pressurejet", plant_heads, plant_heads)
    assert model.count("first_email_blanks") == 2  # a real mistake gets its retry
    assert outcome.tags["approved_why"] == "blanks_rejected"
    assert "buyers_person" in outcome.tags["rejected_codes"]
    assert "plant heads at plant heads" not in outcome.body_html


# -- 2. buyer and buyers match; no clear buyer -> approved email, no retry ------------


@pytest.mark.parametrize(
    ("buyer", "buyers"),
    [("tractor maker", "truck makers"), ("farm", "hospitals"), ("hospital", "farms")],
)
def test_buyer_must_be_the_singular_of_buyers(buyer: str, buyers: str) -> None:
    blanks = Blanks(fact=PJ_FACT, buyers=buyers, buyer=buyer, role="plant heads")
    assert "buyer_not_singular" in _codes(blanks, PRESSUREJET)


@pytest.mark.parametrize(
    ("buyer", "buyers"),
    [("factory", "factories"), ("OEM", "OEMs"), ("box maker", "box makers")],
)
def test_a_true_singular_passes(buyer: str, buyers: str) -> None:
    blanks = Blanks(fact=PJ_FACT, buyers=buyers, buyer=buyer, role="plant heads")
    assert "buyer_not_singular" not in _codes(blanks, PRESSUREJET)


def test_no_clear_buyer_twice_is_an_approved_email() -> None:
    # e2-8: an empty buyer gets one retry (no retry only for consumers).
    assert _lead("offering-no-buyer").type == "OFFERING"
    empty = _blanks(
        fact="Shah Steel Traders supplies stainless steel sheets, pipes and fittings.",
        product="stainless steel sheets",
    )
    outcome, model = _run("offering-no-buyer", empty, empty)
    assert model.count("first_email_blanks") == 2 and outcome.tags["rewrites"] == 1
    assert outcome.kind == "GENERATED" and outcome.failure_codes == ()
    assert outcome.tags["approved_why"] == "blanks_rejected"
    assert outcome.tags["rejected_codes"] == ["no_buyer"]


def test_the_prompt_has_no_example_the_model_copies() -> None:
    for copied in (
        "hospitals",
        "tractor",
        "will open",
        "Shakti",
        "Pune",
        "Kurla",
        "Mumbai",
        "3,000",
    ):
        assert copied not in FILL_SYSTEM_PROMPT, copied
    assert "never copy words from these instructions" in FILL_SYSTEM_PROMPT
    assert "most commonly USES the product in LEAD_FACT" in FILL_SYSTEM_PROMPT
    assert 'Leave buyers, buyer and role "" only when' in FILL_SYSTEM_PROMPT
    assert "person_words" in FILL_SYSTEM_PROMPT


def test_the_campaign_block_carries_the_person_words() -> None:
    model = ScriptedModel()
    _service(model).attempt(_inputs())
    campaign = json.loads(model.writer_messages[0][1]["content"])["CAMPAIGN"]
    assert campaign["person_words"] == list(DEFAULT_PERSON_WORDS)
    model = ScriptedModel()
    _service(model).attempt(_inputs(objective=_config(person_words=["boss"])))
    campaign = json.loads(model.writer_messages[0][1]["content"])["CAMPAIGN"]
    assert campaign["person_words"] == ["boss"]


# -- 3. template choice ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "buyers"),
    [
        ("Crescent Steel serves 600 builders and fabricators in 4 states.", "builders"),
        (
            "Om Electricals serves 2,500 electrical contractors and panel builders.",
            "electrical contractors",
        ),
        ("Hofmann Drives serves 150 plants from offices in Chennai.", "cement plants"),
        ("Kavach builds payroll software used by 3,000+ factories.", "hospitals"),
    ],
)
def test_a_count_of_two_types_or_another_type_is_not_valid(
    source: str, buyers: str
) -> None:
    ctx = _ctx(source.split()[0], "CUSTOMERS", source)
    digits = next(w for w in source.split() if w[0].isdigit()).rstrip("+")
    blanks = Blanks(customer_count=digits, buyers=buyers)
    assert customer_count_of(blanks, ctx) is None
    assert values_of(blanks, ctx)["customer_count"] == ""


@pytest.mark.parametrize(
    ("source", "count", "buyers"),
    [
        (
            "Kavach builds payroll software used by 3,000+ factories.",
            "3,000",
            "factories",
        ),
        ("Medline Beds serves 340 hospitals with ICU beds.", "340", "hospitals"),
        (
            "Vetan software is used by 1,800 garment factories.",
            "1,800",
            "garment factories",
        ),
        ("Vetan software is used by 1,800 garment factories.", "1,800", "factories"),
    ],
)
def test_a_count_of_exactly_the_buyers_type_is_valid(
    source: str, count: str, buyers: str
) -> None:
    ctx = _ctx(source.split()[0], "CUSTOMERS", source)
    assert customer_count_of(Blanks(customer_count=count, buyers=buyers), ctx)


def test_only_a_customers_line_with_a_count_of_one_type_goes_before_reach() -> None:
    assert has_customer_count("Kavach software is used by 3,000+ factories.")
    assert not has_customer_count(
        "Serving 2,500 electrical contractors and panel builders."
    )
    assert not has_customer_count("Sarthi runs a fleet of 220 trucks moving goods.")
    assert not has_customer_count(
        "Agarwal makes bolts for construction firms since 1996."
    )
    lead = _lead("rich-software")  # Kavach: "used by 3,000+ factories"
    assert lead.type == "CUSTOMERS" and "3,000+ factories" in lead.text
    assert _lead("rich-distribution").type == "REACH"  # "2,500 ... and panel builders"
    assert _lead("rich-services").type == "REACH"  # "220 trucks" counts no customers
    assert _lead("long-line-cap").type == "REACH"  # "600 builders and fabricators"


def test_kavach_gets_a_type_1_email_from_the_count_line() -> None:
    outcome, model = _run("rich-software")
    assert _prospect_of(model)["LEAD_FACT"]["text"].startswith(
        "Kavach builds payroll and attendance software used by 3,000+ factories"
    )
    assert outcome.tags["template_key"][0] == "1", outcome.tags
    assert outcome.tags["fact_type"] == "CUSTOMERS"
    assert "3,000+ factories" in outcome.body_html


def test_payroll_with_a_customer_count_gets_type_1_and_hr_heads() -> None:
    fact = (
        "Vetan builds payroll and attendance software used by 1,800 garment factories."
    )
    blanks = _blanks(
        fact=fact,
        buyers="garment factories",
        buyer="garment factory",
        role="HR heads",
        product="payroll software",
        customer_count="1,800",
        main_city="Surat",
        evidence_place="Surat",
    )
    outcome, model = _run("payroll-count", blanks)
    assert _prospect_of(model)["LEAD_FACT"]["type"] == "CUSTOMERS"
    assert outcome.tags["template_key"] == "1A", outcome.tags
    assert "garment factory number 1,801" in outcome.subject
    assert "HR heads at garment factories in Surat" in outcome.body_html


def test_150_plants_with_cement_plants_is_no_count_and_gets_reach() -> None:
    lead = _lead("cement-150-plants")
    assert lead.type == "REACH" and "150 plants" in lead.text
    blanks = _blanks(
        fact="Agnikul Refractories serves 150 plants from offices in Udaipur and "
        "Raipur.",
        buyers="cement plants",
        buyer="cement plant",
        role="plant heads",
        product="kiln linings",
        customer_count="150",
        evidence_place="Udaipur",
        main_city="Udaipur",
    )
    outcome, model = _run("cement-150-plants", blanks)
    assert model.count("first_email_blanks") == 1 and outcome.tags["rewrites"] == 0
    assert outcome.tags["template_key"][0] == "3", outcome.tags


def test_customers_without_a_valid_count_and_no_reach_fact_get_type_4() -> None:
    # The real Agarwal case got 3B; there is no REACH fact in its evidence.
    blanks = _blanks(
        fact="Agarwal Fasteners makes high-tensile bolts and nuts for construction "
        "firms.",
        buyers="construction firms",
        buyer="construction firm",
        role="purchase heads",
        product="high-tensile bolts",
        main_city="Jaipur",
    )
    outcome, _ = _run("owner-small-firm", blanks)
    assert outcome.tags["template_key"] in {"4A", "4B"}, outcome.tags


def test_3c_needs_the_place_in_the_fact_sentence_itself() -> None:
    # The real Lotus case: 3C with a fact that names no place.
    blanks = _blanks(
        fact="Lotus Polymers produces injection moulded parts for appliance makers.",
        buyers="appliance makers",
        buyer="appliance maker",
        role="purchase heads",
        product="moulded parts",
        evidence_place="Chennai",
        main_city="Chennai",
    )
    outcome, _ = _run("injection-page", blanks)
    assert outcome.tags["template_key"] in {"4A", "4B"}, outcome.tags
    kavach = _ctx(
        "Kavach Infosoft",
        "REACH",
        "Offices in Pune, Chennai and Ahmedabad support customers in 12 states.",
    )
    named = Blanks(
        fact="Kavach has offices in Pune, Chennai and Ahmedabad.", evidence_place="Pune"
    )
    unnamed = Blanks(
        fact="Kavach supports customers in 12 states.", evidence_place="Pune"
    )
    assert values_of(named, kavach)["covered_place"] == "Pune"
    assert values_of(unnamed, kavach)["covered_place"] == ""


# -- 4. the role decides on THIS product ----------------------------------------


def test_the_prompt_states_the_role_principle() -> None:
    text = " ".join(FILL_SYSTEM_PROMPT.split())
    assert "decides on buying THIS company's product" in text
    assert "payroll, attendance or staff -> the HR role" in text
    assert "spares or materials for a plant -> the plant or purchase role" in text
    assert "IT products -> the IT role" in text
    assert "exactly one of buyer_roles" in text


def test_a_company_selling_to_it_teams_reaches_it_heads() -> None:
    fact = (
        "CloudNest provides managed backup and endpoint security for IT teams at "
        "private hospitals."
    )
    blanks = _blanks(
        fact=fact,
        buyers="private hospitals",
        buyer="private hospital",
        role="IT heads",
        product="managed backup",
        main_city="Hyderabad",
    )
    outcome, _ = _run("it-teams", blanks)
    assert outcome.tags["template_key"] in {"4A", "4B"}, outcome.tags
    assert "IT heads at private hospitals in Hyderabad" in outcome.body_html


# -- 5. not_business_buyers by the whole phrase or its last word ----------------


def test_farm_dealers_pass_and_farms_and_small_farmers_do_not() -> None:
    ctx = _ctx(
        "Krishi Kendra Agro",
        "REACH",
        "Krishi Kendra Agro distributes seeds and crop nutrition products to farm "
        "dealers.",
    )
    fact = (
        "Krishi Kendra Agro distributes seeds and crop nutrition products to farm "
        "dealers."
    )
    ok = Blanks(fact=fact, buyers="farm dealers", buyer="farm dealer", role="owners")
    assert "buyers_not_business" not in _codes(ok, ctx)
    for buyers, buyer in (("farms", "farm"), ("small farmers", "small farmer")):
        bad = Blanks(fact=fact, buyers=buyers, buyer=buyer, role="owners")
        assert "buyers_not_business" in _codes(bad, ctx), buyers
