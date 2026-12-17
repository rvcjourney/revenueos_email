"""Personas for engine v2 (E2): who the buyer is (from the job title, by code)
and what usually worries that kind of buyer (generic text, no product). THIN
evidence sends the project's approved email for the persona (E2c)."""

from __future__ import annotations

import re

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
