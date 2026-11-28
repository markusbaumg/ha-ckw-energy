"""Scheduling decisions, with fixed time and seeded randomness."""

from datetime import UTC, date, datetime, time, timedelta
import random
from zoneinfo import ZoneInfo

import pytest

from custom_components.ckw_energy.schedule import (
    backfill_gap_seconds,
    keepalive_delay_seconds,
    pick_retry_time,
    pick_time_in_window,
    plan_daily_run,
)

ZURICH = ZoneInfo("Europe/Zurich")
START = time(5, 0)
END = time(9, 0)


def local(*args: int) -> datetime:
    return datetime(*args, tzinfo=ZURICH)


def test_pick_time_in_window_is_uniform_inside_the_window() -> None:
    rng = random.Random(1)
    day = date(2026, 11, 23)
    picks = [pick_time_in_window(day, START, END, ZURICH, rng) for _ in range(500)]
    assert all(
        local(2026, 11, 23, 5) <= pick <= local(2026, 11, 23, 9) for pick in picks
    )
    hours = {pick.astimezone(ZURICH).hour for pick in picks}
    assert hours == {5, 6, 7, 8}
    assert len(set(picks)) > 490


def test_pick_time_in_window_respects_not_before() -> None:
    rng = random.Random(1)
    floor = local(2026, 11, 23, 8, 30)
    for _ in range(50):
        pick = pick_time_in_window(
            date(2026, 11, 23), START, END, ZURICH, rng, not_before=floor
        )
        assert floor <= pick <= local(2026, 11, 23, 9)
    late = local(2026, 11, 23, 10)
    assert (
        pick_time_in_window(
            date(2026, 11, 23), START, END, ZURICH, rng, not_before=late
        )
        == late
    )


def test_first_run_is_soon_but_not_instant() -> None:
    now = local(2026, 11, 23, 15, 0)
    when = plan_daily_run(now, None, START, END, ZURICH, random.Random(2))
    assert timedelta(seconds=30) <= when - now <= timedelta(seconds=120)


def test_after_todays_run_the_next_is_in_tomorrows_window() -> None:
    now = local(2026, 11, 23, 6, 12)
    rng = random.Random(3)
    picks = {
        plan_daily_run(now, date(2026, 11, 23), START, END, ZURICH, rng)
        for _ in range(20)
    }
    assert len(picks) == 20  # re-randomised every time
    assert all(
        local(2026, 11, 24, 5) <= pick <= local(2026, 11, 24, 9) for pick in picks
    )


def test_before_the_window_todays_run_is_inside_todays_window() -> None:
    now = local(2026, 11, 23, 1, 0)
    when = plan_daily_run(now, date(2026, 11, 22), START, END, ZURICH, random.Random(4))
    assert local(2026, 11, 23, 5) <= when <= local(2026, 11, 23, 9)


def test_inside_the_window_the_run_is_in_what_is_left_of_it() -> None:
    now = local(2026, 11, 23, 8, 0)
    rng = random.Random(5)
    for _ in range(50):
        when = plan_daily_run(now, date(2026, 11, 22), START, END, ZURICH, rng)
        assert now + timedelta(seconds=60) <= when <= local(2026, 11, 23, 9)


def test_after_a_missed_window_the_run_catches_up_within_minutes() -> None:
    now = local(2026, 11, 23, 14, 0)
    when = plan_daily_run(now, date(2026, 11, 22), START, END, ZURICH, random.Random(6))
    assert timedelta(seconds=60) <= when - now <= timedelta(seconds=300)


def test_daily_plan_works_in_utc_input_and_across_dst() -> None:
    # 2026-10-24 22:30 UTC is 00:30 local on the 25-hour day.
    now = datetime(2026, 10, 24, 22, 30, tzinfo=UTC)
    when = plan_daily_run(now, date(2026, 10, 24), START, END, ZURICH, random.Random(7))
    assert local(2026, 10, 25, 5) <= when <= local(2026, 10, 25, 9)
    assert when.astimezone(UTC).hour in {4, 5, 6, 7, 8}  # CET again: UTC+1


def test_plan_is_deterministic_for_a_seed() -> None:
    now = local(2026, 11, 23, 6, 0)
    first = plan_daily_run(
        now, date(2026, 11, 23), START, END, ZURICH, random.Random(8)
    )
    second = plan_daily_run(
        now, date(2026, 11, 23), START, END, ZURICH, random.Random(8)
    )
    assert first == second


def test_retry_is_later_the_same_day() -> None:
    now = local(2026, 11, 23, 7, 0)
    rng = random.Random(9)
    for _ in range(100):
        retry = pick_retry_time(now, ZURICH, rng)
        assert retry is not None
        assert now + timedelta(hours=2) <= retry <= now + timedelta(hours=8)
        assert retry.astimezone(ZURICH).date() == date(2026, 11, 23)


def test_retry_stops_half_an_hour_before_midnight() -> None:
    now = local(2026, 11, 23, 20, 0)
    rng = random.Random(10)
    for _ in range(100):
        retry = pick_retry_time(now, ZURICH, rng)
        assert retry is not None
        assert local(2026, 11, 23, 22) <= retry <= local(2026, 11, 23, 23, 30)


def test_no_retry_when_the_day_is_almost_over() -> None:
    assert (
        pick_retry_time(local(2026, 11, 23, 21, 45), ZURICH, random.Random(1)) is None
    )


def test_backfill_gap() -> None:
    rng = random.Random(11)
    gaps = [backfill_gap_seconds(4, 12, rng) for _ in range(200)]
    assert all(240.0 <= gap <= 720.0 for gap in gaps)
    assert max(gaps) - min(gaps) > 300
    assert 240.0 <= backfill_gap_seconds(12, 4, rng) <= 720.0  # swapped bounds


def test_keepalive_is_a_fraction_of_the_remaining_lifetime() -> None:
    rng = random.Random(12)
    for _ in range(200):
        assert 900.0 <= keepalive_delay_seconds(1800.0, rng) <= 1440.0


def test_keepalive_is_at_most_twelve_hours_apart() -> None:
    thirty_days = 30 * 86400.0
    assert keepalive_delay_seconds(thirty_days, random.Random(13)) == 12 * 3600.0


@pytest.mark.parametrize("remaining", [None, 0.0, -5.0])
def test_keepalive_fallback_when_lifetime_is_unknown(remaining: float | None) -> None:
    rng = random.Random(14)
    for _ in range(100):
        assert 45 * 60.0 <= keepalive_delay_seconds(remaining, rng) <= 75 * 60.0


@pytest.mark.parametrize("remaining", [10.0, 300.0, 600.0, 750.0])
def test_keepalive_is_never_more_often_than_every_ten_minutes(
    remaining: float,
) -> None:
    """A short session is not chased: at most 144 token requests a day.

    A session that ends within those ten minutes is left to end; the refresh
    after its end fails without a request and starts the new sign-in.
    """
    rng = random.Random(15)
    for _ in range(100):
        assert keepalive_delay_seconds(remaining, rng) == 600.0


def test_keepalive_of_a_session_just_above_the_floor() -> None:
    rng = random.Random(17)
    delays = [keepalive_delay_seconds(1000.0, rng) for _ in range(200)]
    assert all(600.0 <= delay <= 800.0 for delay in delays)
    assert max(delays) > 700.0


def test_keepalive_leaves_a_session_with_a_fixed_end_alone() -> None:
    """No refresh before an end that a refresh cannot move: one look after it."""
    rng = random.Random(16)
    for remaining in (30 * 86400.0, 12 * 3600.0, 600.0, 5.0):
        delay = keepalive_delay_seconds(remaining, rng, end_is_fixed=True)
        assert remaining + 30.0 <= delay <= remaining + 120.0
