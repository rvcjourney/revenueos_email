"""E2-6: email 1 of engine v2 is an approved template from product data; one AI
call returns only its blanks, code checks every blank (hard), picks and fills
the template, and falls back to an approved email. Offline: a scripted fake
model, no network, no database (the sample = real sending check on a real
Postgres is in test_preview_rows_real_db.py)."""

from __future__ import annotations

import json
import uuid

import pytest

from app.modules.personalization import dry_run
from app.modules.personalization.config_schema import (
    MAX_CONFIG_BYTES,
    PersonalizationConfig,
    ProductData,
    config_size_bytes,
)
from app.modules.personalization.engine_v2 import (
    NoFirstEmail,
    _paragraphs,
    recent_from,
)
from app.modules.personalization.first_email import (
    Blanks,
    FillContext,
    build,
    company_key,
    evidence_place_ok,
    fill,
    final_problems,
    name_conflict,
    parse_blanks,
    pick_template,
    values_of,
)
from app.modules.personalization.ports import MalformedOutput, RecentEmail
from tests.test_engine_v2 import (
    OBJECTIVE,
    PERSON,
    PROSPECTS,
    ScriptedModel,
    SiteResearch,
    _config,
    _inputs,
    _prospect_of,
    _service,
    good_blanks,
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


# One scenario per fact type: (context, good blanks).
MEDLINE = _ctx(
    "Medline Beds Pvt Ltd",
    "CUSTOMERS",
    "Medline Beds serves 340 hospitals with ICU beds and patient trolleys.",
    own_industry="Medical Devices",
    city="Kurla",
    state="Maharashtra",
)
MEDLINE_BLANKS = Blanks(
    fact="Medline Beds serves 340 hospitals with ICU beds and patient trolleys.",
    buyer="hospital",
    buyers="hospitals",
    role="purchase heads",
    product="ICU beds",
    customer_count="340",
    main_city="Mumbai",
)
SHAKTI = _ctx(
    "Shakti Forgings Pvt Ltd",
    "GROWTH",
    "Shakti Forgings is hiring 6 sales engineers for its new Pune plant opening "
    "in 2027.",
    "Shakti Forgings makes closed-die forged crankshafts for tractor makers.",
    own_industry="Automotive",
    city="Pune",
)
SHAKTI_BLANKS = Blanks(
    fact="Shakti Forgings is hiring 6 sales engineers for its new Pune plant "
    "opening in 2027.",
    buyer="tractor maker",
    buyers="tractor makers",
    role="purchase heads",
    product="crankshafts",
    new_site="new Pune plant",
    evidence_place="Pune",
    main_city="Pune",
)
KAVACH = _ctx(
    "Kavach Infosoft",
    "REACH",
    "Offices in Pune, Chennai and Ahmedabad support customers in 12 states.",
    "Kavach builds payroll and attendance software used by 3,000+ factories.",
    own_industry="Software",
    city="Ahmedabad",
)
KAVACH_BLANKS = Blanks(
    fact="Kavach has offices in Pune, Chennai and Ahmedabad supporting customers "
    "in 12 states.",
    buyer="factory",
    buyers="factories",
    role="HR heads",
    product="payroll software",
    evidence_place="Pune",
    main_city="Ahmedabad",
)
NIRMAL = _ctx(
    "Nirmal Pumps",
    "OFFERING",
    "Nirmal Pumps manufactures submersible pumps for farm and borewell use.",
    own_industry="Pumps",
    city="Coimbatore",
    state="Tamil Nadu",
)
NIRMAL_BLANKS = Blanks(
    fact="Nirmal Pumps manufactures submersible pumps for farm and borewell use.",
    buyer="borewell contractor",
    buyers="borewell contractors",
    role="owners",
    product="submersible pumps",
    main_city="Coimbatore",
)
SCENARIOS = {
    "CUSTOMERS": (MEDLINE, MEDLINE_BLANKS),
    "GROWTH": (SHAKTI, SHAKTI_BLANKS),
    "REACH": (KAVACH, KAVACH_BLANKS),
    "OFFERING": (NIRMAL, NIRMAL_BLANKS),
}
EXPECTED = {
    "1A": ("CUSTOMERS", "Who could be hospital number 341 for Medline Beds?"),
    "1B": ("CUSTOMERS", "340 hospitals said yes. Who is next?"),
    "1C": ("CUSTOMERS", "The hospitals next door to your customers"),
    "2A": ("GROWTH", "Who will fill the new Pune plant's order book?"),
    "2B": ("GROWTH", "Your next step is ready. Are the buyers?"),
    "3A": ("REACH", "The factories that haven't heard of you yet"),
    "3B": ("REACH", "Which city should your team open next?"),
    "3C": ("REACH", "Who else buys payroll software in Pune?"),
    "4A": ("OFFERING", "Who bought submersible pumps this month, but not from you?"),
    "4B": ("OFFERING", "Ten borewell contractors you should be talking to"),
}


def _template(key: str):
    return next(t for t in TEMPLATES if t.key == key)


# -- config --------------------------------------------------------------------


def test_the_fixture_config_has_the_ten_templates_and_fits_the_size_limits() -> None:
    assert [t.key for t in TEMPLATES] == list(EXPECTED)
    assert ROLES[0] == "purchase heads" and "farmers" in NOT_BUSINESS
    product_bytes = config_size_bytes(OBJECTIVE["product"])
    config_bytes = config_size_bytes(_config().canonical())
    # platform 0027: email_product <= 24000; email 0053: config <= 32768.
    assert 14_000 < product_bytes < 24_000
    assert 15_000 < config_bytes <= MAX_CONFIG_BYTES == 30_000 < 32_768


def test_first_email_fields_are_validated() -> None:
    product = OBJECTIVE["product"]
    one = product["first_emails"][0]
    for bad in (
        {**product, "first_emails": [one, one]},  # duplicate key
        {**product, "first_emails": [{**one, "needs": ["weather"]}]},
        {**product, "first_emails": [{**one, "types": ["HOBBY"]}]},
        {**product, "first_emails": [{**one, "extra": 1}]},
        {**product, "first_emails": [{**one, "key": f"k{i}"} for i in range(17)]},
        {**product, "buyer_roles": ["x" * 61]},
    ):
        with pytest.raises(ValueError):
            ProductData.model_validate(bad)
    huge = {**OBJECTIVE, "product": {**product, "offer": "x" * 500}}
    huge["product"]["style_examples"] = ["y" * 1500] * 5
    huge["product"]["thin_emails"] = [
        {**product["thin_emails"][0], "body": "z" * 1500}
    ] * 12
    with pytest.raises(ValueError, match="too large"):
        PersonalizationConfig.model_validate(huge)


def test_a_v1_objective_never_gets_the_new_keys() -> None:
    v1 = {k: v for k, v in OBJECTIVE.items() if k != "product"}
    assert PersonalizationConfig.model_validate(v1).canonical() == v1


# -- every template ------------------------------------------------------------


@pytest.mark.parametrize("key", list(EXPECTED))
def test_each_template_is_filled_completely(key: str) -> None:
    kind, subject = EXPECTED[key]
    ctx, blanks = SCENARIOS[kind]
    built = build(blanks, ctx, [_template(key)], ())
    assert built.problems == () and built.template_key == key, built.problems
    assert built.subject == subject and len(built.subject) <= 70
    assert len(built.paragraphs) == 4 and built.paragraphs[0].startswith(blanks.fact)
    assert all("{" not in p and "  " not in p for p in built.paragraphs)
    assert final_problems(built.subject, built.paragraphs) == []


def test_the_filled_search_and_counts() -> None:
    values = values_of(MEDLINE_BLANKS, MEDLINE)
    assert values["next_count"] == "341" and values["count"] == "340"
    assert values["company"] == "Medline Beds" and values["a_buyer"] == "a hospital"
    _, body = fill(_template("1A"), values)
    # Kurla: the lead's own city is a suburb; main_city names the known city.
    assert (
        'you type "purchase heads at hospitals in Mumbai with 200+ employees"'
        in body[2]
    )
    oem = values_of(Blanks(buyer="OEM"), MEDLINE)
    assert oem["a_buyer"] == "an OEM"


def test_an_exact_count_gets_plus_one_and_a_plus_count_does_not() -> None:
    ctx = _ctx(
        "Kavach Infosoft",
        "CUSTOMERS",
        "Kavach builds payroll software used by 3,000 factories.",
    )
    blanks = Blanks(
        fact="Kavach builds payroll software used by 3,000 factories.",
        buyers="factories",
        buyer="factory",
        role="HR heads",
        customer_count="3,000",
    )
    assert values_of(blanks, ctx)["next_count"] == "3,001"
    plus = _ctx("Kavach Infosoft", "CUSTOMERS", KAVACH.evidence.split("\n")[1])
    values = values_of(blanks, plus)
    assert values["count"] == "3,000+" and values["next_count"] == ""
    ranked = [
        t.key
        for t in TEMPLATES
        if "CUSTOMERS" in t.types and dry_run.fillable(t, {**values, "place": "Pune"})
    ]
    assert ranked == ["1B", "1C"]  # "number 3,001" only after an exact count


# -- every check on the blanks ---------------------------------------------------


def _codes(blanks: Blanks, ctx: FillContext) -> set[str]:
    return {code for code, _ in build(blanks, ctx, TEMPLATES, ()).problems}


def _medline(**changes) -> Blanks:
    return Blanks(**{**MEDLINE_BLANKS.as_tags(), **changes})


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (
            {"fact": "Medline Beds serves 340 hospitals " + "and more " * 9 + "."},
            "fact_shape",
        ),
        ({"fact": "Medline Beds serves 340 hospitals with ICU beds"}, "fact_shape"),
        ({"fact": "Medline Beds serves 340 hospitals. It has ICU beds."}, "fact_shape"),
        ({"fact": "The firm serves 340 hospitals with ICU beds."}, "fact_no_company"),
        ({"fact": "We serve 340 hospitals with Medline Beds trolleys."}, "fact_we"),
        (
            {"fact": "Medline Beds, a leading firm, serves 340 hospitals."},
            "fact_praise",
        ),
        ({"fact": "Medline Beds serves 400 hospitals with ICU beds."}, "fact_number"),
        ({"fact": "Medline Beds serves 340 hospitals in Mumbai."}, "fact_name"),
        ({"fact": "Medline Beds serves 340 hospitals and clinics."}, "fact_meaning"),
        ({"fact": "Medline Beds serves more than 340 hospitals."}, "fact_qualifier"),
        ({"buyers": "large private multi specialty hospitals"}, "buyers_shape"),
        ({"buyers": "households", "buyer": "household"}, "buyers_not_business"),
        ({"buyers": "companies", "buyer": "company"}, "buyers_generic"),
        ({"buyers": "manufacturers", "buyer": "manufacturer"}, "buyers_generic"),
        ({"buyers": "medical device makers"}, "buyers_own_industry"),
        ({"role": "CEOs"}, "role_not_allowed"),
    ],
)
def test_each_check_on_the_blanks(changes: dict, code: str) -> None:
    assert MEDLINE_BLANKS.as_tags() and _codes(_medline(), MEDLINE) == set()
    codes = _codes(_medline(**changes), MEDLINE)
    assert code in codes, codes


def test_a_number_keeps_its_noun() -> None:
    ctx = _ctx(
        "Hofmann Drives India",
        "REACH",
        "Hofmann Drives India's team serves 150 plants from offices in Chennai "
        "and Nagpur.",
        "Hofmann Drives India supplies industrial gearboxes for cement and steel "
        "plants.",
    )
    blanks = Blanks(
        fact="Hofmann Drives India serves 150 customers from offices in Chennai.",
        buyers="cement plants",
        buyer="cement plant",
        role="plant heads",
    )
    assert "fact_number_noun" in _codes(blanks, ctx)
    ok = Blanks(
        **{
            **blanks.as_tags(),
            "fact": "Hofmann Drives India serves 150 plants from offices in Chennai.",
        }
    )
    assert _codes(ok, ctx) == set()


def test_more_than_and_plus_are_kept_never_dropped_or_added() -> None:
    plus = _ctx("Kavach Infosoft", "CUSTOMERS", KAVACH.evidence.split("\n")[1])
    base = {"buyers": "factories", "buyer": "factory", "role": "HR heads"}
    dropped = Blanks(
        fact="Kavach builds payroll software used by 3,000 factories.", **base
    )
    assert "fact_qualifier" in _codes(dropped, plus)
    kept = Blanks(
        fact="Kavach builds payroll software used by more than 3,000 factories.", **base
    )
    assert "fact_qualifier" not in _codes(kept, plus)


def test_the_future_stays_future() -> None:
    past = Blanks(
        **{
            **SHAKTI_BLANKS.as_tags(),
            "fact": "Shakti Forgings opened its new Pune plant in 2027.",
        }
    )
    assert "fact_tense" in _codes(past, SHAKTI)
    assert _codes(SHAKTI_BLANKS, SHAKTI) == set()


@pytest.mark.parametrize(
    ("source", "count"),
    [
        (
            "Vardhan Machine Tools has more than 1,200 machines installed in 11 "
            "states.",
            "1,200",
        ),
        (
            "Vardhan Machine Tools has more than 1,200 machines installed in 11 "
            "states.",
            "11",
        ),
        ("Lotus Polymers supplies 14 appliance brands from 2 plants.", "14"),
    ],
)
def test_counts_of_machines_brands_or_states_are_no_customers(
    source: str, count: str
) -> None:
    # E2-7: a number the evidence says that is no count of the buyers type is
    # dropped (no type-1 email), never a retry.
    ctx = _ctx(source.split(" has ")[0].split(" supplies ")[0], "CUSTOMERS", source)
    blanks = Blanks(customer_count=count, buyers="job shops", buyer="job shop")
    assert "count_not_customers" not in _codes(blanks, ctx)
    assert values_of(blanks, ctx)["customer_count"] == ""


def test_1200_machines_installed_never_gets_a_customers_template() -> None:
    source = (
        "Vardhan Machine Tools has more than 1,200 machines installed in 11 states."
    )
    ctx = _ctx(
        "Vardhan Machine Tools",
        "CUSTOMERS",
        source,
        "Vardhan Machine Tools designs CNC turning lathes for job shops.",
        state="Gujarat",
    )
    blanks = Blanks(
        fact=source,
        buyers="job shops",
        buyer="job shop",
        role="owners",
        main_city="Rajkot",
    )
    built = build(blanks, ctx, TEMPLATES, ())
    assert built.problems == () and not built.template_key.startswith("1")
    model = ScriptedModel(
        first_email_blanks=[
            lambda p: json.dumps({**good_blanks(p), "customer_count": "1,200"})
        ]
        * 2
    )
    machinery = next(p for p in PROSPECTS if p["id"] == "rich-machinery")
    research = SiteResearch()
    research.outcome = dry_run._research_of(machinery["pages"])
    outcome = _service(model, research=research).attempt(
        _inputs(frozen_variables=machinery["person"])
    )
    assert outcome.tags["template_key"][0] == "3"  # its REACH fact; no retry
    assert outcome.tags["rewrites"] == 0 and "rejected_codes" not in outcome.tags


def test_optional_blanks_that_fail_are_emptied_never_rejected() -> None:
    # e2-8: product, new_site and customer_count are emptied and noted.
    for changes, code, blank in (
        ({"customer_count": "1,200"}, "count_not_customers", "customer_count"),
        ({"product": "ventilators"}, "product_not_in_evidence", "product"),
        (
            {"product": "ICU beds and patient trolleys"},
            "product_not_in_evidence",
            "product",
        ),
        ({"new_site": "new Nagpur plant"}, "new_site_not_in_evidence", "new_site"),
        ({"new_site": "hospital beds"}, "new_site_not_new", "new_site"),
    ):
        built = build(_medline(**changes), MEDLINE, TEMPLATES, ())
        assert code not in built.codes and set(built.codes) <= {"no_template"}
        assert code in built.dropped and getattr(built.blanks, blank) == "", changes


def test_buyers_may_be_inferred_for_any_fact_type() -> None:
    inferred = Blanks(
        **{**NIRMAL_BLANKS.as_tags(), "buyers": "dairy plants", "buyer": "dairy plant"}
    )
    assert _codes(inferred, NIRMAL) == set()
    reach = FillContext(**{**NIRMAL.__dict__, "fact_type": "REACH"})
    assert _codes(inferred, reach) == set()


def test_farmers_are_no_business_buyers_and_get_an_approved_email() -> None:
    # E2-7: the whole phrase or its last word ("farm operators" now passes).
    for buyers, buyer in (("farmers", "farmer"), ("farms", "farm")):
        blanks = Blanks(**{**NIRMAL_BLANKS.as_tags(), "buyers": buyers, "buyer": buyer})
        assert "buyers_not_business" in _codes(blanks, NIRMAL), buyers
    farm = next(p for p in PROSPECTS if p["id"] == "agri-farmers")
    research = SiteResearch()
    research.outcome = dry_run._research_of(farm["pages"])
    model = ScriptedModel(
        first_email_blanks=[
            lambda p: json.dumps(
                {**good_blanks(p), "buyers": "farmers", "buyer": "farmer"}
            )
        ]
        * 2
    )
    outcome = _service(model, research=research).attempt(
        _inputs(frozen_variables=farm["person"])
    )
    assert (
        outcome.kind == "GENERATED"
        and outcome.tags["approved_why"] == "blanks_rejected"
    )
    assert "buyers_not_business" in outcome.tags["rejected_codes"]
    assert "farmer" not in outcome.body_html.lower()


def test_final_checks() -> None:
    assert {c for c, _ in final_problems("Hi {buyer}", ("a",))} == {"final_unfilled"}
    assert {c for c, _ in final_problems("Hi", ("a  b",))} == {"final_double_space"}
    assert {c for c, _ in final_problems("Hi", ("a\nb",))} == {"final_line_break"}
    assert {c for c, _ in final_problems("x" * 71, ("a",))} == {"subject_too_long"}


def test_a_too_long_subject_moves_to_the_next_template() -> None:
    long_name = _ctx(
        "Shree Venkateshwara Precision Medical Components",
        "CUSTOMERS",
        "Shree Venkateshwara Precision Medical Components serves 340 hospitals.",
    )
    blanks = Blanks(
        fact="Shree Venkateshwara Precision Medical Components serves 340 hospitals.",
        buyer="hospital",
        buyers="hospitals",
        role="purchase heads",
        customer_count="340",
        main_city="Mumbai",
    )
    built = build(blanks, long_name, TEMPLATES, ())
    assert built.problems == () and built.template_key == "1B"  # 1A's subject: 87 chars


def test_blanks_are_one_line_and_parsed_strictly() -> None:
    blanks = parse_blanks(json.dumps({**MEDLINE_BLANKS.as_tags(), "fact": "A\n  b."}))
    assert blanks.fact == "A b."
    with pytest.raises(MalformedOutput):
        parse_blanks(json.dumps({"fact": "x"}))


# -- places --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "evidence"),
    [
        ("CNC turning", "Bharat makes lathes for job shops in CNC turning."),
        ("CNC", "Bharat makes lathes for job shops in CNC turning."),
        ("Europe", "Bharat exports lathes across Europe."),
        ("western India", "Sarthi covers road freight across western India."),
        ("Western India", "Sarthi covers road freight across Western India."),
        ("India", "Sarthi serves 18 cities in India."),
        ("Nagpur", "Sarthi serves 18 cities in Gujarat."),  # not in the evidence
        ("Sarthi", "Sarthi serves 18 cities in Gujarat."),  # the company
    ],
)
def test_never_a_place(place: str, evidence: str) -> None:
    assert not evidence_place_ok(place, evidence, "Sarthi Freight Movers")


def test_a_valid_evidence_place_then_main_city_then_state() -> None:
    assert evidence_place_ok("Pune", KAVACH.evidence, "Kavach Infosoft")
    assert evidence_place_ok("Tamil Nadu", "Sales offices across Tamil Nadu.", "X")
    assert values_of(KAVACH_BLANKS, KAVACH)["place"] == "Pune"
    bad = Blanks(**{**MEDLINE_BLANKS.as_tags(), "evidence_place": "western India"})
    assert values_of(bad, MEDLINE)["place"] == "Mumbai"  # main_city
    no_city = Blanks(**{**MEDLINE_BLANKS.as_tags(), "main_city": ""})
    assert values_of(no_city, MEDLINE)["place"] == "Maharashtra"  # the state


def test_without_any_place_only_3b_or_an_approved_email() -> None:
    ctx = FillContext(**{**KAVACH.__dict__, "state": ""})
    blanks = Blanks(
        **{**KAVACH_BLANKS.as_tags(), "evidence_place": "", "main_city": ""}
    )
    assert build(blanks, ctx, TEMPLATES, ()).template_key == "3B"
    no_3b = [t for t in TEMPLATES if t.key != "3B"]
    assert build(blanks, ctx, no_3b, ()).codes == ["no_template"]
    # A CUSTOMERS fact without a place: every 1x and 4x search needs one; 3B
    # only when the evidence has a REACH fact (E2-7).
    medline = FillContext(**{**MEDLINE.__dict__, "state": ""})
    none = Blanks(**{**MEDLINE_BLANKS.as_tags(), "main_city": ""})
    assert build(none, medline, TEMPLATES, ()).codes == ["no_template"]
    reach = FillContext(**{**medline.__dict__, "reach_fact": True})
    assert build(none, reach, TEMPLATES, ()).template_key == "3B"


def test_covered_place_is_never_the_new_site_of_a_growth_fact() -> None:
    assert values_of(SHAKTI_BLANKS, SHAKTI)["covered_place"] == ""
    assert values_of(KAVACH_BLANKS, KAVACH)["covered_place"] == "Pune"


# -- template choice: types, rotation, colleagues --------------------------------


def test_type_fallback_customers_then_reach_then_offering() -> None:
    values = values_of(MEDLINE_BLANKS, MEDLINE)
    no_growth = [t for t in TEMPLATES if "GROWTH" not in t.types]
    assert pick_template(no_growth, "GROWTH", values, (), "X").key == "1A"
    no_count = {**values, "customer_count": "", "count": "", "next_count": ""}
    assert pick_template(no_growth, "GROWTH", no_count, (), "X", True).key == "3A"
    # No REACH fact in the evidence: never a type-3 email (E2-7).
    assert pick_template(no_growth, "GROWTH", no_count, (), "X").key == "4A"
    only_offering = [t for t in TEMPLATES if "OFFERING" in t.types]
    assert pick_template(only_offering, "GROWTH", no_count, (), "X").key == "4A"


def _used(key: str, company: str = "Other Co") -> RecentEmail:
    return RecentEmail("s", "o", "b", key, company_key(company))


def test_least_recently_used_template_first() -> None:
    values = values_of(KAVACH_BLANKS, KAVACH)
    assert pick_template(TEMPLATES, "REACH", values, (), "Kavach").key == "3A"
    recent = (_used("3A"), _used("3C"))  # 3B never used
    assert pick_template(TEMPLATES, "REACH", values, recent, "Kavach").key == "3B"
    recent = (_used("3B"), _used("3A"), _used("3C"))  # 3C used longest ago
    assert pick_template(TEMPLATES, "REACH", values, recent, "Kavach").key == "3C"


def test_a_colleague_at_the_same_company_gets_another_template() -> None:
    values = values_of(KAVACH_BLANKS, KAVACH)
    # 3B and 3C were used recently elsewhere, 3A long ago by a colleague.
    recent = (_used("3B"), _used("3C"), _used("3A", "Kavach Infosoft Pvt Ltd"))
    assert (
        pick_template(TEMPLATES, "REACH", values, recent, "Kavach Infosoft").key == "3C"
    )
    # Only one fits: the colleague's template is still better than none.
    only = [_template("3A")]
    assert pick_template(only, "REACH", values, recent, "Kavach Infosoft").key == "3A"
    assert company_key("Kavach Infosoft Pvt Ltd") == company_key("Kavach Infosoft")


def test_a_batch_rotates_templates_and_tags_say_which() -> None:
    service = _service(ScriptedModel())
    recent: list[RecentEmail] = []
    keys = []
    for _ in range(3):
        out = service.attempt(_inputs(recent=tuple(recent)))
        keys.append(out.tags["template_key"])
        recent.insert(
            0, recent_from(out.subject, dry_run.html_to_text(out.body_html), out.tags)
        )
    assert keys == ["3A", "3B", "3A"]
    assert out.tags["company_key"] == company_key(PERSON["company"])


# -- company name guard ------------------------------------------------------------


def _site(fid: str) -> list[str]:
    p = next(x for x in PROSPECTS if x["id"] == fid)
    return dry_run._research_of(p["pages"]).text.split("\n")


@pytest.mark.parametrize(
    ("lead", "fid", "conflict"),
    [
        ("Escorts Kubota Limited", "real-kubota", True),  # the real case
        ("Kubota Agricultural Machinery India", "same-group", True),  # the reverse
        ("Kavach Infosoft", "rich-software", False),
        ("Crescent Steel Traders", "long-line-cap", False),
        ("Hofmann Drives India", "country-head-subsidiary", False),
        ("Shakti Forgings Pvt Ltd", "rich-auto-parts", False),
    ],
)
def test_company_name_guard(lead: str, fid: str, conflict: bool) -> None:
    assert bool(name_conflict(lead, _site(fid))) is conflict


def test_shorter_forms_and_customers_are_no_conflict() -> None:
    assert name_conflict("Kavach Infosoft", ["Kavach | Payroll software"]) is None
    assert (
        name_conflict("Crescent Steel Traders", ["Crescent Steel - TMT bars"]) is None
    )
    assert name_conflict("Shakti Forgings", ["We supply Tata Motors Ltd."]) is None
    assert name_conflict("Shakti Forgings", ["Shakti Castings Pvt Ltd | Home"]) == (
        "Shakti Castings Pvt Ltd"
    )


def test_the_kubota_lead_gets_an_approved_email_with_no_ai_call() -> None:
    p = next(x for x in PROSPECTS if x["id"] == "real-kubota")
    research = SiteResearch()
    research.outcome = dry_run._research_of(p["pages"])
    model = ScriptedModel()
    outcome = _service(model, research=research).attempt(
        _inputs(frozen_variables=p["person"])
    )
    assert model.v2_calls == [] and outcome.kind == "GENERATED"
    assert outcome.tags["approved_why"] == "company_name_mismatch"
    assert "Kubota Agricultural" in outcome.tags["name_conflict"]
    assert outcome.facts_used == () and "Kubota" not in outcome.body_html


# -- fallbacks -------------------------------------------------------------------


def _praise(prospect: dict) -> str:
    data = good_blanks(prospect)
    data["fact"] = "Shakti Forgings is a leading supplier to 14 OEMs."
    return json.dumps(data)


def test_bad_blanks_get_one_retry_with_the_exact_problems() -> None:
    model = ScriptedModel(first_email_blanks=[_praise])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.tags["template_key"] == "3A"
    assert outcome.tags["rewrites"] == 1 and model.count("first_email_blanks") == 2
    fix = _prospect_of(model, 1)["FIX"]
    assert "fact says 'leading': no praise words." in fix["problems"]
    assert fix["blanks"]["fact"].startswith("Shakti Forgings is a leading")


def test_still_bad_after_the_retry_sends_an_approved_email_with_the_codes() -> None:
    model = ScriptedModel(first_email_blanks=[_praise, _praise])
    outcome = _service(model).attempt(_inputs())
    assert outcome.kind == "GENERATED" and outcome.failure_codes == ()
    tags = outcome.tags
    assert tags["approved_why"] == "blanks_rejected" and tags["thin"] == "approved"
    assert "fact_praise" in tags["rejected_codes"] and "template_key" not in tags
    assert tags["blanks"]["fact"].startswith("Shakti Forgings is a leading")
    assert outcome.cost_micros > 0 and outcome.facts_used == ()
    assert len(json.dumps(tags)) < 4096


def test_no_retry_from_the_budget_warning_share() -> None:
    model = ScriptedModel(first_email_blanks=[_praise])
    outcome = _service(model).attempt(_inputs(allow_rewrite=False))
    assert model.count("first_email_blanks") == 1 and outcome.tags["rewrites"] == 0
    assert outcome.tags["approved_why"] == "blanks_rejected"


def test_a_retry_error_sends_an_approved_email() -> None:
    from app.modules.personalization.ports import ModelTimeout

    model = ScriptedModel(first_email_blanks=[_praise, ModelTimeout()])
    outcome = _service(model).attempt(_inputs())
    assert outcome.tags["rewrite_error"] == "model_timeout"
    assert outcome.tags["approved_why"] == "blanks_rejected"


def test_bad_blanks_without_approved_emails_send_the_reference() -> None:
    model = ScriptedModel(first_email_blanks=[_praise, _praise])
    outcome = _service(model).attempt(_inputs(objective=_config(thin_emails=[])))
    assert (
        outcome.kind == "FALLBACK" and "fact_praise" in outcome.tags["fallback_reason"]
    )


def test_no_first_emails_uses_an_approved_thin_email_with_no_ai() -> None:
    model = ScriptedModel()
    outcome = _service(model).attempt(_inputs(objective=_config(first_emails=[])))
    assert model.v2_calls == [] and outcome.kind == "GENERATED"
    assert outcome.tags["approved_why"] == "no_first_emails"


def test_no_first_emails_and_no_thin_emails_fails_visibly() -> None:
    with pytest.raises(NoFirstEmail) as err:
        _service(ScriptedModel()).attempt(
            _inputs(objective=_config(first_emails=[], thin_emails=[]))
        )
    assert err.value.code == "no_first_email" and err.value.permanent


def test_thin_evidence_and_follow_ups_stay_as_built() -> None:
    thin = _service(ScriptedModel(), research=SiteResearch(text="")).attempt(_inputs())
    assert thin.tags["approved_why"] == "thin"


# -- the email as sent -----------------------------------------------------------


def test_every_paragraph_is_separate_html() -> None:
    # The rich-software break: one body string with line breaks became <br>.
    assert _paragraphs(["One.\nTwo.", "Three."]) == ("One.", "Two.", "Three.")
    outcome = _service(ScriptedModel()).attempt(_inputs())
    body = outcome.body_html
    assert body.count("<p>") == 7 and body.count("<br>") == 1  # the sign-off only
    assert "  " not in body and "{" not in body and "}" not in body


def test_the_samples_reply_shows_the_template_key() -> None:
    from app.modules.integrations.revenueos_approval import _email_out
    from app.modules.personalization.schemas import PreviewItemOut, PreviewRecipientOut

    def item(tags: dict) -> PreviewItemOut:
        return PreviewItemOut(
            id=uuid.uuid4(),
            recipient=PreviewRecipientOut(audience_member_id=uuid.uuid4()),
            step_id=uuid.uuid4(),
            step_position=1,
            state="OK",
            tags=tags,
        )

    out = _email_out(1, item({"template_key": "1B", "score": 100}))
    assert out.template_key == "1B" and not out.approved_email_used
    rejected = _email_out(
        1,
        item(
            {
                "thin": "approved",
                "approved_why": "blanks_rejected",
                "rejected_codes": ["fact_praise"],
            }
        ),
    )
    assert rejected.template_key is None and rejected.rejected_draft_codes == [
        "fact_praise"
    ]
    assert rejected.approved_why == "blanks_rejected"


# -- the dry run -------------------------------------------------------------------


def test_the_dry_run_prints_one_filled_example_per_template() -> None:
    fills = [(blanks, ctx) for ctx, blanks in SCENARIOS.values()]
    lines = dry_run.template_examples([{"_fills": fills}], TEMPLATES)
    text = "\n".join(lines)
    assert "no blanks of this run fit" not in text
    for key, (_, subject) in EXPECTED.items():
        assert f"template {key} (" in text and f"Subject: {subject}" in text
    assert "{" not in text
    none = dry_run.template_examples([], TEMPLATES[:1])
    assert none[-1] == "template 1A: no blanks of this run fit it"
