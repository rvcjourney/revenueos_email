"""The daily allocator (Stage 1e): pure planning, no database, no clock."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from app.modules.scheduler.allocator import (
    AllocatorParams,
    Candidate,
    MailboxDay,
    allocate_day,
    daily_target,
    local_day,
    window_today,
)
from app.modules.scheduler.repository import allocation_clause

IST = "Asia/Kolkata"
MON_TO_FRI = 0b0011111
MAILBOX = UUID("00000000-0000-0000-0000-0000000000aa")

PARAMS = AllocatorParams(
    daily_variation=0.0,
    min_avg_gap_seconds=420,
    late_start_cutoff_minutes=60,
    gap_spread=0.5,
    quiet_periods_max=2,
    quiet_min_minutes=20,
    quiet_max_minutes=60,
)


def ist(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm)).replace(tzinfo=UTC) - timedelta(hours=5, minutes=30)


def window(now: datetime) -> tuple[datetime, datetime] | None:
    _, _, day_end = local_day(now, IST)
    return window_today(
        now, day_end, timezone=IST, weekday_set=MON_TO_FRI,
        window_start_local=time(9, 30), window_end_local=time(17, 30),
    )


def waiting(n: int, campaign: UUID, due: datetime, *, follow_up: bool = False,
            domains: bool = True) -> list[dict]:
    return [
        {"id": uuid4(), "campaign_id": campaign, "due_at": due, "follow_up": follow_up,
         "domain": f"company{i}.test" if domains else "same.test"}
        for i in range(n)
    ]


def run_day(now: datetime, pool: list[dict], *, cap: int, used: int = 0,
            params: AllocatorParams = PARAMS, spacing: int = 60,
            room: dict[UUID, int] | None = None) -> list[tuple[UUID, datetime]]:
    w = window(now)
    if w is None:
        return []
    local_date, _, _ = local_day(now, IST)
    candidates = [Candidate(window=w, **m) for m in pool]
    day = MailboxDay(
        mailbox_id=MAILBOX, local_date=local_date, now=now, daily_cap=cap,
        min_spacing_seconds=spacing, used_today=used, pending_today=0,
    )
    rooms = room or {m["campaign_id"]: cap for m in pool}
    return allocate_day(day, candidates, rooms, params, rng=random.Random(str(now)))


def test_replay_39_waiting_cap_20_window_0930_to_1730() -> None:
    """The approved replay: 20 spread over day 1, the other 19 on the next working day."""
    friday = date(2026, 12, 18)
    campaign = uuid4()
    pool = waiting(39, campaign, ist(friday, 8))

    day1 = run_day(ist(friday, 9), pool, cap=20)
    assert len(day1) == 20
    times = sorted(at for _, at in day1)
    assert times[0] >= ist(friday, 9, 30) and times[-1] < ist(friday, 17, 30)
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
    assert min(gaps) >= 60  # never closer than the mailbox spacing
    assert max(gaps) > 2 * min(gaps)  # uneven, not a metronome
    assert times[-1] - times[0] > timedelta(hours=5)  # spread over the day

    sent = {mid for mid, _ in day1}
    left = [m for m in pool if m["id"] not in sent]
    # Weekend: the campaign does not send, nothing is planned.
    assert run_day(ist(date(2026, 12, 19), 9), left, cap=20) == []
    assert run_day(ist(date(2026, 12, 20), 9), left, cap=20) == []
    monday = run_day(ist(date(2026, 12, 21), 9), left, cap=20)
    assert len(monday) == 19
    assert {mid for mid, _ in monday} == {m["id"] for m in left}


def test_with_daily_variation_never_more_than_the_cap_and_none_dropped() -> None:
    params = AllocatorParams(**{**PARAMS.__dict__, "daily_variation": 0.15})
    campaign = uuid4()
    pool = waiting(100, campaign, ist(date(2026, 12, 14), 8))
    day = date(2026, 12, 14)
    sent: set[UUID] = set()
    working_days = 0
    while len(sent) < 100:  # nothing is ever dropped: it all goes out in the end
        if day.weekday() < 5:
            left = [m for m in pool if m["id"] not in sent]
            got = run_day(ist(day, 9), left, cap=20, params=params)
            assert min(17, len(left)) <= len(got) <= 20
            sent |= {mid for mid, _ in got}
            working_days += 1
        day += timedelta(days=1)
    assert working_days in (5, 6)


def test_what_was_already_sent_today_counts() -> None:
    friday = date(2026, 12, 18)
    pool = waiting(30, uuid4(), ist(friday, 8))
    assert len(run_day(ist(friday, 9), pool, cap=20, used=24)) == 0  # e.g. 24 already went
    assert len(run_day(ist(friday, 9), pool, cap=20, used=15)) == 5


def test_never_squeezes_a_late_start_into_the_last_minutes() -> None:
    friday = date(2026, 12, 18)
    pool = waiting(20, uuid4(), ist(friday, 8))
    # 40 minutes left, under the 60-minute cutoff: nothing today.
    assert run_day(ist(friday, 16, 50), pool, cap=20) == []
    # Two hours left: only as many as fit at the 7-minute average gap.
    late = run_day(ist(friday, 15, 30), pool, cap=20)
    assert 0 < len(late) <= (2 * 3600) // 420
    assert all(at < ist(friday, 17, 30) for _, at in late)


def test_due_follow_ups_go_first() -> None:
    friday = date(2026, 12, 18)
    campaign = uuid4()
    firsts = waiting(30, campaign, ist(friday, 8))
    follow_ups = waiting(5, campaign, ist(friday, 8), follow_up=True)
    for i, m in enumerate(follow_ups):
        m["domain"] = f"fu{i}.test"
    got = run_day(ist(friday, 9), firsts + follow_ups, cap=10)
    ordered = [mid for mid, _ in sorted(got, key=lambda g: g[1])]
    assert set(ordered[:5]) == {m["id"] for m in follow_ups}


def test_no_two_in_a_row_to_the_same_company() -> None:
    friday = date(2026, 12, 18)
    campaign = uuid4()
    pool = waiting(10, campaign, ist(friday, 8), domains=False)
    pool += waiting(10, campaign, ist(friday, 8))
    by_id = {m["id"]: m["domain"] for m in pool}
    got = sorted(run_day(ist(friday, 9), pool, cap=20), key=lambda g: g[1])
    domains = [by_id[mid] for mid, _ in got]
    assert all(a != b for a, b in zip(domains, domains[1:], strict=False))


def test_two_campaigns_share_one_mailbox_budget_and_take_turns() -> None:
    friday = date(2026, 12, 18)
    a, b = uuid4(), uuid4()
    pool = waiting(30, a, ist(friday, 8)) + waiting(30, b, ist(friday, 8))
    campaign_of = {m["id"]: m["campaign_id"] for m in pool}
    got = run_day(ist(friday, 9), pool, cap=20)
    assert len(got) == 20  # one budget for the mailbox, not 20 per campaign
    counts = {a: 0, b: 0}
    for mid, _ in got:
        counts[campaign_of[mid]] += 1
    assert counts == {a: 10, b: 10}


def test_a_campaign_daily_limit_share_is_respected() -> None:
    friday = date(2026, 12, 18)
    a, b = uuid4(), uuid4()
    pool = waiting(30, a, ist(friday, 8)) + waiting(30, b, ist(friday, 8))
    campaign_of = {m["id"]: m["campaign_id"] for m in pool}
    got = run_day(ist(friday, 9), pool, cap=20, room={a: 3, b: 20})
    assert sum(1 for mid, _ in got if campaign_of[mid] == a) == 3
    assert len(got) == 20


def test_an_email_is_never_placed_before_it_is_due() -> None:
    friday = date(2026, 12, 18)
    pool = waiting(5, uuid4(), ist(friday, 14))
    got = run_day(ist(friday, 9), pool, cap=20)
    assert got and all(at >= ist(friday, 14) for _, at in got)


def test_daily_target_is_stable_for_the_day_and_never_above_the_cap() -> None:
    for d in range(1, 29):
        day = date(2026, 2, d)
        t = daily_target(20, 0.15, MAILBOX, day)
        assert 17 <= t <= 20
        assert t == daily_target(20, 0.15, MAILBOX, day)


# --- the claim gate ---------------------------------------------------------------

def _settings(mode: str = "legacy", ids: list[UUID] | None = None) -> SimpleNamespace:
    s = SimpleNamespace(scheduling_mode=mode, allocator_workspace_ids=ids or [],
                        allocator_claim_grace_minutes=10)
    s.uses_allocator = lambda ws: mode == "allocator" or str(ws) in {str(i) for i in s.allocator_workspace_ids}
    return s


def test_legacy_mode_adds_nothing_to_the_claim() -> None:
    now = datetime(2026, 12, 18, 6, tzinfo=UTC)
    assert allocation_clause(None, now_expr=":now", authoritative_now=now) == ("", {})
    assert allocation_clause(_settings(), now_expr=":now", authoritative_now=now) == ("", {})


def test_allocator_mode_claims_only_inside_a_live_slot() -> None:
    now = datetime(2026, 12, 18, 6, tzinfo=UTC)
    sql, params = allocation_clause(_settings("allocator"), now_expr=":now", authoritative_now=now)
    assert "m.allocated_at IS NOT NULL" in sql and "m.allocated_at >= :alloc_cutoff" in sql
    assert "m.purpose <> 'CAMPAIGN'" in sql  # test sends are never gated
    assert params["alloc_cutoff"] == now - timedelta(minutes=10)


def test_listed_workspaces_only() -> None:
    ws = uuid4()
    now = datetime(2026, 12, 18, 6, tzinfo=UTC)
    sql, params = allocation_clause(_settings(ids=[ws]), now_expr=":now", authoritative_now=now)
    assert "m.workspace_id NOT IN (:alloc_ws0)" in sql and params["alloc_ws0"] == str(ws)
    # The locked re-read knows its workspace.
    other = uuid4()
    assert allocation_clause(_settings(ids=[ws]), now_expr=":now", authoritative_now=now,
                             prefix="", workspace_id=other) == ("", {})
    sql, _ = allocation_clause(_settings(ids=[ws]), now_expr=":now", authoritative_now=now,
                               prefix="", workspace_id=ws)
    assert "allocated_at IS NOT NULL" in sql and "workspace_id NOT IN" not in sql
