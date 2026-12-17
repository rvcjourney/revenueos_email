"""Personas for engine v2 (E2): who the buyer is (from the job title, by code),
what usually worries that kind of buyer (generic text, no product), and the
cache that keeps the THIN-evidence variants written once per campaign and persona.

The variants are cached through a small store port; the worker's store keeps
them in personalization_research_cache (source 'PLAYBOOK', migration 0052),
scoped to the workspace like every cache row.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from app.modules.personalization.version import ENGINE_V2_PROMPT_VERSION

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 30 * 24 * 3600

# First match wins: specific functions before the generic "director"/"owner".
_PERSONA_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "country_head",
        re.compile(
            r"country (head|manager|director)|head of india|"
            r"india (head|business head)",
            re.I,
        ),
    ),
    ("marketing", re.compile(r"marketing|\bcmo\b|\bbrand\b|growth|demand gen", re.I)),
    (
        "territory",
        re.compile(
            r"territory|\barea\b|zonal|\bzone\b|regional|branch "
            r"manager|\bregion\b",
            re.I,
        ),
    ),
    (
        "sales_head",
        re.compile(
            r"(head|vp|vice president|chief|director|\bgm\b|general "
            r"manager|\bavp\b|president).{0,30}(sales|revenue|"
            r"commercial)|(sales|revenue|commercial).{0,20}(head|"
            r"director|\bvp\b)|\bcso\b|\bcro\b|national sales",
            re.I,
        ),
    ),
    (
        "bd",
        re.compile(
            r"business development|\bbd\b|\bbdm\b|\bbde\b|key account|"
            r"account (manager|executive)|sales (manager|executive|engineer|"
            r"officer|lead)|inside sales|pre-?sales",
            re.I,
        ),
    ),
    (
        "owner",
        re.compile(
            r"owner|founder|proprietor|managing director|\bmd\b|\bceo\b|"
            r"chairman|\bpartner\b|president|director|\bcoo\b",
            re.I,
        ),
    ),
)

# What usually worries each kind of buyer: generic sales knowledge, worded as a
# tendency, never a product fact. It goes into the writer prompt as data.
PERSONA_PAIN: dict[str, str] = {
    "owner": "New customers come from referrals and exhibitions, so some months "
    "are full and some are quiet; the owner cannot decide when the next big "
    "customer comes.",
    "sales_head": "The team's pipeline depends on finding the right companies and "
    "the person who decides there; reps lose selling time on research.",
    "bd": "This month's new accounts depend on reaching the right person at the "
    "right company before a competitor does.",
    "territory": "One region's numbers: buyers in the area who still buy from "
    "someone else and have never been called.",
    "marketing": "Knowing which buyers to target before money is spent on a "
    "campaign, and handing sales leads they can actually reach.",
    "country_head": "Coverage of the country: states and cities where the company "
    "is not yet known, and how to enter them without guesswork.",
    "other": "Finding the next customers like the ones the company already has.",
}


def persona_of(title: str | None) -> str:
    text = (title or "").strip()
    return next((name for name, rule in _PERSONA_RULES if rule.search(text)), "other")


class PlaybookStore(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...

    def put(self, key: str, persona: str, value: Mapping[str, Any]) -> None: ...


class MemoryPlaybookStore:
    """Tests and the dry run."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self.rows.get(key)

    def put(self, key: str, persona: str, value: Mapping[str, Any]) -> None:
        self.rows[key] = dict(value)


class DbPlaybookStore:
    """The worker's store: personalization_research_cache rows with source
    'PLAYBOOK' (one short transaction each, best effort like research: a cache
    failure only means the variants are written again)."""

    SOURCE = "PLAYBOOK"

    def __init__(self, db: Any, workspace_id: UUID) -> None:
        self._db = db
        self._workspace_id = workspace_id

    def get(self, key: str) -> dict[str, Any] | None:
        try:
            with self._db.transaction() as repo:
                row = repo.get_cache(
                    workspace_id=self._workspace_id, source=self.SOURCE, url_hash=key
                )
            value = json.loads(row["extracted_text"]) if row else None
        except Exception:
            logger.warning("Could not read cached variants")
            return None
        return value if isinstance(value, dict) else None

    def put(self, key: str, persona: str, value: Mapping[str, Any]) -> None:
        text = json.dumps(dict(value), ensure_ascii=False)
        try:
            with self._db.transaction() as repo:
                repo.upsert_cache(
                    workspace_id=self._workspace_id,
                    source=self.SOURCE,
                    url_hash=key,
                    normalized_url=f"playbook:{persona}",
                    status="OK",
                    extracted_text=text[:16000],
                    content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    http_status=None,
                    ttl_seconds=CACHE_TTL_SECONDS,
                )
        except Exception:
            logger.warning("Could not cache variants")


def variants_key(
    *,
    campaign_id: UUID | None,
    persona: str,
    product: Mapping[str, Any],
    objective: Mapping[str, Any],
    model: str,
    link_allowed: bool,
) -> str:
    """One set of THIN variants per campaign, persona and link rule; new product
    data, objective, prompt version or model make a new one."""
    payload = json.dumps(
        {
            "campaign": str(campaign_id) if campaign_id else None,
            "persona": persona,
            "product": dict(product),
            "objective": dict(objective),
            "version": ENGINE_V2_PROMPT_VERSION,
            "model": model,
            "link": link_allowed,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
