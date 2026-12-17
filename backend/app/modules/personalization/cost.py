"""What each model call costs, and where a workspace stands against its monthly AI
budget (E1a). Pure: prices, rate and budget come from settings and the workspace's
`defaults`; nothing here reads the database.

cost_micros is micro-rupees (1 Rs = 1,000,000), the unit of
message_generation_attempts.cost_micros and personalization_usage_daily.cost_micros.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

from app.core.config import get_settings

logger = logging.getLogger(__name__)

BudgetLevel = Literal["OK", "WARN", "OVER"]
EngineVersion = Literal["v1", "v2"]
MICROS_PER_RUPEE = 1_000_000


def price_for(
    prices: Mapping[str, Mapping[str, float]], model: str | None
) -> Mapping[str, float]:
    """The price of a model id: exact, else its longest priced prefix
    (gpt-4o-mini-2024-07-18 -> gpt-4o-mini). Unknown: the dearest price in the
    table, so a cost is never under-counted (settings refuse an unpriced
    configured model, so this is only a provider returning another id)."""
    name = (model or "").strip()
    matches = [key for key in prices if name.startswith(key)]
    if matches:
        return prices[max(matches, key=len)]
    logger.warning(
        "No price for model; counting the dearest", extra={"model": name[:64]}
    )
    return max(prices.values(), key=lambda p: p["input"] + p["output"])


def cost_micros(model: str | None, input_tokens: int, output_tokens: int) -> int:
    """Micro-rupees of one call. Cached input is counted at the full price
    (shortcut: slightly over-counts; read usage.prompt_tokens_details if it matters)."""
    if input_tokens <= 0 and output_tokens <= 0:
        return 0
    settings = get_settings()
    price = price_for(settings.personalization_prices_usd_per_mtok, model)
    usd = (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000
    return round(usd * settings.personalization_usd_inr * MICROS_PER_RUPEE)


def monthly_budget_rs(defaults: Mapping[str, Any] | None, default_rs: float) -> float:
    """workspaces.defaults.email_engine.monthly_budget_rs when it is a positive
    number, else the setting. A broken value never removes the limit."""
    engine = (defaults or {}).get("email_engine")
    value = engine.get("monthly_budget_rs") if isinstance(engine, Mapping) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return default_rs


def engine_version(defaults: Mapping[str, Any] | None) -> EngineVersion:
    """workspaces.defaults.email_engine.version; anything but "v2" is v1."""
    engine = (defaults or {}).get("email_engine")
    value = engine.get("version") if isinstance(engine, Mapping) else None
    return "v2" if value == "v2" else "v1"


def validate_email_engine(section: Any) -> dict[str, Any]:
    """The `email_engine` object before it is saved to workspaces.defaults: only
    version (v1 | v2) and monthly_budget_rs (a positive number). Raises a 422."""
    from app.core.errors import AppError

    def bad(message: str) -> AppError:
        return AppError("validation_error", message, status_code=422)

    if not isinstance(section, dict):
        raise bad("email_engine must be an object")
    unknown = sorted(set(section) - {"version", "monthly_budget_rs"})
    if unknown:
        raise bad(f"Unknown email_engine field(s): {', '.join(unknown)}")
    clean: dict[str, Any] = {}
    if "version" in section:
        if section["version"] not in ("v1", "v2"):
            raise bad("email_engine.version must be v1 or v2")
        clean["version"] = section["version"]
    if "monthly_budget_rs" in section:
        value = section["monthly_budget_rs"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise bad("email_engine.monthly_budget_rs must be a positive number")
        clean["monthly_budget_rs"] = value
    return clean


def budget_level(spent_micros: int, budget_rs: float, warn_share: float) -> BudgetLevel:
    """OK below warn_share of the budget, WARN from there, OVER at or above it."""
    budget = budget_rs * MICROS_PER_RUPEE
    if spent_micros >= budget:
        return "OVER"
    if spent_micros >= budget * warn_share:
        return "WARN"
    return "OK"


def rupees(micros: int) -> str:
    return f"Rs {micros / MICROS_PER_RUPEE:.2f}"
