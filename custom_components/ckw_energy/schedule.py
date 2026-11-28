"""When things happen: daily update, retry, backfill gaps, session keep-alive.

No Home Assistant imports. Every function takes the current time and a
`random.Random`, so tests can pin both.
"""

from datetime import date, datetime, time, timedelta, tzinfo
import random

# First update after the integration was added: soon, but not instantly.
FIRST_RUN_DELAY_SECONDS = (30.0, 120.0)
# Update that was due while Home Assistant was not running.
CATCH_UP_DELAY_SECONDS = (60.0, 300.0)
# The one retry on a day when yesterday's data was not there yet.
RETRY_EARLIEST = timedelta(hours=2)
RETRY_LATEST = timedelta(hours=8)
RETRY_DAY_END_MARGIN = timedelta(minutes=30)

KEEPALIVE_FRACTION = (0.5, 0.8)
KEEPALIVE_FALLBACK_SECONDS = (45 * 60.0, 75 * 60.0)
KEEPALIVE_MAX_SECONDS = 12 * 3600.0
# Never refresh more often than this, whatever lifetime CKW reports: at most
# 144 token requests a day. A session that would need more is left to end,
# and the user is asked to sign in again.
KEEPALIVE_MIN_SECONDS = 600.0
# A session whose end cannot be moved is not refreshed; this long after its
# end one local check (no request) starts the new sign-in.
KEEPALIVE_AFTER_END_SECONDS = (30.0, 120.0)


def pick_time_in_window(
    day: date,
    window_start: time,
    window_end: time,
    tz: tzinfo,
    rng: random.Random,
    *,
    not_before: datetime | None = None,
) -> datetime:
    """Return a uniformly random instant inside the window on the given day."""
    start = datetime.combine(day, window_start, tzinfo=tz)
    end = datetime.combine(day, window_end, tzinfo=tz)
    if not_before is not None and not_before > start:
        start = not_before
    if end <= start:
        return start
    span = (end - start).total_seconds()
    return start + timedelta(seconds=rng.uniform(0.0, span))


def plan_daily_run(
    now: datetime,
    last_attempt_day: date | None,
    window_start: time,
    window_end: time,
    tz: tzinfo,
    rng: random.Random,
) -> datetime:
    """Return when the next daily update should run.

    * Never run before: shortly after now.
    * Today's update still due and the window not over: a random time in what
      is left of the window.
    * Today's update still due but the window is over (Home Assistant was off):
      a few minutes from now.
    * Today's update done: a random time in tomorrow's window.
    """
    local_now = now.astimezone(tz)
    today = local_now.date()
    if last_attempt_day is None:
        return now + timedelta(seconds=rng.uniform(*FIRST_RUN_DELAY_SECONDS))
    if last_attempt_day >= today:
        return pick_time_in_window(
            today + timedelta(days=1), window_start, window_end, tz, rng
        )
    catch_up = now + timedelta(seconds=rng.uniform(*CATCH_UP_DELAY_SECONDS))
    window_close = datetime.combine(today, window_end, tzinfo=tz)
    if catch_up >= window_close:
        return catch_up
    return pick_time_in_window(
        today, window_start, window_end, tz, rng, not_before=catch_up
    )


def pick_retry_time(now: datetime, tz: tzinfo, rng: random.Random) -> datetime | None:
    """Return a random time later the same local day, or None if it is too late.

    The retry is two to eight hours after `now` and ends half an hour before
    local midnight at the latest.
    """
    local_now = now.astimezone(tz)
    midnight = datetime.combine(
        local_now.date() + timedelta(days=1), time(0, 0), tzinfo=tz
    )
    earliest = now + RETRY_EARLIEST
    latest = min(now + RETRY_LATEST, midnight - RETRY_DAY_END_MARGIN)
    if latest <= earliest:
        return None
    span = (latest - earliest).total_seconds()
    return earliest + timedelta(seconds=rng.uniform(0.0, span))


def backfill_gap_seconds(
    gap_min_minutes: float, gap_max_minutes: float, rng: random.Random
) -> float:
    """Return the random pause between two backfill chunks, in seconds."""
    low = min(gap_min_minutes, gap_max_minutes) * 60.0
    high = max(gap_min_minutes, gap_max_minutes) * 60.0
    return rng.uniform(low, high)


def keepalive_delay_seconds(
    remaining_lifetime: float | None,
    rng: random.Random,
    *,
    end_is_fixed: bool = False,
) -> float:
    """Return how long to wait before refreshing the login session.

    `remaining_lifetime` is the refresh token's remaining life in seconds
    (from `refresh_expires_in`), or None when CKW does not report it.

    Known lifetime: a random 50-80 % of it, so the session is refreshed no
    more often than needed, but at least every 12 hours and never more often
    than every 10 minutes (`KEEPALIVE_MIN_SECONDS`). A session that lasts
    less than that is not kept alive: the refresh attempt after its end
    fails without a request and leads to the new sign-in. Unknown lifetime:
    45-75 minutes.

    `end_is_fixed`: an earlier refresh showed that refreshing does not move
    the end of the session (the portal's session ends about 30 days after
    the login, whatever happens in between). Refreshing ever closer to such
    an end would only produce requests. The returned delay then lies shortly
    after the end: the caller's refresh attempt at that time fails without a
    request and leads to the new sign-in.
    """
    if remaining_lifetime is None or remaining_lifetime <= 0:
        return rng.uniform(*KEEPALIVE_FALLBACK_SECONDS)
    if end_is_fixed:
        return remaining_lifetime + rng.uniform(*KEEPALIVE_AFTER_END_SECONDS)
    delay = remaining_lifetime * rng.uniform(*KEEPALIVE_FRACTION)
    return min(max(delay, KEEPALIVE_MIN_SECONDS), KEEPALIVE_MAX_SECONDS)
