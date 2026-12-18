"""E2-8: fixes from REAL leads (the "live-" fixtures: real website lines). The
evidence step keeps their product lines; an empty buyer is inferred from the
product (one retry, none for consumers) and never written as a customer; a
type-4 fact names the product; "Every PressureJet" is no other firm; optional
blanks never reject; a vague inferred buyer is retried; a state is no city.
Offline: a scripted fake model."""

from __future__ import annotations

import pytest

from app.modules.personalization import dry_run
from app.modules.personalization.evidence import pack_from_research
from app.modules.personalization.first_email import (
    FILL_SYSTEM_PROMPT,
    Blanks,
    build,
    has_customer_count,
    name_conflict,
    parse_blanks,
)
from tests.test_engine_v2_e2_7 import (
    TEMPLATES,
    _blanks,
    _codes,
    _ctx,
    _fixture,
    _lead,
    _run,
)

LIVE = [p for p in dry_run.load(dry_run.FIXTURES)[1] if p["id"].startswith("live-")]


def _pack(fid: str):
    p = _fixture(fid)
    research = dry_run._research_of(p["pages"])
    return pack_from_research(p["person"]["company"], research, "x")


# -- the evidence step keeps the real lines --------------------------------------


@pytest.mark.parametrize(
    ("fid", "kind", "starts"),
    [
        # "dedicated" took its score to 0; "200 specialists" names no product.
        ("live-cranedge", "OFFERING", "Cranedge is a professional EOT crane"),
        # "IDSPL" are the initials of Ideas Design Solutions (was MISMATCH).
        ("live-ideas-design", "SIZE", "IDSPL is an authorized SOLIDWORKS"),
        # "available" had no type.
        ("live-pressurejet", "OFFERING", "Our Plunger Pumps are available"),
        ("live-aesseal", "OFFERING", "A specialist in the design"),
        ("live-elanpro", "REACH", "Elanpro builds energy-efficient"),
        ("live-harikrushna", "CUSTOMERS", "Complete Liquid Processing"),
        ("live-proarc", "CUSTOMERS", "Established in 1991, ProArc"),
        ("live-siddheshwar", "OFFERING", "Hitech Gear Manufacturing"),
        # Title Case product lists: "... Machine Manufacturer", "manufacturer of".
        ("live-twin-engineers", "OFFERING", "PU, Epoxy Resin Mixing Machine"),
        ("live-uttam-tools", "REACH", "We are the noted manufacturer"),
    ],
)
def test_the_real_lines_reach_the_lead_fact(fid: str, kind: str, starts: str) -> None:
    pack = _pack(fid)
    assert pack.site_match == "MATCH"
    fact = _lead(fid)
    assert fact is not None and fact.type == kind and fact.text.startswith(starts)


@pytest.mark.parametrize("fid", ["live-anemo-prime", "live-silasers"])
def test_no_website_text_is_thin(fid: str) -> None:
    assert _pack(fid).level == "THIN" and _lead(fid) is None


def test_every_live_lead_gets_an_email_offline() -> None:
    from tests.test_engine_v2 import ScriptedModel, _engine

    rows = dry_run.run_v2(
        LIVE,
        dry_run.load(dry_run.FIXTURES)[0],
        model=ScriptedModel(),
        engine=_engine(),
        max_rs=10,
    )
    assert len(rows) == 12 and all(r["kind"] == "GENERATED" for r in rows), rows
    by_id = {r["id"]: r for r in rows}
    assert by_id["live-anemo-prime"]["path"] == "approved thin email"
    assert by_id["live-silasers"]["path"] == "approved thin email"


def test_only_selects_by_id_prefix() -> None:
    prospects = dry_run.load(dry_run.FIXTURES)[1]
    assert [p["id"] for p in dry_run.select(prospects, "live-", None)] == [
        p["id"] for p in LIVE
    ]
    assert len(dry_run.select(prospects, "live-", 3)) == 3
    assert len(dry_run.select(prospects, None, None)) == len(prospects)


# -- 1. infer the buyer from the product ----------------------------------------

AESSEAL_FACT = (
    "AESSEAL India designs and manufactures mechanical seals and support systems."
)
GOOD_AESSEAL = _blanks(
    fact=AESSEAL_FACT,
    buyers="chemical plants",
    buyer="chemical plant",
    role="plant heads",
    product="mechanical seals",
    main_city="Pune",
)


def test_the_prompt_infers_the_user_of_the_product() -> None:
    assert "most commonly USES the product" in FILL_SYSTEM_PROMPT
    assert "who uses it, not who resells it" in FILL_SYSTEM_PROMPT
    assert "for_consumers" in FILL_SYSTEM_PROMPT
    # An older output without for_consumers still parses.
    assert parse_blanks(_blanks(fact="x.")(None)).for_consumers == ""


def test_an_empty_buyer_gets_one_retry_then_a_template() -> None:
    empty = _blanks(fact=AESSEAL_FACT, product="mechanical seals")
    outcome, model = _run("live-aesseal", empty, GOOD_AESSEAL)
    assert model.count("first_email_blanks") == 2 and outcome.tags["rewrites"] == 1
    assert outcome.tags["template_key"] in {"4A", "4B"}


def test_a_consumer_product_gets_no_retry() -> None:
    empty = _blanks(fact=AESSEAL_FACT, for_consumers="yes")
    outcome, model = _run("live-aesseal", empty)
    assert model.count("first_email_blanks") == 1 and outcome.tags["rewrites"] == 0
    assert outcome.tags["rejected_codes"] == ["no_buyer"]


def _growth_ctx():
    return _ctx(
        "Arka Pumps",
        "GROWTH",
        "Arka Pumps opened a new Rajkot plant for borewell pumps in Gujarat.",
        city="Rajkot",
        state="Gujarat",
    )


def test_an_inferred_buyer_is_never_an_existing_customer() -> None:
    blanks = Blanks(
        fact="Arka Pumps opened a new Rajkot plant for borewell pumps in Gujarat.",
        buyers="irrigation contractors",
        buyer="irrigation contractor",
        role="purchase heads",
        new_site="new Rajkot plant",
        product="borewell pumps",
        evidence_place="Gujarat",
    )
    built = build(blanks, _growth_ctx(), TEMPLATES, ())
    # Not 2A (new_site), 1x (a count) or 3C (covered place): 2B.
    assert built.problems == () and built.template_key == "2B"


# -- 2. a type-4 fact names the product ------------------------------------------

CRANEDGE_SIZE = _ctx(
    "Cranedge",
    "SIZE",
    "Cranedge is a team of over 200 specialists.",
    "Cranedge is a professional EOT crane maintenance service provider company.",
    city="Bengaluru",
    state="Karnataka",
)


def test_a_size_fact_without_the_product_gets_no_type_4() -> None:
    blanks = Blanks(
        fact="Cranedge is a team of over 200 specialists.",
        buyers="steel plants",
        buyer="steel plant",
        role="plant heads",
        product="crane maintenance",
        main_city="Bengaluru",
    )
    assert _codes(blanks, CRANEDGE_SIZE) == {"no_template"}
    product_line = _ctx(
        "Cranedge",
        "OFFERING",
        "Cranedge is a professional EOT crane maintenance service provider company.",
        city="Bengaluru",
        state="Karnataka",
    )
    fact = "Cranedge is a professional EOT crane maintenance service provider company."
    built = build(
        Blanks(**{**blanks.as_tags(), "fact": fact}), product_line, TEMPLATES, ()
    )
    assert built.problems == () and built.template_key in {"4A", "4B"}


# -- 3. no false company-name conflict --------------------------------------------


def test_ordinary_first_words_are_no_other_firm() -> None:
    lines = [
        "PressureJet Systems",
        "Our Plunger Pumps are available up to 1,400 Bar.",
        "Every PressureJet pump system is engineered for uncompromising reliability.",
        "With PressureJet pumps you clean faster.",
    ]
    assert name_conflict("PressureJet Systems", lines) is None
    kubota = ["Kubota Agricultural Machinery India", "Kubota makes tractors."]
    assert name_conflict("Escorts Kubota Limited", kubota)


# -- 4. optional blanks never reject; a singular role ------------------------------

KAVACH = _ctx(
    "Kavach Infosoft",
    "OFFERING",
    "Kavach Infosoft makes payroll and attendance software for factories.",
    city="Pune",
    state="Maharashtra",
)
KAVACH_BLANKS = Blanks(
    fact="Kavach Infosoft makes payroll and attendance software for factories.",
    buyers="factories",
    buyer="factory",
    role="HR heads",
    product="payroll and attendance software",
    main_city="Pune",
)


def test_a_four_word_product_is_emptied_not_rejected() -> None:
    built = build(KAVACH_BLANKS, KAVACH, TEMPLATES, ())
    assert built.problems == () and built.template_key == "4B"
    assert built.dropped == ("product_not_in_evidence",) and built.blanks.product == ""


def test_a_failed_optional_blank_is_in_the_tags() -> None:
    bad_count = _blanks(
        fact=AESSEAL_FACT,
        buyers="chemical plants",
        buyer="chemical plant",
        role="plant heads",
        customer_count="900",
        main_city="Pune",
    )
    outcome, model = _run("live-aesseal", bad_count)
    assert model.count("first_email_blanks") == 1 and outcome.tags["template_key"]
    assert outcome.tags["dropped_blanks"] == ["count_not_customers"]


@pytest.mark.parametrize("role", ["HR head", "hr heads", "HR Head"])
def test_a_singular_role_takes_the_buyer_roles_form(role: str) -> None:
    blanks = Blanks(**{**KAVACH_BLANKS.as_tags(), "role": role})
    built = build(blanks, KAVACH, TEMPLATES, ())
    assert built.problems == () and built.blanks.role == "HR heads"


# -- 5. vague buyers -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("buyers", "buyer"),
    [
        ("plants", "plant"),
        ("dealers", "dealer"),
        ("factories", "factory"),
        ("retailers", "retailer"),
        ("shops", "shop"),
    ],
)
def test_a_vague_inferred_buyer_is_retried(buyers: str, buyer: str) -> None:
    blanks = Blanks(fact=AESSEAL_FACT, buyers=buyers, buyer=buyer, role="plant heads")
    ctx = _ctx("AESSEAL India", "OFFERING", AESSEAL_FACT)
    assert "buyers_vague" in _codes(blanks, ctx)


def test_a_specific_or_stated_buyer_is_not_vague() -> None:
    ctx = _ctx("AESSEAL India", "OFFERING", AESSEAL_FACT)
    for buyers, buyer in (
        ("job shops", "job shop"),
        ("chemical plants", "chemical plant"),
    ):
        blanks = Blanks(
            fact=AESSEAL_FACT, buyers=buyers, buyer=buyer, role="plant heads"
        )
        assert "buyers_vague" not in _codes(blanks, ctx), buyers
    # "factories" said by the evidence itself is fine.
    assert "buyers_vague" not in _codes(KAVACH_BLANKS, KAVACH)


def test_customers_are_no_count_of_one_buyer_type() -> None:
    assert not has_customer_count(
        "ProArc is a manufacturer of CNC Plasma Cutting Machines serving 2000+ "
        "customers globally."
    )
    assert has_customer_count("Kavach software is used by 3,000+ factories.")


# -- 6. a state is not a city ------------------------------------------------------


def _offering(city: str, state: str):
    return _ctx(
        "Elanpro",
        "OFFERING",
        "Elanpro builds energy-efficient commercial refrigeration for hotels.",
        city=city,
        state=state,
    )


ELANPRO = Blanks(
    fact="Elanpro builds energy-efficient commercial refrigeration for hotels.",
    buyers="hotels",
    buyer="hotel",
    role="purchase heads",
    product="commercial refrigeration",
)


def test_a_state_place_gets_no_4a() -> None:
    built = build(ELANPRO, _offering("Gurugram", "Haryana"), TEMPLATES, ())
    assert built.problems == () and built.template_key == "4B"
    assert "Haryana" in "\n".join(built.paragraphs)
    city = Blanks(**{**ELANPRO.as_tags(), "main_city": "Gurugram"})
    assert (
        build(city, _offering("Gurugram", "Haryana"), TEMPLATES, ()).template_key
        == "4A"
    )


@pytest.mark.parametrize(
    ("city", "state"), [("Chandigarh", "Chandigarh"), ("New Delhi", "Delhi")]
)
def test_a_city_that_is_also_a_state_is_a_city(city: str, state: str) -> None:
    built = build(ELANPRO, _offering(city, state), TEMPLATES, ())
    assert built.problems == () and built.template_key == "4A"
