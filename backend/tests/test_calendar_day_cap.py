"""The mailbox daily cap counts per local calendar day (Stage 1c).

Runs the real reserve.lua through fakeredis with an explicit clock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import fakeredis
import pytest

from app.modules.rate_limit.limiter import RedisRateLimiter, calendar_day_bounds
from app.modules.rate_limit.schemas import (
    RateLimitDenied,
    RatePolicySpec,
    RateReservationRequest,
    RateScopeKind,
)

IST = "Asia/Kolkata"  # UTC+05:30, no DST


@pytest.fixture
def limiter() -> RedisRateLimiter:
    c = fakeredis.FakeStrictRedis(decode_responses=True)
    c.set("rl:generation", "1")
    c.set("rl:status", "READY")
    return RedisRateLimiter(client=c)


def _policy(kind: str, limit: int = 2, timezone: str = IST) -> RatePolicySpec:
    return RatePolicySpec(
        kind=RateScopeKind.MAILBOX,
        source_id="p1",
        scope_key="mb1",
        unit="MESSAGE",
        window_seconds=86_400,
        limit_value=limit,
        window_kind=kind,
        timezone=timezone,
    )


def _reserve(limiter: RedisRateLimiter, policy: RatePolicySpec, mid: str, at: datetime):
    return limiter.reserve(
        RateReservationRequest(message_id=mid, quantity=1, policies=(policy,)),
        expected_generation=1,
        now=at,
    )


def _ist(day: int, hour: int, minute: int = 0) -> datetime:
    # 2026-12-<day> hh:mm in IST, as UTC.
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC) - timedelta(hours=5, minutes=30)


def test_the_count_restarts_at_local_midnight(limiter: RedisRateLimiter) -> None:
    policy = _policy("CALENDAR_DAY")
    _reserve(limiter, policy, "a", _ist(16, 23, 50))
    _reserve(limiter, policy, "b", _ist(16, 23, 58))
    with pytest.raises(RateLimitDenied) as denied:
        _reserve(limiter, policy, "c", _ist(16, 23, 59))
    # Denied until local midnight, not for a rolling 24 hours.
    assert denied.value.denial.retry_after_seconds == pytest.approx(60, abs=1)

    _reserve(limiter, policy, "d", _ist(17, 0, 1))  # a new day: allowed


def test_a_rolling_window_would_still_refuse_after_midnight(limiter: RedisRateLimiter) -> None:
    policy = _policy("ROLLING")
    _reserve(limiter, policy, "a", _ist(16, 23, 50))
    _reserve(limiter, policy, "b", _ist(16, 23, 58))
    with pytest.raises(RateLimitDenied):
        _reserve(limiter, policy, "c", _ist(17, 0, 1))


def test_switching_from_rolling_keeps_what_was_sent_today(limiter: RedisRateLimiter) -> None:
    """Same Redis key and entries: no double quota on the switch day."""
    _reserve(limiter, _policy("ROLLING"), "a", _ist(16, 9, 0))
    _reserve(limiter, _policy("ROLLING"), "b", _ist(16, 10, 0))
    with pytest.raises(RateLimitDenied):
        _reserve(limiter, _policy("CALENDAR_DAY"), "c", _ist(16, 11, 0))


def test_yesterdays_sends_do_not_count_after_the_switch(limiter: RedisRateLimiter) -> None:
    _reserve(limiter, _policy("ROLLING"), "a", _ist(15, 22, 0))
    _reserve(limiter, _policy("ROLLING"), "b", _ist(15, 23, 0))
    _reserve(limiter, _policy("CALENDAR_DAY"), "c", _ist(16, 9, 0))


def test_calendar_day_bounds_follow_dst() -> None:
    # Europe/London moves the clock back on 2026-10-25: that day lasts 25 hours.
    start, end = calendar_day_bounds(datetime(2026, 10, 25, 12, tzinfo=UTC), "Europe/London")
    assert (end - start) == timedelta(hours=25)
    assert start == datetime(2026, 10, 24, 23, tzinfo=UTC)
