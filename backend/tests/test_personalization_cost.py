"""AI cost per call and the monthly budget level (E1a, cost.py). Pure."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.modules.personalization.cost import (
    budget_level,
    cost_micros,
    monthly_budget_rs,
    price_for,
)
from app.modules.templates.rendering import inject_preheader

PRICES = {
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4o": {"input": 2.5, "output": 10.0},
}


def test_cost_of_a_gpt_4o_mini_call_in_micro_rupees() -> None:
    # (100 x 0.15 + 80 x 0.60) / 1M USD x Rs 95
    assert cost_micros("gpt-4o-mini", 100, 80) == 5985
    assert cost_micros("gpt-4o-mini-2024-07-18", 100, 80) == 5985
    assert cost_micros("gpt-4o-mini", 0, 0) == 0


def test_longest_prefix_wins_and_unknown_models_cost_the_most() -> None:
    assert price_for(PRICES, "gpt-4o-mini-2024-07-18") == PRICES["gpt-4o-mini"]
    assert price_for(PRICES, "gpt-4o-2024-08-06") == PRICES["gpt-4o"]
    assert price_for(PRICES, "some-other-model") == PRICES["gpt-4o"]
    assert price_for(PRICES, None) == PRICES["gpt-4o"]


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@db/postgres")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def test_an_unpriced_model_starts_and_is_costed_at_the_dearest_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(
        monkeypatch, PERSONALIZATION_ENABLED="true", PERSONALIZATION_MODEL="other-model"
    )
    assert price_for(s.personalization_prices_usd_per_mtok, "other-model") == {
        "input": 0.15,
        "output": 0.60,
    }


def test_settings_refuse_a_price_without_both_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValidationError, match="needs input"):
        _settings(
            monkeypatch, PERSONALIZATION_PRICES_USD_PER_MTOK='{"m": {"input": 1}}'
        )


def test_default_settings_are_the_confirmed_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(monkeypatch)
    assert s.personalization_prices_usd_per_mtok["gpt-4o-mini"] == {
        "input": 0.15,
        "output": 0.60,
    }
    assert s.personalization_usd_inr == 95.0
    assert s.personalization_monthly_budget_rs == 100.0
    assert s.personalization_budget_warn_share == 0.8


@pytest.mark.parametrize(
    ("spent_rs", "level"),
    [
        (0, "OK"),
        (79.99, "OK"),
        (80, "WARN"),
        (99.99, "WARN"),
        (100, "OVER"),
        (250, "OVER"),
    ],
)
def test_budget_level(spent_rs: float, level: str) -> None:
    assert budget_level(round(spent_rs * 1_000_000), 100.0, 0.8) == level


@pytest.mark.parametrize(
    ("defaults", "expected"),
    [
        ({}, 100.0),
        (None, 100.0),
        ({"email_engine": {"monthly_budget_rs": 250}}, 250.0),
        ({"email_engine": {"monthly_budget_rs": 0}}, 100.0),
        ({"email_engine": {"monthly_budget_rs": -5}}, 100.0),
        ({"email_engine": {"monthly_budget_rs": "500"}}, 100.0),
        ({"email_engine": {"monthly_budget_rs": True}}, 100.0),
        ({"email_engine": "x"}, 100.0),
    ],
)
def test_workspace_budget_falls_back_to_the_setting(defaults, expected) -> None:
    assert monthly_budget_rs(defaults, 100.0) == expected


def test_preheader_has_no_filler_padding() -> None:
    out = inject_preheader("<p>Hi</p>", "Short preview")
    assert "&zwnj;" not in out and "&nbsp;" not in out and "‌" not in out
    assert out.endswith(">Short preview</div><p>Hi</p>")
    assert inject_preheader("<p>Hi</p>", "") == "<p>Hi</p>"
