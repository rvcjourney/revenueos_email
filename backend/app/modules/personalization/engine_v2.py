"""Email engine v2 (E2, simplified in E2b, E2c quality).

Per email:
1. CODE picks one lead fact from the evidence pack by type (GROWTH > CUSTOMERS
   with a count of one buyer type > REACH > other CUSTOMERS > SIZE > OFFERING)
   and an angle for that type, rotated within the batch, plus the best other
   CUSTOMERS or OFFERING fact (who buys from them).
   Generic rules only, nothing about one product.
2. ONE short writer call: the fixed instructions and the campaign block (product
   data and the project's style examples) first, so the provider caches them;
   then the two facts, angle and persona. Out: their_buyers (who buys from THIS
   company), 5 subjects, 1 body, fact id. A model timeout is retried once, then
   the reference is sent. Code adds the greeting and, per link_policy, the link
   line (product.link_text + signup_url); the writer never writes a link.
3. Code checks. HARD problems (wrong company, unknown numbers or names, forbidden
   or banned words, asks, links, copied examples) block; SOFT ones (length,
   subject echo, similarity, guess wording) only score.
4. At most one rewrite, only for HARD problems (with the draft and the exact
   problems) or a near-duplicate of a batch email (with a new angle). The best
   clean draft is sent; with none, the approved reference email.
THIN evidence (no website fact): no AI. Of the project's approved emails for
the persona (product.thin_emails) the one least used in the workspace's recent
emails is checked and sent; none for the persona means the reference.
E2d: the site's "we/our" reaches the writer as the company; an example search
names a place and sizes only in employees; a follow-up keeps the thread's
subject and makes a new point; a bad subject drops only itself.
E2e: only the first email is AI-written. A follow-up is an approved email
(product.thin_emails) never written for this person before: the persona's,
else any other, least recently used first; none left fails the email with
no_unused_approved_email. A lead fact must be concrete (evidence.is_concrete).
A draft still failing a hard check or too short after its one rewrite is
replaced by an approved email; its codes go in tags.rejected_draft_codes, never
in the email's failure codes. v2 emails have no preheader.
The judge is off for live v2 unless the setting turns it on, and then it only
logs.

Trust: website text, lead fields and earlier emails reach the model only as JSON
data. Product facts, claims, offers and examples come from the campaign's
objective (`product`), never from code. It never returns REJECTED.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.modules.campaigns.message_rendering import compute_content_digest
from app.modules.personalization.brand_layout import render_for_config
from app.modules.personalization.context_builder import build_context
from app.modules.personalization.cost import cost_micros
from app.modules.personalization.evidence import EvidenceFact, pack_from_research
from app.modules.personalization.playbook import persona_of
from app.modules.personalization.ports import (
    Fact,
    ModelError,
    ModelPermanentError,
    ModelTimeout,
    RecentEmail,
)
from app.modules.personalization.text_utils import (
    _URL_RE,
    containment,
    extract_numbers,
    extract_urls,
    html_to_text,
    significant_tokens,
    word_shingles,
)
from app.modules.personalization.validator import _UNSAFE_RE, assemble_body_html
from app.modules.personalization.version import (
    ENGINE_V2_PROMPT_VERSION,
    GENERATED_RENDERER_VERSION,
    STANDARD_RENDERER_VERSION,
)
from app.modules.templates.sanitizer import sanitize_email_html

if TYPE_CHECKING:
    from app.modules.personalization.service import (
        AttemptOutcome,
        GenerationInputs,
        PersonalizationService,
    )

TEXT_SIMILAR = 0.6  # share of 3-word shingles copied from another email
EXAMPLE_RUN = 8  # words in a row that may not be copied from a style example
RECENT_IN_PROMPT = 5

# Fact types, most useful first (the evidence pack's own types).
# E2-7: a CUSTOMERS line with a count of one buyer type leads to a type-1 email,
# so it goes before REACH; one without such a count goes after it.
FACT_ORDER = (
    "GROWTH",
    "CUSTOMERS",
    "REACH",
    "CUSTOMERS_NO_COUNT",
    # e2-8: the product line before SIZE; a SIZE or OFFERING line that names no
    # product ("a team of over 200 specialists") last.
    "OFFERING",
    "SIZE",
    "NO_PRODUCT",
)
THIN_ANGLE = "thin-persona"
TEMPLATE_ANGLE = "first-template"  # email 1 from an approved template (E2-6)

# Generic writing rules, never product facts.
_BANNED_RE = re.compile(
    r"\b(ai[- ]powered|platform|leading|revolution\w*|game[- ]chang\w*|"
    r"cutting[- ]edge|world[- ]class|best[- ]in[- ]class|synerg\w*|seamless\w*|"
    r"leverag\w*|unlock\w*|empower\w*|skyrocket\w*|supercharg\w*|"
    r"hope (this|you) (finds|find|are)|i'?m reaching out|i am reaching out|"
    r"impressed (by|with)|just checking in|touching base|circling back|"
    r"act now|limited time|last chance|urgent)\b",
    re.IGNORECASE,
)
# We give companies and contacts, not orders: no promise of orders or sales.
_PROMISE_RE = re.compile(
    r"\b(we help|increase your (business|sales|revenue)|one[- ]click|guarantee\w*|"
    r"get (more |new )?(orders|sales)|more (orders|sales)|"
    r"(boost|double|grow|increase) your (sales|orders|revenue))\b",
    re.IGNORECASE,
)
_FILLER_RE = re.compile(
    r"\b(just\s+(following|checking)\s+(up|in)|checking\s+in|following\s+up|"
    r"circl(e|ing)\s+back|bump(ing)?\s+(this|it)|touching\s+base|"
    r"in case you missed|did you (get|see) my)\b",
    re.IGNORECASE,
)
_GUESS_RE = re.compile(
    r"\b(may|might|often|probably|many|most|likely|usually|perhaps|some)\b",
    re.IGNORECASE,
)
_AS_A_ROLE_RE = re.compile(r"(?:^|[.!?:]\s+)as an?\s", re.IGNORECASE)
_ASK_RE = re.compile(
    r"\b(let me know|reply|write back|shall i|should i|can i send|would you like|"
    r"are you open|book a|schedule|call me|let'?s talk|happy to (share|send|show))\b",
    re.IGNORECASE,
)
_SAMPLE_RE = re.compile(r"\bsample\b|\bfree list\b|\btrial list\b", re.IGNORECASE)
_LEGAL_NAME_RE = re.compile(
    r"\b((?:[A-Z][\w&.'-]*\s){1,4}(?:Pvt\.?\s*Ltd\.?|Private Limited|Limited|Ltd\.?|"
    r"LLP|Inc\.?))"
)
# An example search in quotes, double, single or curly ("steel fabricators in
# Gujarat", 'manufacturers in Pune', ‘...’): its places, roles and sizes are
# allowed. A single quote opens only after a non-letter, so "they've" is no quote.
_QUOTED_RE = re.compile(
    r"[\"“”]([^\"“”\n]{2,160})[\"“”]"
    r"|(?<![A-Za-z])['‘]([^'‘’\n]{2,160})['’](?![A-Za-z])"
)
# An example search is [role at] company type + place + size: never intent.
_SEARCH_INTENT_RE = re.compile(
    r"\b(need(s|ing)?|looking for|wants?|wanting|underway|ready to buy|interested)\b",
    re.IGNORECASE,
)
# A named city, state or region ("in Pune", "across Gujarat"); not "in India".
_SEARCH_PLACE_RE = re.compile(r"\b(?:in|across)\s+(?!India\b)[A-Z]")
# A place described, not named ("cities near Pune", "states where ...").
_SEARCH_VAGUE_PLACE_RE = re.compile(
    r"\b(near|nearby|around|where|outside|except|excluding|without|beyond|not)\b|n't\b",
    re.IGNORECASE,
)
# A size in a search: only a headcount ("50+ employees"), never projects or acres.
_SEARCH_SIZE_RE = re.compile(r"\d[\d,]*\s*\+?\s*([A-Za-z]+)")
_HEADCOUNT = frozenset({"employees", "workers", "staff"})
# A paragraph with an example search (not a remark like "please send an email").
_SEARCH_VERB_RE = re.compile(
    r"\b(type[sd]?|typing|write[s]?|search(es)?|ask[s]?|enter[s]?|describe[s]?)\b",
    re.IGNORECASE,
)
_CUSTOMER_NO_RE = re.compile(
    r"\b(?:customer|client|buyer)\s+(?:number|no\.?|#)\s*(\d[\d,]*)", re.IGNORECASE
)
_YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")
# The sender speaking ("we", "our", "us"; not the country "US").
_WE_RE = re.compile(r"\b(we|we're|we've|our|ours|us)\b", re.IGNORECASE)
# The middle paragraph shows one concrete scene, never a vague generality.
_VAGUE_RE = re.compile(
    r"(?:^|(?<=[.!?:]\s))many (companies|teams|firms|businesses)\b|"
    r"\bstruggl\w*|\bfac(e|es|ing) (\w+ )?challenges\b",
    re.IGNORECASE | re.MULTILINE,
)
# A question about places other than one named ("which city outside Gujarat?").
_OUTSIDE_PLACE_RE = re.compile(
    r"\b(?i:outside|beyond|other than|apart from)\s+(?:the\s+)?[A-Z]"
)
_CURIOUS_RE = re.compile(r"\bcurio(us|sity)\b", re.IGNORECASE)
_QUESTION_RE = re.compile(
    r"^\s*((who|what|where|which|when|how|why)\s+(is|are|was|were|will|would|"
    r"could|can|do|does|did|should|has|have)|(is|are|do|does|can|will|could|"
    r"would|should|has|have)\s)\b",
    re.IGNORECASE,
)
_PUNCT_RUN_RE = re.compile(r"[?!.,;:](?:\s*[?!.,;:])+")
# Words too general to show who the buyers are (stems, see _stems).
_GENERIC_STEMS = frozenset("buyer place grow compa firms busin peopl teams".split())
_SENTENCE_RE = re.compile(r"(?<=[.!?:])\s+|\n")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_PLACEHOLDER_RE = re.compile(
    r"\{\{|\}\}|\[\[|\]\]|\[[a-z _]{2,20}\]|<[a-z/][^>]*>", re.IGNORECASE
)
_REPLY_PREFIX_RE = re.compile(r"^\s*(re|fwd?)\s*:", re.IGNORECASE)
_GREETING_RE = re.compile(r"^(hi|hello|dear)\b[^\n]{0,60}$", re.IGNORECASE)
# A closing line ("Best regards,", "Thanks, Rohit"): code adds the sign-off.
_CLOSING_RE = re.compile(
    r"^(best|warm|kind|warmest)?\s*(regards|thanks|thank you|many thanks|cheers|"
    r"sincerely|yours (truly|sincerely)|best wishes)\b[,.!]?[^\n?]{0,40}$",
    re.IGNORECASE,
)
# Capitalised words any email may use (not company or person names).
_COMMON_NAMES = frozenset(
    "i india indian english hindi excel whatsapp google linkedin january february "
    "march april may june july august september october november december monday "
    "tuesday wednesday thursday friday saturday sunday diwali".split()
)
# Words that answer the same subject (soft echo check).
_SAME = {
    **dict.fromkeys(
        "buyer buyers customer customers client clients order orders".split(), "buyer"
    ),
    **dict.fromkeys(
        "market markets city cities state states region regions country countries "
        "place places area areas".split(),
        "place",
    ),
    **dict.fromkeys("grow growth growing expand expansion expanding".split(), "grow"),
    **dict.fromkeys(
        "dealer dealers dealership dealerships distributor distributors distribution "
        "distribute distributes distributing".split(),
        "dealer",
    ),
}
# Word families: "farm" ~ "farmers" ~ "farming", "build" ~ "builders".
_SUFFIXES = ("ings", "ers", "ing", "er")
SOFT_PENALTY = {
    "too_short": 15,
    "too_long": 15,
    "subject_length": 10,
    "subject_not_answered": 10,
    "no_guess_wording": 10,
    "subject_types": 5,
    "subject_generic": 10,
    "subject_similar": 10,
    "repeats_previous": 15,
    "opening_similar": 10,
    "body_similar": 20,
    "filler_followup": 15,
}


@dataclass(frozen=True)
class Draft:
    fact_id: str
    subjects: tuple[Mapping[str, str], ...]  # text, type
    paragraphs: tuple[str, ...]  # the body without the greeting


@dataclass(frozen=True)
class Check:
    hard: tuple[tuple[str, str], ...]  # (code, the exact problem)
    soft: tuple[str, ...]
    score: int
    subject: str = ""
    subject_type: str = ""
    near_duplicate: bool = False

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(code for code, _ in self.hard))


@dataclass(frozen=True)
class CheckContext:
    company: str
    product_name: str
    step: int
    corpus: str  # every fact, lead field and product text: numbers and names
    fact_text: str  # its numbers may be said "plus one"
    forbidden: tuple[str, ...]  # literal phrases quoted in forbidden_claims
    never_say: tuple[str, ...]
    sample_offer: bool
    examples: tuple[str, ...] = ()
    previous_body: str | None = None
    subject_fixed: str | None = None
    recent: tuple[RecentEmail, ...] = ()
    min_words: int = 75
    max_words: int = 120
    subject_min: int = 5
    subject_max: int = 9


@dataclass
class _Spend:
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    cost_micros: int = 0
    calls: list[str] = field(default_factory=list)

    def add(self, what: str, completion: Any) -> None:
        self.calls.append(what)
        if what == "blanks" or self.model is None:
            self.model = completion.model
        self.input_tokens += completion.input_tokens
        self.output_tokens += completion.output_tokens
        self.cost_micros += cost_micros(
            completion.model, completion.input_tokens, completion.output_tokens
        )
        self.latency_ms += getattr(completion, "latency_ms", 0)


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def opening_of(paragraphs: Sequence[str]) -> str:
    """The first sentence after the greeting."""
    rest = [p for p in paragraphs if p.strip() and not _GREETING_RE.match(p.strip())]
    first = rest[0] if rest else ""
    return re.split(r"(?<=[.!?])\s+", first.strip())[0] if first else ""


def recent_from(
    subject: str, body_text: str, tags: Mapping[str, Any] | None = None
) -> RecentEmail:
    """A written email for later ones in the workspace; its tags give the first
    email template and the company hash (E2-6), the same for previews and real
    sending."""
    paragraphs = [p for p in body_text.split("\n") if p.strip()]
    tags = tags if isinstance(tags, Mapping) else {}
    return RecentEmail(
        subject=subject,
        opening=opening_of(paragraphs),
        body=body_text,
        template_key=tags.get("template_key") or None,
        company_key=tags.get("company_key") or None,
    )


_LEGAL_SUFFIX_RE = re.compile(
    r"[\s,]+(pvt\.?|private|ltd\.?|limited|llp|inc\.?|co\.?)\b.*$", re.IGNORECASE
)
_BE = {
    "are": "is",
    "were": "was",
    "have": "has",
    "do": "does",
    "re": "is",
    "ve": "has",
    "ll": "will",
    "d": "would",
}
_KEEP = frozenset("can could will would shall should may might must".split())
_WE_VERB_RE = re.compile(
    r"\b[Ww]e(?:['’](re|ve|ll|d)\b|\s+((?:also|now|currently|proudly|already|still|"
    r"only|even|today)\s+)?([a-z]+)\b)"
)


def short_company(company: str) -> str:
    """ "Shakti Forgings Pvt Ltd" -> "Shakti Forgings"."""
    return _LEGAL_SUFFIX_RE.sub("", company).strip() or company


def _third_person_verb(verb: str) -> str:
    if verb in _BE:
        return _BE[verb]
    if verb in _KEEP or verb.endswith("ed"):
        return verb
    if verb.endswith(("s", "sh", "ch", "x", "z", "o")):
        return verb + "es"
    if len(verb) > 2 and verb.endswith("y") and verb[-2] not in "aeiou":
        return verb[:-1] + "ies"
    return verb + "s"


def third_person(text: str, company: str) -> str:
    """Their website's first person as their company, before the writer sees it:
    "We supply 14 OEMs" -> "Shakti Forgings supplies 14 OEMs", "our" ->
    "Shakti Forgings'", so the email never says "we" about the prospect.
    shortcut: a verb after "and" stays as written ("and export"), the writer
    restates the fact anyway; conjugate it if drafts show it."""
    name = short_company(company)
    if not name or not _WE_RE.search(text):
        return text

    def verb(m: re.Match[str]) -> str:
        if m.group(1):
            return f"{name} {_BE[m.group(1)]}"
        return f"{name} {m.group(2) or ''}{_third_person_verb(m.group(3))}"

    text = _WE_VERB_RE.sub(verb, text)
    owner = f"{name}'" if name.endswith("s") else f"{name}'s"
    text = re.sub(r"\b[Oo]urs?\b", owner, text)
    return re.sub(r"\bus\b", name, text)


def pick_fact(facts: Sequence[EvidenceFact]) -> EvidenceFact | None:
    """The one fact to write from: the most useful type, then the best score."""
    from app.modules.personalization.evidence import names_product
    from app.modules.personalization.first_email import has_customer_count

    order = {t: i for i, t in enumerate(FACT_ORDER)}

    def kind(f: EvidenceFact) -> str:
        if f.type == "CUSTOMERS" and not has_customer_count(f.text):
            return "CUSTOMERS_NO_COUNT"
        if f.type in ("SIZE", "OFFERING") and not names_product(f.text):
            return "NO_PRODUCT"
        return f.type

    return min(
        facts,
        key=lambda f: (order.get(kind(f), len(order)), -f.score),
        default=None,
    )


def greeting(first_name: str) -> str:
    return f"Hi {first_name}," if first_name else "Hi,"


def tidy(text: str) -> str:
    """One punctuation mark where the model wrote a run ("??", "?.", ",,")."""
    return _PUNCT_RUN_RE.sub(
        lambda m: "?" if "?" in m.group(0) else m.group(0)[0], text.strip()
    )


def _paragraphs(raw: object) -> tuple[str, ...]:
    # One paragraph per line: a line break inside one would render as <br>.
    paragraphs = [
        tidy(line)
        for p in raw  # type: ignore[attr-defined]
        for line in str(p).split("\n")
        if line.strip()
    ]
    # The greeting is added by code; drop one the model wrote anyway.
    if paragraphs and _GREETING_RE.match(paragraphs[0]):
        paragraphs = paragraphs[1:]
    return strip_sign_off(paragraphs)


def strip_sign_off(paragraphs: Sequence[str]) -> tuple[str, ...]:
    """Without a sign-off the model (or an approved email) wrote: a closing line
    at the end, with or without a short name line after it."""
    out = list(paragraphs)
    for _ in range(2):
        if not out:
            break
        last = out[-1].strip()
        if _CLOSING_RE.match(last.split("\n")[0].strip()):
            out.pop()
        elif (
            len(out) >= 2
            and _CLOSING_RE.match(out[-2].strip().split("\n")[-1].strip())
            and len(last.split()) <= 5
            and "?" not in last
        ):
            out[-2:] = []
        else:
            break
    return tuple(out)


def sign_off_text(product: Any) -> str:
    """The project's sign_off, else "Regards," and the product name: never empty.
    Product data only (never the mailbox), so a sample and the real email match."""
    own = (getattr(product, "sign_off", "") or "").strip()
    if own:
        return own
    name = (getattr(product, "name", "") or "").strip()
    return f"Regards,\n{name}" if name else "Regards,"


def has_sign_off(text: str, sign_off: str) -> bool:
    """The text already ends with a sign-off (its own closing or this one)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()][-4:]
    first = sign_off.split("\n")[0].strip().lower()
    return any(_CLOSING_RE.match(line) or line.lower() == first for line in lines)


def thread_subject_of(inputs: GenerationInputs) -> str | None:
    """A follow-up's subject: the thread's, threaded or not ("Re:" stripped when
    not threaded); None for a first email."""
    if inputs.thread_subject:
        return inputs.thread_subject
    previous = inputs.previous
    if previous is None or not previous.subject:
        return None
    return re.sub(r"^(\s*(re|fwd?)\s*:\s*)+", "", previous.subject, flags=re.I) or None


def v2_reference(
    service: PersonalizationService, inputs: GenerationInputs
) -> tuple[str, str, str]:
    """(subject, body, digest) of the reference email in a v2 campaign: the
    thread's subject on a follow-up, and the sign-off unless the reference
    already ends with one (never two)."""
    subject, body, _ = service.render_reference(
        replace(
            inputs, thread_subject=thread_subject_of(inputs), reference_preheader=None
        )
    )
    sign_off = sign_off_text(inputs.objective.product)
    if not has_sign_off(html_to_text(body), sign_off):
        block = assemble_body_html((sign_off,), frozenset())
        # shortcut: a branded HTML reference gets it before </body>, outside its
        # content table; fine while v2 campaigns are TEXT.
        if "</body>" in body:
            body = body.replace("</body>", f"{block}</body>", 1)
        else:
            body += block
    digest = compute_content_digest(subject, body, STANDARD_RENDERER_VERSION)
    return subject, body, digest


def _quoted(text: str) -> list[str]:
    return [m.group(1) or m.group(2) for m in _QUOTED_RE.finditer(text)]


def _searches(paragraphs: Sequence[str], product_name: str) -> list[str]:
    """The example searches: quotes in a paragraph that names the product or
    says type/write/search/ask/describe."""
    product = _norm(product_name)
    return [
        q
        for p in paragraphs
        if _SEARCH_VERB_RE.search(p) or (product and product in _norm(p))
        for q in _quoted(p)
    ]


def search_problems(search: str) -> list[str]:
    """An example search is [role at] company type + a named city, state or
    region + an optional size in employees. A narrowing line ("only companies
    with more than 20 employees") needs no place."""
    out: list[str] = []
    narrowing = search.strip().lower().startswith("only ")
    if not narrowing and not _SEARCH_PLACE_RE.search(search):
        out.append(f"'{search}' needs a named city, state or region (\"in Pune\").")
    if m := _SEARCH_VAGUE_PLACE_RE.search(search):
        out.append(f"Remove '{m.group(0)}' from '{search}': name the place itself.")
    for m in _SEARCH_SIZE_RE.finditer(search):
        if m.group(1).lower() not in _HEADCOUNT:
            out.append(
                f"'{m.group(0)}' in '{search}': give size only as employees "
                '("with 50+ employees").'
            )
    return out


def customer_number_problems(text: str, fact_text: str) -> list[str]:
    """ "customer number N" only as the fact's own number plus one."""
    allowed = {int(n) + 1 for n in extract_numbers(fact_text) if n.isdigit()}
    return [
        f"'{m.group(0)}' must be the fact's number plus one"
        for m in _CUSTOMER_NO_RE.finditer(text)
        if int(m.group(1).replace(",", "")) not in allowed
    ]


def speaker_problems(text: str, prospect_facts: str) -> list[str]:
    """We/our/us next to a fact about the prospect: their website's first person
    copied as if the sender said it ("We supply 14 OEMs across India")."""
    if not prospect_facts.strip():
        return []
    numbers = extract_numbers(prospect_facts)
    stems = _specific(prospect_facts)
    out: list[str] = []
    for sentence in _SENTENCE_RE.split(_plain(text)):
        we = [m for m in _WE_RE.finditer(sentence) if m.group(0) != "US"]
        if we and (
            extract_numbers(sentence) & numbers or len(_specific(sentence) & stems) >= 2
        ):
            out.append(
                f"'{sentence.strip()}' says '{we[0].group(0)}' about their company: "
                'write it as the company ("<Company> supplies ...") or "you".'
            )
    return out


def _plain(text: str) -> str:
    """The text a reader takes as our own statement: no example searches, no URLs."""
    return _QUOTED_RE.sub(" ", _URL_RE.sub(" ", text))


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text)}


def unknown_names(text: str, known: set[str]) -> list[str]:
    """Capitalised words, not starting a sentence, that the data never mentions."""
    found: list[str] = []
    for sentence in _SENTENCE_RE.split(text):
        for word in _WORD_RE.findall(sentence)[1:]:
            low = word.lower()
            if (
                not word[0].isupper()
                or low in known
                or low in _COMMON_NAMES
                or (word.isupper() and len(word) <= 4)  # HR, GST, CSV, OEM
                or (word.endswith("s") and low[:-1] in known | _COMMON_NAMES)
            ):
                continue
            if word not in found:
                found.append(word)
    return found


def allowed_numbers(ctx: CheckContext) -> set[str]:
    plus_one = {str(int(n) + 1) for n in extract_numbers(ctx.fact_text) if n.isdigit()}
    return extract_numbers(ctx.corpus) | plus_one


def _subject_problems(text: str, ctx: CheckContext, numbers: set[str]) -> list[str]:
    problems: list[str] = []
    if not text:
        problems.append("is empty")
    if _norm(ctx.product_name) and _norm(ctx.product_name) in _norm(text):
        problems.append("names our product")
    if "!" in text:
        problems.append("has '!'")
    if _REPLY_PREFIX_RE.match(text):
        problems.append("starts with Re:/Fwd:")
    for regex in (_PROMISE_RE, _BANNED_RE):
        if m := regex.search(text):
            problems.append(f"says '{m.group(0)}'")
    for n in sorted(extract_numbers(text) - numbers):
        problems.append(f"has the number {n}, which is not in the data")
    if any(len(w) >= 5 and w.isupper() for w in _WORD_RE.findall(text)):
        problems.append("uses capitals")
    if m := _CURIOUS_RE.search(text):
        problems.append(f"says '{m.group(0)}'")
    if _QUESTION_RE.match(text) and not text.endswith("?"):
        problems.append("is a question without '?'")
    problems += customer_number_problems(text, ctx.fact_text)
    for year in sorted(
        set(_YEAR_RE.findall(text)) & set(_YEAR_RE.findall(ctx.fact_text))
    ):
        problems.append(f"has the year {year} from the fact")
    return problems


def _runs(text: str) -> set[tuple[str, ...]]:
    """EXAMPLE_RUN-word runs inside one sentence (none across sentences)."""
    runs: set[tuple[str, ...]] = set()
    for sentence in re.split(r"[.!?\n]+", text):
        if len(sentence.split()) >= EXAMPLE_RUN:
            runs |= word_shingles(sentence, EXAMPLE_RUN)
    return runs


def _stem(word: str) -> str:
    if word in _SAME:
        return _SAME[word][:5]
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)][:5]
    return word[:5]


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in significant_tokens(text)}


def _specific(text: str) -> set[str]:
    return _stems(text) - _GENERIC_STEMS


def _last_question(text: str) -> str:
    questions = re.findall(r"[^.!?\n]*\?", text)
    return questions[-1].strip() if questions else ""


def hard_problems(
    paragraphs: Sequence[str], ctx: CheckContext
) -> list[tuple[str, str]]:
    """Problems that block a draft (the body only), each with its exact detail."""
    out: list[tuple[str, str]] = []

    def flag(code: str, detail: str) -> None:
        if (code, detail) not in out:
            out.append((code, detail))

    content = [p for p in paragraphs if p.strip()]
    text = "\n".join(content)
    if not content:
        flag("empty_body", "The body is empty.")
        return out
    if m := _PLACEHOLDER_RE.search(text):
        flag("body_placeholder", f"Remove the placeholder or markup '{m.group(0)}'.")

    company = _norm(ctx.company)
    for name in _LEGAL_NAME_RE.findall(text):
        if _norm(name) and _norm(name) not in company and company not in _norm(name):
            flag("wrong_company", f"'{name.strip()}' is not the recipient's company.")

    plain = _plain(text)
    quoted = _quoted(text)
    for n in sorted(extract_numbers(plain) - allowed_numbers(ctx)):
        flag("unsupported_number", f"The number {n} is not in the data.")
    known = _words(ctx.corpus) | {w for q in quoted for w in _words(q)}
    for name in unknown_names(plain, known):
        flag("unsupported_name", f"The name '{name}' is not in the data.")

    lowered = text.lower()
    for phrase in ctx.forbidden:
        if phrase.lower() in lowered:
            flag("forbidden_claim", f"Remove '{phrase}' (forbidden claim).")
    for phrase in ctx.never_say:
        if phrase.lower() in lowered:
            flag("never_say_violation", f"Remove '{phrase}' (never say).")
    for code, regex in (
        ("banned_word", _BANNED_RE),
        ("promise", _PROMISE_RE),
        ("unsafe_content", _UNSAFE_RE),
    ):
        for m in regex.finditer(text):
            flag(code, f"Remove '{m.group(0)}'.")
    if _AS_A_ROLE_RE.search(text):
        flag("as_a_role", "Do not start a sentence with 'As a ...'.")
    if not ctx.sample_offer and _SAMPLE_RE.search(text):
        flag("sample_offer_off", "Do not offer a sample or a free list.")
    for m in _VAGUE_RE.finditer(text):
        flag(
            "vague_middle",
            f"Remove '{m.group(0)}': show one concrete scene from their buyers' "
            "world, worded as a guess.",
        )

    # One ask: the last question; at most 2 question marks.
    if text.count("?") > 2:
        flag("too_many_questions", "Use at most 2 question marks.")
    if not content[-1].rstrip().endswith("?"):
        flag("ask_not_last", "End the body with one easy, specific question.")
    for p in content[:-1]:
        if m := _ASK_RE.search(p):
            flag("ask_not_last", f"'{m.group(0)}' is an ask before the last question.")
    # Code adds the link line (link_policy); the text never carries one.
    if extract_urls(text) or re.search(r"https?://|www\.", text):
        flag("link_in_body", "Do not write a link: code adds it.")

    for detail in speaker_problems(text, ctx.fact_text):
        flag("wrong_speaker", detail)
    for detail in customer_number_problems(text, ctx.fact_text):
        flag("customer_number", detail)
    for q in _searches(content, ctx.product_name):
        for detail in search_problems(q):
            flag("search_shape", detail)

    # The example search: [role at] company type + place + size, nothing else.
    for q in quoted:
        if m := _SEARCH_INTENT_RE.search(q):
            flag(
                "search_intent",
                f"Remove '{m.group(0)}' from the example search: only [role at] "
                "company type + place + size.",
            )

    # A search in a named place, then a question about places outside one, says
    # two things (no city-to-state list: any such question is refused).
    question = _last_question(text)
    if any(_SEARCH_PLACE_RE.search(q) for q in quoted) and (
        m := _OUTSIDE_PLACE_RE.search(question)
    ):
        flag(
            "search_contradicts_question",
            f"The example search names a place, so the question must not ask "
            f"'{m.group(0)[:-1].strip()} ...': ask without outside, beyond, other "
            "than or apart from a place.",
        )

    # A follow-up adds a new point: never the previous question, search, opening
    # (the fact restated) or most of its text.
    if ctx.previous_body:
        if containment(
            word_shingles(text), word_shingles(ctx.previous_body)
        ) >= TEXT_SIMILAR or (
            opening_of(content)
            and containment(
                word_shingles(opening_of(content)),
                word_shingles(opening_of(ctx.previous_body.split("\n"))),
            )
            >= TEXT_SIMILAR
        ):
            flag(
                "repeats_previous_point",
                "Make a new point, not the one in the previous email.",
            )
        before = _last_question(ctx.previous_body)
        if before and (
            containment(word_shingles(_last_question(text)), word_shingles(before))
            >= TEXT_SIMILAR
        ):
            flag("repeats_previous_question", "Ask a new question, not the last one.")
        if {_norm(q) for q in quoted} & {_norm(q) for q in _quoted(ctx.previous_body)}:
            flag("repeats_previous_search", "Write a new example search.")

    # The style examples teach the style only.
    runs = _runs(text)
    for example in ctx.examples:
        copied = runs & _runs(example)
        if copied:
            flag(
                "copies_example",
                f"Do not copy '{' '.join(min(copied))}' from an example.",
            )
        if {_norm(q) for q in quoted} & {_norm(q) for q in _quoted(example)}:
            flag("copies_example", "Write a new example search, not an example's.")
    return out


def check_draft(draft: Draft, ctx: CheckContext) -> Check:
    """Every code check of an approved email. Pure. Picks the best subject that
    passes the hard rules."""
    hard = hard_problems(draft.paragraphs, ctx)
    soft: list[str] = []
    content = list(draft.paragraphs)
    text = "\n".join(content)

    words = len(text.split())
    if words < ctx.min_words:
        soft.append("too_short")
    if words > ctx.max_words:
        soft.append("too_long")
    if not _GUESS_RE.search("\n".join(content[1:])):
        soft.append("no_guess_wording")
    if ctx.step > 1:
        if _FILLER_RE.search(text):
            soft.append("filler_followup")
        if (
            ctx.previous_body
            and containment(word_shingles(text), word_shingles(ctx.previous_body))
            >= TEXT_SIMILAR / 2
        ):
            soft.append("repeats_previous")
    opening = opening_of(content)
    near_duplicate = False
    for r in ctx.recent:
        if (
            opening
            and r.opening
            and containment(word_shingles(opening), word_shingles(r.opening))
            >= TEXT_SIMILAR
        ):
            soft.append("opening_similar")
        if containment(word_shingles(text), word_shingles(r.body)) >= TEXT_SIMILAR:
            near_duplicate = True
    if near_duplicate:
        soft.append("body_similar")

    subject, subject_type = "", ""
    if ctx.subject_fixed is not None:
        subject, subject_type = ctx.subject_fixed, "thread"
    else:
        numbers = allowed_numbers(ctx)
        answer = _stems(text) | _stems(ctx.fact_text)
        recent_subjects = {_norm(r.subject) for r in ctx.recent}
        best: tuple[int, int] | None = None
        chosen_miss: list[str] = []
        first_problem = ""
        for i, s in enumerate(draft.subjects):
            problems = _subject_problems(s["text"], ctx, numbers)
            if problems:
                first_problem = first_problem or f"'{s['text']}' {problems[0]}"
                continue
            n = len(s["text"].split())
            miss = [
                *(
                    ["subject_length"]
                    if not ctx.subject_min <= n <= ctx.subject_max
                    else []
                ),
                *(["subject_not_answered"] if not _stems(s["text"]) & answer else []),
                *(["subject_similar"] if _norm(s["text"]) in recent_subjects else []),
            ]
            rank = (len(miss), i)
            if best is None or rank < best:
                best, subject, subject_type = rank, s["text"], s["type"]
                chosen_miss = miss
        if best is None:
            hard.append(
                ("no_valid_subject", f"No subject can be used: {first_problem}.")
            )
        else:
            soft.extend(chosen_miss)

    score = 100 - sum(SOFT_PENALTY.get(c, 5) for c in dict.fromkeys(soft))
    return Check(
        tuple(hard),
        tuple(dict.fromkeys(soft)),
        score,
        subject,
        subject_type,
        near_duplicate,
    )


NO_APPROVED_LEFT = "no_unused_approved_email"


class NoApprovedEmailLeft(ModelPermanentError):
    """A follow-up with every approved email already written for this person:
    never repeat one. Permanent, so the sample or the email fails with it."""

    code = NO_APPROVED_LEFT


def approved_key(email: Any) -> str:
    """A stable key of an approved email (its body text), saved in the tags."""
    return hashlib.sha256(_norm(email.body).encode()).hexdigest()[:16]


def pick_approved(
    emails: Sequence[Any],
    persona: str,
    ctx: CheckContext,
    earlier: Sequence[tuple[str | None, str]] = (),
) -> tuple[Any, str] | None:
    """(email, "persona" | "other"): an approved email never written for this
    person (by its key; an earlier email without one by its opening), the
    persona's first, else any other; least recently used in the workspace first,
    ties to the first listed. None when every one was used."""
    keys = {k for k, _ in earlier if k}
    openings = {_norm(opening_of(b.split("\n"))) for k, b in earlier if not k} - {""}

    def opening(e: Any) -> str:
        return _norm(opening_of(e.body.split("\n")))

    def last_use(e: Any) -> int:
        # ctx.recent is newest first: a larger index is an older use.
        subject, first = _norm(e.subject), opening(e)
        return next(
            (
                i
                for i, r in enumerate(ctx.recent)
                if _norm(r.subject) == subject or (first and _norm(r.opening) == first)
            ),
            len(ctx.recent),
        )

    unused = [
        (i, e)
        for i, e in enumerate(emails)
        if approved_key(e) not in keys and opening(e) not in openings
    ]
    for how, group in (
        ("persona", [x for x in unused if persona in x[1].personas]),
        ("other", [x for x in unused if persona not in x[1].personas]),
    ):
        if group:
            return max(group, key=lambda x: (last_use(x[1]), -x[0]))[1], how
    return None


NO_FIRST_EMAIL = "no_first_email"


class NoFirstEmail(ModelPermanentError):
    """Email 1 with neither first_emails nor thin_emails in the product data:
    nothing approved to send, so the sample or the email fails visibly."""

    code = NO_FIRST_EMAIL


class EngineV2:
    def __init__(
        self,
        *,
        writer_model: str,
        judge_model: str = "",
        writer_max_tokens: int = 450,
        body_words: tuple[int, int] = (75, 120),
        subject_words: tuple[int, int] = (5, 9),
        today: Any = lambda: datetime.now(UTC).date().isoformat(),
    ) -> None:
        # writer_model: the model that fills the blanks (setting name kept).
        self.writer_model = writer_model
        self.judge_model = judge_model
        self._max_tokens = writer_max_tokens
        self._body_words = body_words
        self._subject_words = subject_words
        self._today = today
        # The dry run sets a list here to see every attempt; live leaves it None.
        self.trace: list[dict[str, Any]] | None = None

    def attempt(
        self, inputs: GenerationInputs, service: PersonalizationService
    ) -> AttemptOutcome:
        """Raises a ModelError only from the first blanks call (the runner's retry
        policy applies), except a timeout: that is retried once here, then the
        reference is sent. After the first answer every failure falls back."""
        config = inputs.objective
        variables = inputs.frozen_variables
        research = service._research.research(
            workspace_id=inputs.workspace_id,
            company_website=str(variables.get("company_website") or "") or None,
        )
        company = str(variables.get("company") or "").strip()
        first_name = str(variables.get("first_name") or "").strip()
        pack = pack_from_research(company, research, self._today())
        # Their site's "we supply" becomes "<Company> supplies" before the AI.
        pack = replace(
            pack,
            facts=tuple(
                replace(f, text=third_person(f.text, company)) for f in pack.facts
            ),
        )
        lead = build_context(variables, min_facts=0)
        persona = persona_of(str(variables.get("title") or ""))
        spend = _Spend()
        common: dict[str, Any] = {
            "research_status": research.status,
            "research_excerpt": " ".join(f.text for f in pack.facts)[:500],
            "research_url": research.source_url,
        }
        from app.modules.personalization.first_email import company_key

        tags: dict[str, Any] = {
            "engine": "v2",
            "prompt_version": ENGINE_V2_PROMPT_VERSION,
            "persona": persona,
            "evidence_level": pack.level,
            "site_match": pack.site_match,
            "step": inputs.step_position,
            "company_key": company_key(company) or None,
        }
        product = config.product
        if product is None:  # put_config never stamps v2 without product data
            tags["fallback_reason"] = ["product_missing"]
            return service._reference_outcome(
                inputs, context_digest=None, tags=tags, **common
            )

        fact = pick_fact(pack.facts)
        previous = inputs.previous
        link_allowed = bool(product.signup_url) and (
            product.link_policy == "all"
            or (product.link_policy == "follow_ups" and inputs.step_position > 1)
        )
        # Approved emails are checked as written (style examples may be copied).
        ctx = CheckContext(
            company=company,
            product_name=product.name,
            step=inputs.step_position,
            corpus="\n".join(
                [
                    *lead.recipient.values(),
                    *(f.text for f in lead.facts),
                    *(f.text for f in pack.facts),
                    product.name,
                    *product.facts,
                    *product.approved_claims,
                    product.offer,
                    *product.deliverables,
                    previous.body_text if previous else "",
                ]
            ),
            fact_text=fact.text if fact else "",
            forbidden=tuple(q for c in product.forbidden_claims for q in _quoted(c)),
            never_say=tuple(config.never_say),
            sample_offer=product.sample_list_offer,
            previous_body=previous.body_text if previous else None,
            # A follow-up keeps the thread's subject, threaded or not.
            subject_fixed=thread_subject_of(inputs),
            recent=inputs.recent,
            min_words=self._body_words[0],
            max_words=self._body_words[1],
            subject_min=self._subject_words[0],
            subject_max=self._subject_words[1],
        )
        context_digest = hashlib.sha256(
            json.dumps(
                [dict(lead.recipient), fact.text if fact else None, persona],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        def usage() -> dict[str, Any]:
            tags.update(
                model=spend.model, calls=spend.calls, cost_micros=spend.cost_micros
            )
            return {
                "model": spend.model,
                "input_tokens": spend.input_tokens,
                "output_tokens": spend.output_tokens,
                "latency_ms": spend.latency_ms,
                "cost_micros": spend.cost_micros,
            }

        earlier = inputs.earlier or (
            ((None, previous.body_text),) if previous is not None else ()
        )

        def approved(why: str) -> tuple[Draft, Check] | None:
            return self._approved(product, persona, ctx, earlier, tags, why)

        angle = THIN_ANGLE
        if inputs.step_position > 1:
            # A follow-up is never AI-written: an approved email new to this person.
            chosen = approved("follow_up")
            if chosen is None:
                raise NoApprovedEmailLeft(
                    "every approved email was already written for this person"
                )
        elif fact is None:
            chosen = approved("thin")
            if chosen is None:
                tags["fallback_reason"] = ["thin_no_email"]
                return service._reference_outcome(
                    inputs, context_digest=context_digest, tags=tags, **common
                )
        elif not product.first_emails:
            chosen = approved("no_first_emails")
            if chosen is None:
                raise NoFirstEmail("no first_emails or thin_emails in the product data")
        else:
            from app.modules.personalization.first_email import (
                FillContext,
                name_conflict,
                person_words_of,
            )

            site_lines = [
                line for line in (research.text or "").split("\n") if line.strip()
            ]
            conflict = name_conflict(company, site_lines)
            if conflict:
                # The site is another firm of the group: never its facts for this lead.
                tags["name_conflict"] = conflict[:80]
                chosen = approved("company_name_mismatch")
            else:
                fill_ctx = FillContext(
                    company=company,
                    fact_type=fact.type,
                    source=fact.text,
                    evidence="\n".join(f.text for f in pack.facts),
                    roles=tuple(product.buyer_roles),
                    not_business=tuple(product.not_business_buyers),
                    person_words=person_words_of(product),
                    reach_fact=any(f.type == "REACH" for f in pack.facts),
                    own_industry=str(variables.get("company_industry") or ""),
                    city=str(variables.get("city") or "").strip(),
                    state=str(variables.get("state") or "").strip(),
                )
                try:
                    built = self._build_first(
                        service._model,
                        fill_ctx,
                        fact,
                        pack,
                        product,
                        inputs,
                        spend,
                        tags,
                    )
                except ModelTimeout:
                    tags["fallback_reason"] = ["model_timeout"]
                    return service._reference_outcome(
                        inputs,
                        context_digest=context_digest,
                        tags=tags,
                        **common,
                        **usage(),
                    )
                tags["blanks"] = built.blanks.as_tags()
                if built.dropped:
                    tags["dropped_blanks"] = list(built.dropped)
                if built.problems:
                    tags["rejected_codes"] = built.codes[:12]
                    chosen = approved("blanks_rejected")
                    if chosen is None:
                        tags["fallback_reason"] = built.codes[:12]
                        return service._reference_outcome(
                            inputs,
                            context_digest=context_digest,
                            tags=tags,
                            **common,
                            **usage(),
                        )
                else:
                    tags["template_key"] = built.template_key
                    angle = TEMPLATE_ANGLE
                    chosen = (
                        Draft(
                            fact.id,
                            ({"text": built.subject, "type": "template"},),
                            built.paragraphs,
                        ),
                        Check((), (), 100, built.subject, "template"),
                    )
            if chosen is None:
                tags["fallback_reason"] = ["no_approved_email"]
                return service._reference_outcome(
                    inputs,
                    context_digest=context_digest,
                    tags=tags,
                    **common,
                    **usage(),
                )

        draft, check = chosen
        wrote = angle == TEMPLATE_ANGLE
        tags.update(
            angle=angle,
            fact_type=fact.type if fact and wrote else None,
            subject_type=check.subject_type or None,
            words=len(" ".join(draft.paragraphs).split()),
            link=link_allowed,
            score=check.score,
            soft=list(check.soft),
            codes=list(check.codes)[:12],
        )
        tags.setdefault("rewrites", 0)
        spent = usage()
        link_line = (
            [f"{product.link_text} {product.signup_url}".strip()]
            if link_allowed and product.signup_url
            else []
        )
        # Code adds the sign-off last; templates and approved emails carry none.
        sign_off = sign_off_text(product)
        paragraphs = (greeting(first_name), *draft.paragraphs, *link_line, sign_off)
        body_text = "\n".join(paragraphs)
        output_digest = hashlib.sha256(
            f"{check.subject}\x00{body_text}".encode()
        ).hexdigest()
        if check.hard:
            tags["fallback_reason"] = list(check.codes)[:12]
            return service._reference_outcome(
                inputs,
                context_digest=context_digest,
                output_digest=output_digest,
                tags=tags,
                **common,
                **spent,
            )

        allowed = frozenset({product.signup_url} if link_line else set())
        # No preheader in v2: the inbox shows the email's first line.
        body = render_for_config(
            config, sanitize_email_html(assemble_body_html(paragraphs, allowed))
        )
        subject = check.subject
        facts_used = (
            (Fact(id=fact.id, source="WEBSITE", text=fact.text),)
            if fact and wrote
            else ()
        )
        from app.modules.personalization.service import AttemptOutcome

        return AttemptOutcome(
            kind="GENERATED",
            subject=subject,
            body_html=body,
            content_digest=compute_content_digest(
                subject, body, GENERATED_RENDERER_VERSION
            ),
            renderer_version=GENERATED_RENDERER_VERSION,
            failure_codes=(),
            facts_used=facts_used,
            angle=angle,
            context_digest=context_digest,
            output_digest=output_digest,
            prompt_version=ENGINE_V2_PROMPT_VERSION,
            tags=tags,
            **common,
            **spent,
        )

    def _build_first(
        self,
        model: Any,
        ctx: Any,
        fact: EvidenceFact,
        pack: Any,
        product: Any,
        inputs: GenerationInputs,
        spend: _Spend,
        tags: dict[str, Any],
    ) -> Any:
        """The blanks (a timeout retried once), checked and filled; at most one
        retry with the exact problems. Returns first_email.Built."""
        from app.modules.personalization.first_email import NO_BUYER, build

        def ask(fix: Mapping[str, Any] | None) -> Any:
            blanks = self._blanks(model, ctx, fact, pack, product, inputs, spend, fix)
            built = build(blanks, ctx, product.first_emails, inputs.recent)
            if self.trace is not None:
                self.trace.append(
                    {
                        "attempt": "retry" if fix else "first",
                        "blanks": blanks.as_tags(),
                        "template": built.template_key,
                        "subject": built.subject,
                        "body": "\n".join(built.paragraphs),
                        "problems": [f"{c}: {d}" for c, d in built.problems],
                        "dropped": list(built.dropped),
                        # The dry run's template examples reuse accepted blanks.
                        "ctx": None if built.problems else (built.blanks, ctx),
                    }
                )
            return built

        try:
            built = ask(None)
        except ModelTimeout:
            tags["timeouts"] = 1
            built = ask(None)  # a second timeout falls back
        tags["rewrites"] = 0
        # An empty buyer gets its retry too, unless the product is for consumers.
        consumers = NO_BUYER in built.codes and bool(built.blanks.for_consumers)
        if built.problems and inputs.allow_rewrite and not consumers:
            tags["rewrites"] = 1
            fix = {
                "blanks": built.blanks.as_tags(),
                "problems": [d for _, d in built.problems],
            }
            try:
                built = ask(fix)
            except ModelError as exc:
                tags["rewrite_error"] = exc.code
        return built

    def _blanks(
        self,
        model: Any,
        ctx: Any,
        fact: EvidenceFact,
        pack: Any,
        product: Any,
        inputs: GenerationInputs,
        spend: _Spend,
        fix: Mapping[str, Any] | None,
    ) -> Any:
        from app.modules.personalization.first_email import (
            FILL_SCHEMA,
            FILL_SYSTEM_PROMPT,
            parse_blanks,
            person_words_of,
        )

        # Fixed for the whole campaign: cached by the provider after the system prompt.
        campaign = {
            "buyer_roles": list(product.buyer_roles),
            "not_business_buyers": list(product.not_business_buyers),
            "person_words": list(person_words_of(product)),
        }
        prospect: dict[str, Any] = {
            "company": short_company(ctx.company),
            "industry": ctx.own_industry,
            "city": ctx.city,
            "state": ctx.state,
            "LEAD_FACT": {"type": fact.type, "text": fact.text},
            "OTHER_EVIDENCE": [f.text for f in pack.facts if f.id != fact.id],
        }
        if fix:
            prospect["FIX"] = fix
        completion = model._complete(
            messages=[
                {"role": "system", "content": FILL_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps({"CAMPAIGN": campaign}, ensure_ascii=False),
                },
                {
                    "role": "user",
                    "content": json.dumps({"PROSPECT": prospect}, ensure_ascii=False),
                },
            ],
            schema=FILL_SCHEMA,
            max_tokens=self._max_tokens,
            workspace_ref=str(inputs.workspace_id),
            model=self.writer_model,
        )
        spend.add("blanks", completion)
        return parse_blanks(completion.content)

    def _approved(
        self,
        product: Any,
        persona: str,
        ctx: CheckContext,
        earlier: Sequence[tuple[str | None, str]],
        tags: dict[str, Any],
        why: str,
    ) -> tuple[Draft, Check] | None:
        """No AI: an approved email new to this person (pick_approved), checked
        like before. `why`: thin, follow_up, no_first_emails,
        company_name_mismatch or blanks_rejected."""
        picked = pick_approved(product.thin_emails, persona, ctx, earlier)
        tags["rewrites"] = tags.get("rewrites", 0)
        if picked is None:
            tags["thin"] = "none"
            return None
        email, how = picked
        tags.update(
            thin="approved",
            approved_key=approved_key(email),
            approved_why=why,
            approved_persona=how,
        )
        draft = Draft(
            "",
            ({"text": tidy(email.subject), "type": "thin"},),
            _paragraphs(email.body.split("\n")),
        )
        check = check_draft(draft, ctx)
        if self.trace is not None:
            self.trace.append(
                {
                    "attempt": f"approved email ({why})",
                    "subject": check.subject,
                    "body": "\n".join(draft.paragraphs),
                    "problems": [f"{c}: {d}" for c, d in check.hard],
                }
            )
        return draft, check
