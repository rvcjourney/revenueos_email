"""Daily allocator: give each waiting campaign email of one mailbox a send time
today, across all of the mailbox's campaigns.

Rules (SCHEDULER.md, "Daily allocator"):
- the day's number is the mailbox's daily cap, lowered a little at random each
  day (never raised), minus what the mailbox already used or has allocated today;
- the slots are spread over what is left of today's sending window with uneven,
  human-like gaps and a few quiet periods, never closer than the mailbox spacing;
- nothing is squeezed: a slot that does not fit is not made, and the email waits
  for the next working day;
- due follow-ups go first, then first emails, taking turns between campaigns;
- two emails in a row never go to the same company (recipient domain);
- allocation only appends after the last allocated slot, so a pass never moves
  a time it already gave out.

Everything here is pure: no database, no clock.
"""

from __future__ import annotations

import math
import random
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from app.modules.campaigns.scheduling import WindowCalendar

if TYPE_CHECKING:
    from app.core.config import Settings


@dataclass(frozen=True)
class AllocatorParams:
    daily_variation: float
    min_avg_gap_seconds: int
    late_start_cutoff_minutes: int
    gap_spread: float
    quiet_periods_max: int
    quiet_min_minutes: int
    quiet_max_minutes: int

    @classmethod
    def from_settings(cls, settings: Settings) -> AllocatorParams:
        return cls(
            daily_variation=settings.allocator_daily_variation,
            min_avg_gap_seconds=settings.allocator_min_avg_gap_seconds,
            late_start_cutoff_minutes=settings.allocator_late_start_cutoff_minutes,
            gap_spread=settings.allocator_gap_spread,
            quiet_periods_max=settings.allocator_quiet_periods_max,
            quiet_min_minutes=settings.allocator_quiet_min_minutes,
            quiet_max_minutes=settings.allocator_quiet_max_minutes,
        )


@dataclass(frozen=True)
class Candidate:
    id: UUID
    campaign_id: UUID
    due_at: datetime
    follow_up: bool
    domain: str | None
    # The campaign's sending window today, in UTC.
    window: tuple[datetime, datetime]


@dataclass(frozen=True)
class MailboxDay:
    mailbox_id: UUID
    local_date: date
    now: datetime
    daily_cap: int
    min_spacing_seconds: int
    used_today: int  # attempts started today: anything that reached the limiter
    pending_today: int  # allocated today and not yet sent
    last_allocated_at: datetime | None = None
    last_domain: str | None = None


def local_day(now: datetime, timezone: str) -> tuple[date, datetime, datetime]:
    """(local date, local midnight, next local midnight) in the mailbox timezone,
    the same day the send-time limiter counts (rate_limit.limiter.calendar_day_bounds)."""
    tz = ZoneInfo(timezone)
    local_date = now.astimezone(tz).date()
    start = datetime.combine(local_date, time(0), tz)
    end = datetime.combine(local_date + timedelta(days=1), time(0), tz)
    return local_date, start, end


def window_today(
    now: datetime,
    day_end: datetime,
    *,
    timezone: str,
    weekday_set: int,
    window_start_local: time,
    window_end_local: time,
) -> tuple[datetime, datetime] | None:
    """The campaign's window that is still open now and starts before the
    mailbox's day ends; None on a day the campaign does not send."""
    calendar = WindowCalendar(
        now,
        timezone=timezone,
        weekday_set=weekday_set,
        window_start_local=window_start_local,
        window_end_local=window_end_local,
    )
    start, end = calendar.window(0)
    if start >= day_end or end <= now:
        return None
    return start, min(end, day_end)


def daily_target(cap: int, variation: float, mailbox_id: UUID, local_date: date) -> int:
    """Today's number for the mailbox: the cap lowered by up to `variation`,
    the same all day (seeded by mailbox and date). Never above the cap."""
    if cap <= 0:
        return 0
    u = random.Random(f"{mailbox_id}:{local_date}:target").random()
    return max(1, min(cap, math.floor(cap * (1 - variation * u))))


def slot_times(
    start: datetime,
    end: datetime,
    count: int,
    *,
    min_spacing_seconds: int,
    params: AllocatorParams,
    rng: random.Random,
) -> list[datetime]:
    """`count` times in [start, end): every gap at least the spacing, the rest of
    the time shared out unevenly (log-normal weights) plus a few quiet periods.
    Returns fewer when they cannot fit without squeezing."""
    total = (end - start).total_seconds()
    spacing = max(0, min_spacing_seconds)
    while count > 0 and total - (count - 1) * spacing <= 0:
        count -= 1
    if count <= 0:
        return []
    # count+1 shares: before the first slot, between slots, after the last.
    weights = [rng.lognormvariate(0, params.gap_spread) for _ in range(count + 1)]
    weights[0] *= rng.uniform(0.1, 0.6)  # start the day without a long silence
    gaps_inside = count - 1
    quiet: dict[int, float] = {}
    if gaps_inside > 0 and params.quiet_periods_max > 0:
        free = total - (count - 1) * spacing
        for _ in range(rng.randint(0, params.quiet_periods_max)):
            minutes = rng.uniform(params.quiet_min_minutes, params.quiet_max_minutes)
            seconds = min(minutes * 60, max(0.0, free * 0.3 - sum(quiet.values())))
            if seconds <= 0:
                break
            gap = rng.randrange(gaps_inside) + 1
            quiet[gap] = quiet.get(gap, 0.0) + seconds
    free = total - (count - 1) * spacing - sum(quiet.values())
    scale = free / sum(weights)
    times: list[datetime] = []
    at = start
    for i in range(count):
        step = weights[i] * scale
        if i > 0:
            step += spacing + quiet.get(i, 0.0)
        at = at + timedelta(seconds=step)
        if at >= end:
            break
        times.append(at)
    return times


def allocate_day(
    day: MailboxDay,
    candidates: Sequence[Candidate],
    campaign_room: Mapping[UUID, int],
    params: AllocatorParams,
    *,
    rng: random.Random | None = None,
) -> list[tuple[UUID, datetime]]:
    """Today's new allocations for one mailbox as (message id, send time)."""
    budget = (
        daily_target(day.daily_cap, params.daily_variation, day.mailbox_id, day.local_date)
        - day.used_today
        - day.pending_today
    )
    live = [c for c in candidates if c.window[1] > day.now]
    if budget <= 0 or not live:
        return []
    spacing = timedelta(seconds=max(0, day.min_spacing_seconds))
    start = max(day.now, min(c.window[0] for c in live))
    if day.last_allocated_at is not None:
        start = max(start, day.last_allocated_at + spacing)
    end = max(c.window[1] for c in live)
    remaining = (end - start).total_seconds()
    if remaining < params.late_start_cutoff_minutes * 60 or remaining <= 0:
        return []
    avg_gap = max(params.min_avg_gap_seconds, day.min_spacing_seconds, 1)
    count = min(budget, len(live), int(remaining // avg_gap))
    if count <= 0:
        return []
    rng = rng or random.Random(f"{day.mailbox_id}:{day.local_date}:{start.isoformat()}")
    slots = slot_times(
        start, end, count, min_spacing_seconds=day.min_spacing_seconds,
        params=params, rng=rng,
    )

    follow_ups = sorted((c for c in live if c.follow_up), key=lambda c: (c.due_at, str(c.id)))
    firsts: dict[UUID, deque[Candidate]] = {}
    for c in sorted((c for c in live if not c.follow_up), key=lambda c: (c.due_at, str(c.id))):
        firsts.setdefault(c.campaign_id, deque()).append(c)
    turn = deque(sorted(firsts, key=str))
    room = dict(campaign_room)
    previous = day.last_domain
    result: list[tuple[UUID, datetime]] = []

    def fits(c: Candidate, at: datetime) -> bool:
        return (
            c.window[0] <= at < c.window[1]
            and c.due_at <= at
            and room.get(c.campaign_id, 0) > 0
            and (c.domain is None or c.domain != previous)
        )

    for at in slots:
        chosen: Candidate | None = None
        for c in follow_ups:
            if fits(c, at):
                chosen = c
                follow_ups.remove(c)
                break
        if chosen is None:
            for _ in range(len(turn)):
                campaign = turn[0]
                turn.rotate(-1)
                queue = firsts[campaign]
                pick = next((c for c in queue if fits(c, at)), None)
                if pick is not None:
                    queue.remove(pick)
                    chosen = pick
                    break
        if chosen is None:
            continue  # an empty slot: nothing fits here without breaking a rule
        room[chosen.campaign_id] -= 1
        previous = chosen.domain
        result.append((chosen.id, at))
    return result
