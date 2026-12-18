"""Evidence pack (E1b, spec step 0): the few website facts worth writing from,
picked by code, never by a model.

Website text is untrusted data: invisible characters are stripped, instruction-like
lines are dropped (`looks_like_injection`, checked again after stripping so a
zero-width character cannot hide "ignore ..."), every fact is capped at 240
characters, and only the best few reach the writer. A site that does not look like
the person's company gives no facts. Nothing product-specific lives here.

Used by engine v2 (E2, per-workspace switch) and the dry-run harness.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from app.modules.personalization.research.egress import (
    FetchBlocked,
    FetchFailed,
    validate_url,
)
from app.modules.personalization.research.website import (
    MAX_SNIPPET_CHARS,
    extract_blocks,
    looks_like_injection,
)

MAX_FACTS = 5
MAX_EXTRA_PAGES = 3

# Zero-width, soft hyphen, bidi controls and BOM: invisible text that can hide or
# reorder words.
_INVISIBLE_RE = re.compile("[­​-‏‪-‮⁠-⁤⁦-⁩﻿]")
_PAGE_HINT_RE = re.compile(
    r"(^|/)(about|about-us|company|who-we-are|our-story|products?|solutions|services|"
    r"industries|markets|news|press|media|careers|jobs)(/|$|\.|-)",
    re.IGNORECASE,
)
_BOILERPLATE_RE = re.compile(
    r"cookie|privacy|copyright|all rights reserved|log ?in|sign ?in|subscribe|"
    r"terms of use|©",
    re.IGNORECASE,
)
_FLUFF_RE = re.compile(
    r"\b(leading|world[- ]class|best|top|quality|excellence|innovative|commit\w*|"
    r"customer satisfaction|trusted partner|premier|one[- ]stop|cutting[- ]edge|"
    r"state[- ]of[- ]the[- ]art|passion\w*|dedicated)\b",
    re.IGNORECASE,
)
# (type, what a salesperson uses it for, weight, pattern), most useful first.
_TYPES: tuple[tuple[str, str, int, re.Pattern[str]], ...] = (
    (
        "GROWTH",
        "change now: hiring, expansion, a new unit or range",
        4,
        # Only a change: never "certified", ISO or awards (a claim, not growth).
        re.compile(
            r"hiring|careers|openings|expan\w*|"
            r"new (plant|facility|office|branch|unit|range|product line|series)|"
            r"launch\w*|inaugurat\w*",
            re.IGNORECASE,
        ),
    ),
    (
        "REACH",
        "where and how they sell",
        3,
        re.compile(
            r"export\w*|countries|dealers?|distributors?|branches|pan[- ]india|"
            r"offices in|network of|across \d+|states",
            re.IGNORECASE,
        ),
    ),
    (
        "CUSTOMERS",
        "who they sell to",
        3,
        re.compile(
            r"customers|clients|serv(e|es|ing)\b|industries|sectors|trusted by|"
            r"used by|\boems?\b|"
            r"for [\w ,&-]{0,40}(companies|makers|brands|firms|manufacturers|plants)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "SIZE",
        "size and track record",
        2,
        re.compile(
            r"since \d{4}|established|founded|"
            r"\d+\+? ?(years|employees|staff|people|specialists|engineers|experts)|"
            r"turnover|crore|capacity|sq\.? ?ft|plants?\b|fleet",
            re.IGNORECASE,
        ),
    ),
    (
        "OFFERING",
        "what they sell",
        2,
        re.compile(
            r"manufactur\w*|\bmakes?\b|\bbuilds?\b|produc\w*|suppl(y|ies|ier)\w*|provid\w*|offer\w*|"
            r"solutions|services|range of|design\w*|develop\w*|machines|software|"
            r"equipment|parts|components|available",
            re.IGNORECASE,
        ),
    ),
)
# A postal address: a PIN code or two address words. An address alone says
# nothing a salesperson can use, so it is never a fact (and never REACH).
_PIN_RE = re.compile(r"\b\d{3}\s?\d{3}\b")
_ADDRESS_RE = re.compile(
    r"\b(plot|road|rd|street|lane|marg|nagar|sector|phase|floor|gidc|midc|estate|"
    r"industrial area|opp|near|behind|survey no|shed no|tel|phone|e-?mail)\b",
    re.IGNORECASE,
)
# Capitalised words that name no product, place or customer (generic headings).
_GENERIC_CAPS = frozenset(
    "technical support team solutions quality services service products product "
    "engineering customer customers client clients innovation excellence company "
    "industries industry systems our we you your the and india indian expert "
    "experts expertise professional certified trained about home contact welcome "
    "mission vision values why us".split()
)
# A specific customer type: a qualifying word before a buyer noun ("tractor
# makers", "pharma companies", "OEMs"); never only "customers" or "businesses".
_CUSTOMER_TYPE_RE = re.compile(
    r"\b([a-z][a-z-]{2,})\s+(makers|manufacturers|companies|firms|brands|plants|"
    r"mills|units|industr(?:y|ies)|sectors?|builders|contractors|hospitals|"
    r"retailers|dealers|distributors|exporters|shops|oems?)\b|\boems?\b",
    re.IGNORECASE,
)
_VAGUE_QUALIFIERS = frozenset(
    "all many various other different leading top our your their its small large "
    "big major global local new existing potential the and of for to with".split()
)
# A named product line: a make/supply verb and an object that is not generic
# ("makes tractors and railway parts", not "provides quality solutions").
_PRODUCT_RE = re.compile(
    r"\b(?:makes?|manufactur(?:es?|ing)|produc(?:es?|ing)|builds?|suppl(?:y|ies)|"
    r"exports?|launch(?:es|ing)?|designs?(?: and builds?)?)\s+"
    r"((?:[\w-]+[\s,]+){0,3}[\w-]+)",
    re.IGNORECASE,
)
_GENERIC_OBJECT = frozenset(
    "solutions solution services service products product systems system quality "
    "range wide variety innovative customized custom best high premium world class "
    "ideas idea reality value values all kinds of and a an the to for in with our "
    "your their it them everything certified trained technical support team help "
    "helps transform development expertise experience excellence".split()
)
# A maker noun and its product: "manufacturer and exporter of Carbide Tipped
# tools", "Glue Dispensing Machine Manufacturer" (e2-8: real lines were dropped).
_MAKER_OF_RE = re.compile(
    r"\b(?:manufacturers?|exporters?|suppliers?|makers?)(?:\s+and\s+\w+)?\s+of\s+"
    r"((?:[\w-]+[\s,&]+){0,3}[\w-]+)",
    re.IGNORECASE,
)
_NAMED_MAKER_RE = re.compile(
    r"((?:[A-Z][\w-]*[\s,]+){0,3}[A-Z][\w-]*)\s+(?:Manufacturers?|Exporters?|"
    r"Suppliers?|Makers?)\b"
)
_SENTENCE_START_RE = re.compile(r"(?:^|[.!?:;]\s+)([A-Za-z][\w&-]*)")


def names_product(text: str) -> bool:
    """The line says what the company makes, supplies or services (the OFFERING
    words): a type-4 email needs this, a team size alone is not enough (e2-8)."""
    return bool(_TYPES[-1][3].search(text))


def is_address(text: str) -> bool:
    return bool(_PIN_RE.search(text)) or len(_ADDRESS_RE.findall(text)) >= 2


def is_concrete(text: str, company: str = "") -> bool:
    """A lead fact needs something concrete: a number, a named product or place
    (a make/supply verb with a non-generic object; a capitalised word that is
    not a sentence's first word, a Title Case heading, a generic word or the
    company's own name), or a specific customer type. Marketing lines have
    none of these."""
    if re.search(r"\d", text):
        return True
    for m in _CUSTOMER_TYPE_RE.finditer(text):
        if (
            m.group(1) is None
            or m.group(1).lower() not in _VAGUE_QUALIFIERS | _GENERIC_CAPS
        ):
            return True
    for m in _PRODUCT_RE.finditer(text):
        # A capitalised verb only starts a sentence ("Design" in a name is no verb).
        if (
            m.group(0)[0].isupper()
            and m.start()
            and not re.search(r"[.!?:;]\s*$", text[: m.start()])
        ):
            continue
        if set(re.findall(r"[a-z-]+", m.group(1).lower())) - _GENERIC_OBJECT:
            return True
    for m in (*_MAKER_OF_RE.finditer(text), *_NAMED_MAKER_RE.finditer(text)):
        named = set(re.findall(r"[a-z-]+", m.group(1).lower()))
        if {
            w
            for w in named - _GENERIC_OBJECT - _VAGUE_QUALIFIERS
            if not _FLUFF_RE.search(w)
        }:
            return True
    words = re.findall(r"[A-Za-z][\w&-]*", text)
    long_words = [w for w in words if len(w) > 3]
    if long_words and sum(w[0].isupper() for w in long_words) / len(long_words) >= 0.6:
        return False  # a Title Case heading: its capitals prove nothing
    firsts = {m.group(1) for m in _SENTENCE_START_RE.finditer(text)}
    own = set(re.findall(r"[a-z0-9]+", company.lower()))
    return any(
        w[0].isupper()
        and w not in firsts
        and w.lower() not in _GENERIC_CAPS
        and w.lower() not in own
        for w in words
    )


# Words that say nothing about which firm a name or domain is (legal forms and the
# like; not a product list).
_NAME_FILLER = frozenset(
    "the and of pvt private ltd limited llp inc co company corp corporation india "
    "group industries international enterprises solutions technologies technology "
    "systems services global".split()
)
_DOMAIN_SUFFIXES = frozenset("com in co net org biz info io ai".split())


@dataclass(frozen=True)
class EvidenceFact:
    id: str
    text: str
    type: str
    source_url: str
    fetched_at: str
    commercial_use: str
    score: int = 0


@dataclass(frozen=True)
class EvidencePack:
    level: str  # RICH (2+ facts) | BASIC (1) | THIN (0)
    site_match: str  # MATCH | MISMATCH | UNKNOWN
    facts: tuple[EvidenceFact, ...]
    dropped: dict[str, int] = field(default_factory=dict)


def clean_text(text: str) -> str | None:
    """One website line made safe to show a model: invisible characters gone,
    whitespace collapsed, at most 240 characters; None if instruction-like."""
    text = _INVISIBLE_RE.sub("", text)
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text or looks_like_injection(text):
        return None
    if len(text) > MAX_SNIPPET_CHARS:
        text = text[:MAX_SNIPPET_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return text


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _NAME_FILLER]


def _domain_root(url: str) -> str:
    labels = (urlsplit(url).hostname or "").lower().removeprefix("www.").split(".")
    while len(labels) > 1 and labels[-1] in _DOMAIN_SUFFIXES:
        labels.pop()
    return labels[-1] if labels and labels[0] else ""


def site_match(company: str, site_url: str, head_text: str) -> str:
    """Does this website look like the person's company? MATCH when a distinctive
    word of the name is in the domain or the page's title/first lines, or the
    domain root is inside the name; MISMATCH otherwise; UNKNOWN with nothing to
    compare."""
    words = [w for w in _words(company) if len(w) >= 3]
    root = _domain_root(site_url)
    if not words or not root:
        return "UNKNOWN"
    squashed = "".join(_words(company))
    head = set(_words(head_text))
    if any(w in root for w in words) or (len(root) >= 4 and root in squashed):
        return "MATCH"
    if any(w in head for w in words):
        return "MATCH"
    # The name's initials: "IDSPL" for Ideas Design Solutions (Pvt Ltd).
    initials = "".join(w[0] for w in re.findall(r"[a-z0-9]+", company.lower()))
    if len(initials) >= 3 and any(w.startswith(initials) for w in (*head, root)):
        return "MATCH"
    return "MISMATCH"


def score_line(text: str, company: str = "") -> tuple[str, str, int] | None:
    """(type, commercial use, score) of a cleaned line; None if it says nothing a
    salesperson could use (boilerplate, an address, no type, nothing concrete,
    or fluff with nothing concrete)."""
    if _BOILERPLATE_RE.search(text) or is_address(text):
        return None
    if not is_concrete(text, company):
        return None
    # The line's most useful type (the highest weight among those it matches).
    match = next(((k, u, w) for k, u, w, p in _TYPES if p.search(text)), None)
    if match is None:
        return None
    kind, use, weight = match
    score = weight + (2 if re.search(r"\d", text) else 0)
    score -= 2 * len(_FLUFF_RE.findall(text))
    # A concrete line with praise in it ranks last but is kept (e2-8: "dedicated"
    # dropped Cranedge's only product line).
    return kind, use, max(score, 1)


def extra_page_urls(
    base_url: str, links: Sequence[str], limit: int = MAX_EXTRA_PAGES
) -> list[str]:
    """Same-site pages worth reading (about, products, industries, news, careers),
    in link order, at most `limit`."""
    base_host = (urlsplit(base_url).hostname or "").lower().removeprefix("www.")
    found: list[str] = []
    for href in links:
        absolute = urljoin(base_url, href)
        try:
            validate_url(absolute)
        except (ValueError, FetchBlocked):
            continue
        parts = urlsplit(absolute)
        host = (parts.hostname or "").lower()
        url = f"https://{host}{parts.path}"
        if host.removeprefix("www.") != base_host or url in found or url == base_url:
            continue
        if _PAGE_HINT_RE.search(parts.path or ""):
            found.append(url)
        if len(found) >= limit:
            break
    return found


def fetch_pages(fetch: Callable[[str], object], url: str) -> list[tuple[str, str]]:
    """(url, html) of the home page and up to three hinted pages, through the
    SafeFetcher (`fetch` = SafeFetcher.fetch). A page that fails is skipped."""

    def get(target: str) -> tuple[str, str] | None:
        try:
            response = fetch(target)
        except (FetchBlocked, FetchFailed):
            return None
        if getattr(response, "status_code", 0) != 200:
            return None
        body = getattr(response, "body", b"")
        final = getattr(response, "final_url", target)
        return final, body.decode("utf-8", errors="replace")

    home = get(url)
    if home is None:
        return []
    pages = [home]
    _, links = extract_blocks(home[1])
    for extra in extra_page_urls(home[0], links):
        page = get(extra)
        if page is not None:
            pages.append(page)
    return pages


def build_pack(
    company: str, pages: Sequence[tuple[str, str]], fetched_at: str
) -> EvidencePack:
    """The best few facts of a company's pages, rated RICH / BASIC / THIN."""
    if not pages:
        return pack_from_lines(company, "", [], fetched_at)
    lines: list[tuple[str, str]] = []
    for url, html in pages:
        blocks, _ = extract_blocks(html)
        lines.extend((url, block) for block in blocks)
    return pack_from_lines(company, pages[0][0], lines, fetched_at)


def pack_from_research(company: str, research: object, fetched_at: str) -> EvidencePack:
    """The pack from live cached research (ResearchOutcome: home + about page
    text, one block per line). Shortcut: the extra hinted pages fetch_pages reads
    are not fetched live; add them to WebsiteResearchSource if packs stay thin."""
    text = getattr(research, "text", "") or ""
    url = getattr(research, "source_url", None) or ""
    if getattr(research, "status", "") != "OK" or not text or not url:
        return pack_from_lines(company, "", [], fetched_at)
    lines = [(url, line) for line in text.split("\n") if line.strip()]
    return pack_from_lines(company, url, lines, fetched_at)


def pack_from_lines(
    company: str,
    site_url: str,
    lines: Sequence[tuple[str, str]],
    fetched_at: str,
) -> EvidencePack:
    """(source url, text block) lines of a site -> the best few facts."""
    dropped = {"injection": 0, "not_useful": 0, "duplicate": 0}
    if not site_url:
        return EvidencePack("THIN", "UNKNOWN", (), dropped)
    # The site's title / description / first line name the firm it belongs to.
    head = " ".join(b for _, b in lines[:3])
    match = site_match(company, site_url, head)
    if match == "MISMATCH":
        return EvidencePack("THIN", match, (), dropped)

    candidates: list[tuple[int, int, EvidenceFact]] = []
    seen: set[str] = set()
    for order, (url, raw) in enumerate(lines):
        text = clean_text(raw)
        if text is None:
            dropped["injection"] += 1
            continue
        if text.lower() in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(text.lower())
        rated = score_line(text, company)
        if rated is None:
            dropped["not_useful"] += 1
            continue
        kind, use, score = rated
        fact = EvidenceFact("", text, kind, url, fetched_at, use, score)
        candidates.append((-score, order, fact))
    best = [c[2] for c in sorted(candidates)[:MAX_FACTS]]
    facts = tuple(
        EvidenceFact(
            f"E{i}",
            f.text,
            f.type,
            f.source_url,
            f.fetched_at,
            f.commercial_use,
            f.score,
        )
        for i, f in enumerate(best, 1)
    )
    level = "RICH" if len(facts) >= 2 else "BASIC" if facts else "THIN"
    return EvidencePack(level, match, facts, dropped)
