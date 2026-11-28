"""The request limiter, with a fake clock and seeded randomness."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
import random
from typing import Any

import pytest

from custom_components.ckw_energy.errors import (
    CircuitOpenError,
    CkwApiError,
    CkwAuthError,
    CkwForbiddenError,
    CkwNotSentError,
    CkwRateLimitedError,
    CkwResponseTooBigError,
    CkwTransientError,
    CkwUnauthorizedError,
    DailyCapReachedError,
)
from custom_components.ckw_energy.limiter import (
    DAY_SECONDS,
    REASON_BACKOFF,
    REASON_FAILURES,
    REASON_FORBIDDEN,
    REASON_QUOTA,
    LimiterSettings,
    QuotaInfo,
    RequestLimiter,
    backoff_delay,
    parse_quota,
    parse_retry_after,
    prune_window,
)

START = 1_800_000_000.0


class FakeClock:
    """A clock that only moves when someone sleeps or a request takes time."""

    def __init__(self) -> None:
        self.now = START
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Responder:
    """A fake request: records when it was sent, answers from a script."""

    def __init__(self, clock: FakeClock, script: list[Any] | None = None) -> None:
        self.clock = clock
        self.script = list(script or [])
        self.sent_at: list[float] = []
        self.duration = 0.5

    async def __call__(self) -> Any:
        self.sent_at.append(self.clock.now)
        self.clock.now += self.duration
        result = self.script.pop(0) if self.script else "ok"
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def make(clock: FakeClock, **settings: Any) -> tuple[RequestLimiter, list[int]]:
    changes: list[int] = []
    limiter = RequestLimiter(
        LimiterSettings(**settings),
        clock=clock,
        sleep=clock.sleep,
        rng=random.Random(1234),
        on_change=lambda: changes.append(1),
    )
    return limiter, changes


# --- pure helpers -------------------------------------------------------------


def test_prune_window() -> None:
    now = START
    stamps = [now - DAY_SECONDS - 1, now - DAY_SECONDS, now - 10, now, now + 5]
    assert prune_window(stamps, now) == [now - 10, now]


def test_backoff_doubles_with_jitter_and_respects_the_cap() -> None:
    rng = random.Random(7)
    for attempt in range(6):
        delay = backoff_delay(attempt, 60.0, 1800.0, rng)
        low = min(1800.0, 60.0 * 2**attempt)
        assert low <= delay <= min(1800.0, low * 1.5)
    assert backoff_delay(10, 60.0, 1800.0, rng) == 1800.0


def test_backoff_is_deterministic_for_a_seed() -> None:
    assert backoff_delay(1, 60.0, 1800.0, random.Random(3)) == backoff_delay(
        1, 60.0, 1800.0, random.Random(3)
    )


def test_parse_retry_after() -> None:
    assert parse_retry_after({}, START) is None
    assert parse_retry_after({"X-RateLimit-Reset": "90000"}, START) == 90.0
    assert parse_retry_after({"Retry-After": "120"}, START) == 120.0
    assert (
        parse_retry_after({"retry-after": "30", "x-ratelimit-reset": "45000"}, START)
        == 45.0
    )
    when = datetime.fromtimestamp(START, tz=UTC) + timedelta(seconds=600)
    assert parse_retry_after(
        {"Retry-After": format_datetime(when, usegmt=True)}, START
    ) == pytest.approx(600.0)
    past = datetime.fromtimestamp(START, tz=UTC) - timedelta(seconds=600)
    assert parse_retry_after({"Retry-After": format_datetime(past)}, START) == 0.0
    assert parse_retry_after({"Retry-After": "soon"}, START) is None
    assert parse_retry_after({"x-ratelimit-reset": "-5"}, START) is None


def test_parse_quota() -> None:
    assert parse_quota({"content-type": "application/json"}) is None
    assert parse_quota(
        {
            "X-RateLimit-Limit": "100",
            "x-ratelimit-remaining": "7",
            "x-ratelimit-reset": "30000",
        }
    ) == QuotaInfo(limit=100, remaining=7, reset_seconds=30.0)
    assert parse_quota({"x-ratelimit-remaining": "x", "x-ratelimit-limit": "5"}) == (
        QuotaInfo(limit=5, remaining=None, reset_seconds=None)
    )


def test_strictest_settings() -> None:
    first = LimiterSettings(pause_min=5, pause_max=20, daily_cap=40)
    second = LimiterSettings(pause_min=3, pause_max=60, daily_cap=10)
    merged = first.strictest(second)
    assert (merged.pause_min, merged.pause_max, merged.daily_cap) == (5, 60, 10)


# --- spacing ------------------------------------------------------------------


async def test_first_request_is_not_delayed(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock)
    assert await limiter.call(send) == "ok"
    assert clock.sleeps == []


async def test_consecutive_requests_are_spaced_randomly(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock)
    for _ in range(30):
        await limiter.call(send)
    gaps = [
        later - (earlier + send.duration)
        for earlier, later in zip(send.sent_at, send.sent_at[1:], strict=False)
    ]
    assert len(gaps) == 29
    assert all(5.0 <= gap <= 20.0 for gap in gaps)
    assert len({round(gap, 3) for gap in gaps}) > 20  # not a fixed interval
    assert max(gaps) - min(gaps) > 5.0


async def test_pause_already_elapsed_means_no_sleep(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock)
    await limiter.call(send)
    clock.now += 3600
    await limiter.call(send)
    assert clock.sleeps == []


async def test_spacing_is_reproducible_with_the_same_seed(clock: FakeClock) -> None:
    async def run() -> list[float]:
        local = FakeClock()
        limiter, _ = make(local)
        send = Responder(local)
        for _ in range(5):
            await limiter.call(send)
        return local.sleeps

    assert await run() == await run()


async def test_interactive_requests_use_the_short_pause(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock)
    await limiter.call(send, interactive=True)  # the first one has no pause
    await limiter.call(send, interactive=True)
    await limiter.call(send, interactive=True)
    assert len(clock.sleeps) == 2
    assert all(2.0 <= pause <= 6.0 for pause in clock.sleeps)


async def test_concurrent_calls_are_serialised(clock: FakeClock) -> None:
    import asyncio

    limiter, _ = make(clock)
    send = Responder(clock)
    await asyncio.gather(*(limiter.call(send) for _ in range(4)))
    gaps = [b - a for a, b in zip(send.sent_at, send.sent_at[1:], strict=False)]
    assert all(gap >= 5.0 for gap in gaps)


# --- daily cap ----------------------------------------------------------------


async def test_daily_cap_is_a_rolling_24_hours(clock: FakeClock) -> None:
    limiter, _ = make(clock, daily_cap=3)
    send = Responder(clock)
    for _ in range(3):
        await limiter.call(send)
    assert limiter.remaining_budget() == 0
    with pytest.raises(DailyCapReachedError) as raised:
        await limiter.call(send)
    assert raised.value.retry_at == send.sent_at[0] + DAY_SECONDS
    assert len(send.sent_at) == 3  # nothing was sent

    clock.now = send.sent_at[0] + DAY_SECONDS + 1
    assert limiter.remaining_budget() == 1
    await limiter.call(send)
    with pytest.raises(DailyCapReachedError):
        await limiter.call(send)


async def test_token_requests_do_not_use_the_data_budget(clock: FakeClock) -> None:
    limiter, _ = make(clock, daily_cap=2)
    send = Responder(clock)
    for _ in range(5):
        await limiter.call(send, counts_toward_cap=False)
    assert limiter.data_requests_last_day() == 0
    await limiter.call(send)
    await limiter.call(send)
    with pytest.raises(DailyCapReachedError):
        await limiter.call(send)
    await limiter.call(send, counts_toward_cap=False)  # still allowed, still paced


async def test_retries_count_toward_the_cap(clock: FakeClock) -> None:
    limiter, _ = make(clock, daily_cap=10)
    send = Responder(clock, [CkwTransientError("503"), "ok"])
    await limiter.call(send)
    assert limiter.data_requests_last_day() == 2


async def test_request_that_never_left_does_not_use_the_data_budget(
    clock: FakeClock,
) -> None:
    """No connection could be made: CKW saw nothing, so nothing is counted.

    It is still a failure: retried with backoff, and counted for the breaker.
    """
    limiter, _ = make(clock, max_attempts=3, daily_cap=5)
    responder = Responder(clock, [CkwNotSentError("no route"), "ok"])
    assert await limiter.call(responder) == "ok"
    assert len(responder.sent_at) == 2
    assert responder.sent_at[1] - responder.sent_at[0] >= 60.0
    assert limiter.data_requests_last_day() == 1
    assert limiter.as_dict()["data_requests"] == [responder.sent_at[1]]

    # Four in a row open the breaker like any other failure.
    limiter, _ = make(clock, max_attempts=4, daily_cap=5)
    with pytest.raises(CkwNotSentError):
        await limiter.call(Responder(clock, [CkwNotSentError("no route")] * 4))
    assert limiter.blocked_reason == REASON_FAILURES
    assert limiter.data_requests_last_day() == 0


async def test_timeout_still_uses_the_data_budget(clock: FakeClock) -> None:
    """A request without an answer may well have reached CKW."""
    limiter, _ = make(clock, max_attempts=1)
    with pytest.raises(CkwTransientError):
        await limiter.call(Responder(clock, [CkwTransientError("timed out")]))
    assert limiter.data_requests_last_day() == 1


async def test_next_budget_time(clock: FakeClock) -> None:
    limiter, _ = make(clock, daily_cap=3)
    send = Responder(clock)
    assert limiter.next_budget_time(2) == clock.now
    for _ in range(3):
        await limiter.call(send)
    assert limiter.next_budget_time(1) == send.sent_at[0] + DAY_SECONDS
    assert limiter.next_budget_time(2) == send.sent_at[1] + DAY_SECONDS
    assert limiter.next_budget_time(9) == send.sent_at[2] + DAY_SECONDS


async def test_interactive_request_ignores_cap_and_breaker_but_is_counted(
    clock: FakeClock,
) -> None:
    limiter, _ = make(clock, daily_cap=1)
    send = Responder(clock, ["ok", CkwForbiddenError("403"), "ok"])
    await limiter.call(send)
    with pytest.raises(CkwForbiddenError):
        await limiter.call(send, interactive=True)
    assert limiter.blocked_reason == REASON_FORBIDDEN
    assert await limiter.call(send, interactive=True) == "ok"
    assert limiter.data_requests_last_day() == 3


# --- backoff ------------------------------------------------------------------


async def test_transient_error_is_retried_with_backoff(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwTransientError("503"), CkwTransientError("t"), "ok"])
    assert await limiter.call(send) == "ok"
    assert len(send.sent_at) == 3
    first, second = clock.sleeps
    assert 60.0 <= first <= 90.0
    assert 120.0 <= second <= 180.0


async def test_rate_limit_honours_the_delay_ckw_asks_for(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwRateLimitedError("429", retry_after=400.0), "ok"])
    assert await limiter.call(send) == "ok"
    assert clock.sleeps == [400.0]


async def test_gives_up_after_max_attempts_and_blocks_for_the_backoff(
    clock: FakeClock,
) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwTransientError("503")] * 3)
    with pytest.raises(CkwTransientError):
        await limiter.call(send)
    assert len(send.sent_at) == 3
    assert limiter.blocked_reason == REASON_BACKOFF
    assert 240.0 <= limiter.blocked_until - clock.now <= 360.0
    with pytest.raises(CircuitOpenError):
        await limiter.call(send)


async def test_long_server_delay_is_not_slept_through(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwRateLimitedError("429", retry_after=7200.0)])
    with pytest.raises(CkwRateLimitedError):
        await limiter.call(send)
    assert clock.sleeps == []
    assert len(send.sent_at) == 1
    assert limiter.blocked_reason == REASON_QUOTA
    assert limiter.blocked_until == pytest.approx(clock.now + 7200.0)
    with pytest.raises(CircuitOpenError) as raised:
        await limiter.call(send)
    assert raised.value.retry_at == limiter.blocked_until
    clock.now += 7201
    assert limiter.blocked_until is None
    assert await limiter.call(send) == "ok"


async def test_interactive_request_is_never_retried(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwTransientError("503"), "ok"])
    with pytest.raises(CkwTransientError):
        await limiter.call(send, interactive=True)
    assert len(send.sent_at) == 1


# --- circuit breaker ----------------------------------------------------------


async def test_any_403_opens_the_breaker_for_hours(clock: FakeClock) -> None:
    limiter, changes = make(clock)
    send = Responder(clock, [CkwForbiddenError("403")])
    with pytest.raises(CkwForbiddenError):
        await limiter.call(send)
    assert len(send.sent_at) == 1  # no retry
    assert limiter.blocked_reason == REASON_FORBIDDEN
    pause = limiter.blocked_until - clock.now
    assert 12 * 3600 <= pause <= 18 * 3600
    assert changes
    with pytest.raises(CircuitOpenError):
        await limiter.call(send)
    with pytest.raises(CircuitOpenError):
        await limiter.call(send, counts_toward_cap=False)  # token refreshes too
    assert len(send.sent_at) == 1


async def test_repeated_failures_open_the_breaker(clock: FakeClock) -> None:
    limiter, _ = make(clock, max_inline_wait=0.0)
    send = Responder(clock, [CkwTransientError("503")] * 10)
    # max_inline_wait=0: every call fails after one attempt and sets a short block.
    for _ in range(3):
        with pytest.raises(CkwTransientError):
            await limiter.call(send)
        clock.now = limiter.blocked_until + 1
    with pytest.raises(CkwTransientError):
        await limiter.call(send)
    assert limiter.blocked_reason == REASON_FAILURES
    assert 6 * 3600 <= limiter.blocked_until - clock.now <= 9 * 3600
    assert len(send.sent_at) == 4


async def test_api_errors_count_as_failures_but_are_not_retried(
    clock: FakeClock,
) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwApiError("400")] * 4)
    for _ in range(3):
        with pytest.raises(CkwApiError):
            await limiter.call(send)
        assert limiter.blocked_until is None
    with pytest.raises(CkwApiError):
        await limiter.call(send)
    assert limiter.blocked_reason == REASON_FAILURES
    assert len(send.sent_at) == 4


async def test_success_resets_the_failure_count(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    script: list[Any] = []
    for _ in range(4):
        script += [CkwApiError("400"), CkwApiError("400"), "ok"]
    send = Responder(clock, script)
    for _ in range(4):
        for _ in range(2):
            with pytest.raises(CkwApiError):
                await limiter.call(send)
        await limiter.call(send)
    assert limiter.blocked_until is None


@pytest.mark.parametrize(
    "error",
    [CkwUnauthorizedError("401"), CkwResponseTooBigError("big"), CkwAuthError("x")],
)
async def test_neutral_errors_neither_retry_nor_count(
    clock: FakeClock, error: Exception
) -> None:
    limiter, _ = make(clock, breaker_threshold=1)
    send = Responder(clock, [error])
    with pytest.raises(type(error)):
        await limiter.call(send)
    assert len(send.sent_at) == 1
    assert limiter.blocked_until is None
    # The pause still applies to whatever comes next.
    await limiter.call(send)
    assert len(clock.sleeps) == 1


async def test_exhausted_quota_header_blocks_until_reset(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    limiter.note_quota(None)
    limiter.note_quota(QuotaInfo(limit=100, remaining=5, reset_seconds=60.0))
    assert limiter.blocked_until is None
    limiter.note_quota(QuotaInfo(limit=100, remaining=0, reset_seconds=3600.0))
    assert limiter.blocked_reason == REASON_QUOTA
    assert limiter.blocked_until == clock.now + 3600.0
    assert limiter.last_quota.remaining == 0


async def test_a_shorter_block_never_shortens_a_longer_one(clock: FakeClock) -> None:
    limiter, _ = make(clock)
    send = Responder(clock, [CkwForbiddenError("403")])
    with pytest.raises(CkwForbiddenError):
        await limiter.call(send)
    until = limiter.blocked_until
    limiter.note_quota(QuotaInfo(limit=1, remaining=0, reset_seconds=10.0))
    assert limiter.blocked_until == until
    assert limiter.blocked_reason == REASON_FORBIDDEN


# --- persistence --------------------------------------------------------------


async def test_state_survives_a_restart(clock: FakeClock) -> None:
    limiter, _ = make(clock, daily_cap=3)
    send = Responder(clock, ["ok", "ok", CkwForbiddenError("403")])
    await limiter.call(send)
    await limiter.call(send)
    with pytest.raises(CkwForbiddenError):
        await limiter.call(send)
    saved = limiter.as_dict()

    restored, _ = make(clock, daily_cap=3)
    restored.restore(saved)
    assert restored.data_requests_last_day() == 3
    assert restored.blocked_reason == REASON_FORBIDDEN
    assert restored.blocked_until == limiter.blocked_until
    with pytest.raises(CircuitOpenError):
        await restored.call(send)


@pytest.mark.parametrize(
    "state", [None, "junk", {"data_requests": "x"}, {"data_requests": [1, "a"]}, {}]
)
async def test_restore_ignores_broken_state(clock: FakeClock, state: Any) -> None:
    limiter, _ = make(clock)
    limiter.restore(state)
    assert limiter.data_requests_last_day() == 0
    assert limiter.blocked_until is None


async def test_background_request_waits_out_another_ones_backoff() -> None:
    """During a backoff nothing else is sent in the background, lock or not."""
    import asyncio

    now = [START]
    asked: list[float] = []
    in_backoff = asyncio.Event()
    release = asyncio.Event()

    async def sleep(seconds: float) -> None:
        asked.append(seconds)
        if seconds >= 30:
            in_backoff.set()
            await release.wait()
            # Both sleepers wake at the same instant.
            now[0] = max(now[0], START + 100)

    limiter = RequestLimiter(clock=lambda: now[0], sleep=sleep, rng=random.Random(3))
    sent: list[str] = []

    async def failing_once() -> str:
        sent.append("first")
        if len(sent) == 1:
            raise CkwTransientError("503")
        return "first"

    async def other() -> str:
        sent.append("other")
        return "other"

    first = asyncio.create_task(limiter.call(failing_once))
    await in_backoff.wait()
    second = asyncio.create_task(limiter.call(other))
    for _ in range(5):
        await asyncio.sleep(0)
    assert sent == ["first"]
    assert not second.done()
    # The second request was told to wait for the end of the backoff.
    assert asked[0] >= 60.0
    assert asked[1] == pytest.approx(asked[0])

    release.set()
    assert {await first, await second} == {"first", "other"}
    assert sorted(sent) == ["first", "first", "other"]
