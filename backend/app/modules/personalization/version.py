"""Versions that are part of a campaign's frozen identity.

Kept in a tiny dependency-free module so the campaign digest code can import
them without importing the personalization pipeline.
"""

from __future__ import annotations

# Bump when the prompt, output schema or validation policy changes in a way that
# should invalidate earlier sample approvals and be recorded on each generation.
PROMPT_VERSION = "hp-2"
# The v2 engine (E2b: one code-picked fact and angle, short writer, hard/soft
# checks, style examples; E2c: their_buyers, a code-added link line, approved
# THIN emails instead of AI variants; E2d: speaker, search shape, thread
# subject, several THIN emails per persona; E2e: approved follow-ups, concrete
# lead facts, no preheader; E2-6: email 1 is an approved template whose blanks
# alone the AI writes, checked by code; E2-7: buyers are a company type and
# match buyer, template order by valid customer counts; e2-8: an inferred buyer
# from the product, a type-4 fact names the product, optional blanks never
# reject, a state is no city). A campaign
# runs it only when its stored objective says `"engine": "v2"`, so the version
# is part of that campaign's approval digest and v1 approvals stay as they are.
ENGINE_V2_PROMPT_VERSION = "e2-8"


def prompt_version_for(config: object) -> str:
    """The prompt version a stored objective (canonical dict) generates with."""
    engine = config.get("engine") if isinstance(config, dict) else None
    return ENGINE_V2_PROMPT_VERSION if engine == "v2" else PROMPT_VERSION


# messages.renderer_version for content written by the model. Standard
# mail-merge content (and the thin-context reference fallback) stays 1.
GENERATED_RENDERER_VERSION = 2
STANDARD_RENDERER_VERSION = 1

CAMPAIGN_TYPE_STANDARD = "STANDARD"
CAMPAIGN_TYPE_HYPER = "HYPER_PERSONALIZED"
