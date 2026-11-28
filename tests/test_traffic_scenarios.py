"""Traffic simulations of single situations, with every request counted.

The long run is in test_traffic_lifecycle.py. Here: two entries on one
limiter, the options at their limits, restarts, the circuit breaker, and the
limiter alone under concurrent callers on a virtual clock.

The last section holds what the simulations found in the review of
2026-11-23. Those tests state what the README promises (or what "slow and
never bursty" asks for); they failed then and guard the fixes now.

Run with CKW_TRAFFIC_REPORT=1 to get the numbers printed.
"""

import asyncio
from datetime import timedelta
import heapq
import itertools
import random
from typing import Any

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.errors import (
    CkwApiError,
    CkwError,
    CkwForbiddenError,
    CkwRateLimitedError,
    CkwTransientError,
)
from custom_components.ckw_energy.limiter import (
    DAY_SECONDS,
    LimiterSettings,
    RequestLimiter,
)

from .portal_fakes import portal_point
from .test_init import reauth_flows
from .traffic_fakes import (
    METHODS,
    START,
    ZURICH,
    A,
    B,
    FakeCkw,
    Sim,
    backfilling_state,
    steady_state,
)

HOUR = 3600.0

MINIMUMS = {
    c.CONF_PAUSE_MIN: c.MIN_PAUSE_MIN,
    c.CONF_PAUSE_MAX: c.MIN_PAUSE_MAX,
    c.CONF_DAILY_CAP: c.MIN_DAILY_CAP,
    c.CONF_HISTORY_DAYS: c.MIN_HISTORY_DAYS,
    c.CONF_BACKFILL_GAP_MIN: c.MIN_BACKFILL_GAP_MIN,
    c.CONF_BACKFILL_GAP_MAX: c.MIN_BACKFILL_GAP_MAX,
    c.CONF_OVERLAP_DAYS: c.MIN_OVERLAP_DAYS,
    c.CONF_CHUNK_DAYS: c.MIN_CHUNK_DAYS,
    c.CONF_WINDOW_START: "05:00:00",
    c.CONF_WINDOW_END: "06:00:00",
}
# The same pacing with history: the least careful setting the form accepts
# for everything that spaces requests, with the lowest cap.
MINIMUMS_WITH_HISTORY = {**MINIMUMS, c.CONF_HISTORY_DAYS: c.DEFAULT_HISTORY_DAYS}
# The most traffic the options form allows.
FASTEST = {
    **MINIMUMS_WITH_HISTORY,
    c.CONF_DAILY_CAP: c.MAX_DAILY_CAP,
    c.CONF_OVERLAP_DAYS: c.MAX_OVERLAP_DAYS,
}

hass_tests = pytest.mark.usefixtures("recorder_mock", "no_import")


# --- what holds ---------------------------------------------------------------------


@hass_tests
async def test_two_entries_one_per_method_share_pace_and_budget(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    await sim.begin()
    first = sim.entry(A)
    second = sim.entry(B)
    # Another household: the same metering point twice would be refused.
    other = portal_point("CH1003600000000000000000000000007")
    second = MockConfigEntry(
        domain=c.DOMAIN,
        title="second",
        unique_id=f"{B}_0000002",
        data={**second.data, c.CONF_DELIVERY_POINTS: [other.as_dict()]},
    )
    await sim.add(first)
    await sim.add(second)
    assert ckw.log == []

    await sim.run_to(8)

    for backend in (A, B):
        ckw.stats(
            f"two entries, {backend}: history", sim.at(0), sim.at(6), backend=backend
        )
        ckw.stats(
            f"two entries, {backend}: afterwards", sim.at(6), sim.at(8), backend=backend
        )
    both = ckw.stats("two entries, both: history", sim.at(0), sim.at(6))
    after = ckw.stats("two entries, both: afterwards", sim.at(6), sim.at(8))
    # One budget and one pace for both of them.
    assert both.max_capped_per_day <= c.DEFAULT_DAILY_CAP
    assert both.min_gap >= c.DEFAULT_PAUSE_MIN
    assert after.min_gap >= c.DEFAULT_PAUSE_MIN
    assert after.max_per_day <= 12
    for entry in (first, second):
        state = entry.runtime_data.coordinator.state
        assert state["backfill"]["done"]
        assert state["daily"]["last_outcome"] == "ok"
    # Neither starves the other: both histories are complete after six days.
    assert len(ckw.times(kinds=("data",), backend=A, until=sim.at(6))) >= 104
    assert len(ckw.times(kinds=("data",), backend=B, until=sim.at(6))) >= 104


@hass_tests
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    ("name", "options", "cap", "per_day"),
    [
        ("every option at its minimum", MINIMUMS, c.MIN_DAILY_CAP, 9),
        ("minimums, default history", MINIMUMS_WITH_HISTORY, c.MIN_DAILY_CAP, 10),
    ],
)
async def test_options_at_their_minimums(
    hass: HomeAssistant,
    sim: Sim,
    ckw: FakeCkw,
    method: str,
    name: str,
    options: dict[str, Any],
    cap: int,
    per_day: int,
) -> None:
    ckw.publish_hour = 7  # the update at 05:00 to 06:00 always needs its retry
    await sim.begin()
    await sim.add(sim.entry(method, options))
    await sim.run_to(5)

    stats = ckw.stats(f"{method}: {name}", sim.at(0), sim.at(5))
    assert stats.min_gap >= c.MIN_PAUSE_MIN
    assert stats.max_capped_per_day <= cap
    assert stats.max_per_day <= per_day
    assert ckw.max_in(60) <= 3
    for stamp in ckw.times(kinds=("data",), since=sim.at(1)):
        local = (START + timedelta(seconds=stamp - START.timestamp())).astimezone(
            ZURICH
        )
        if options is MINIMUMS:
            # The window is 05:00 to 06:00; the retry follows 2 to 8 hours later.
            assert 5 <= local.hour < 15, local


@hass_tests
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("situation", ["fresh install", "outage"])
async def test_restart_every_hour_for_two_days(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str, situation: str
) -> None:
    await sim.begin()
    if situation == "outage":
        ckw.data_status = ckw.token_status = 503
        await sim.add(sim.entry(method), backfilling_state())
    else:
        await sim.add(sim.entry(method))
    for _ in range(48):
        await sim.run(1 / 24)
        await sim.restart()
        sent = len(ckw.log)
        await sim.run(25 / 86400)
        assert len(ckw.log) == sent  # starting sends nothing

    stats = ckw.stats(
        f"{method}: restart every hour, {situation}", sim.at(0), sim.at(2)
    )
    assert stats.min_gap >= c.DEFAULT_PAUSE_MIN
    assert stats.max_capped_per_day <= c.DEFAULT_DAILY_CAP
    if situation == "outage":
        # The failure count and the open breaker survive the restarts.
        assert stats.max_per_day <= 8
    else:
        # No more than without restarts: one chunk per 4 to 12 minutes.
        assert ckw.max_in(HOUR, kinds=("data",)) <= 16
        assert ckw.max_in(60) <= 3


@hass_tests
@pytest.mark.parametrize("method", METHODS)
async def test_403_stops_background_requests_for_at_least_twelve_hours(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str
) -> None:
    await sim.begin()
    coordinator = await sim.add(sim.entry(method), backfilling_state())
    ckw.data_status = 403
    await sim.run_to(4)

    stats = ckw.stats(f"{method}: 403 with history pending", sim.at(0), sim.at(4))
    refused = ckw.times(kinds=("data",))
    assert 3 <= len(refused) <= 8
    for stamp in refused:
        later = [other for other, _, _ in ckw.log if other > stamp]
        assert not later or later[0] - stamp >= 12 * HOUR
    assert stats.max_per_day <= 4
    assert coordinator.limiter.blocked_reason == "forbidden"
    assert reauth_flows(hass) == []


@hass_tests
async def test_ckw_naming_a_wait_gets_one_request_per_wait(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    await sim.begin()
    await sim.add(sim.entry(B), backfilling_state())
    ckw.data_status = 429
    ckw.headers = {"x-ratelimit-reset": "3600000"}  # an hour
    await sim.run_to(3)

    ckw.stats("portal: 429 naming one hour, history pending", sim.at(0), sim.at(3))
    refused = ckw.times(kinds=("data",))
    assert all(b - a >= HOUR for a, b in itertools.pairwise(refused))


class VirtualClock:
    """Sleeps that really suspend their task, on a clock that only they move."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._count = 0

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._count += 1
        heapq.heappush(
            self._sleepers, (self.now + max(seconds, 0.0), self._count, future)
        )
        await future

    async def run(self, tasks: list[asyncio.Task[Any]]) -> None:
        """Wake the sleepers in order of time until every task is done."""
        while not all(task.done() for task in tasks):
            for _ in range(10):
                await asyncio.sleep(0)
            if self._sleepers:
                when, _, future = heapq.heappop(self._sleepers)
                self.now = max(self.now, when)
                future.set_result(None)


async def test_limiter_under_concurrent_callers_keeps_every_promise() -> None:
    """Eight callers, four days, failures of every kind, a virtual clock.

    In the Home Assistant simulations the limiter's sleeps return at once
    and move the clock; here they suspend, so callers really interleave.
    """
    clock = VirtualClock()
    rng = random.Random(11)
    settings = LimiterSettings()
    limiter = RequestLimiter(
        settings, clock=lambda: clock.now, sleep=clock.sleep, rng=random.Random(12)
    )
    begin = clock.now
    end = begin + 4 * DAY_SECONDS
    # (first hour, last hour, what CKW answers in between)
    trouble = [
        (10, 10.5, "503"),
        (30, 30.3, "429"),
        (45, 45.2, "429-long"),
        (58, 58.2, "403"),
        (84, 85, "400"),
    ]
    # (start, end, interactive, counted, outcome)
    sent: list[tuple[float, float, bool, bool, str]] = []

    async def _send(interactive: bool, counted: bool) -> str:
        started = clock.now
        await clock.sleep(rng.uniform(0.05, 3.0))
        hour = (clock.now - begin) / HOUR
        outcome = next(
            (what for first, last, what in trouble if first <= hour < last), "ok"
        )
        sent.append((started, clock.now, interactive, counted, outcome))
        if outcome == "503":
            raise CkwTransientError("503")
        if outcome == "429":
            raise CkwRateLimitedError("429", retry_after=120.0)
        if outcome == "429-long":
            raise CkwRateLimitedError("429", retry_after=2 * HOUR)
        if outcome == "403":
            raise CkwForbiddenError("403")
        if outcome == "400":
            raise CkwApiError("400")
        return outcome

    async def _caller(seed: int) -> None:
        own = random.Random(seed)
        while clock.now < end:
            await clock.sleep(own.uniform(0.0, 1500.0))
            interactive = own.random() < 0.15
            counted = own.random() < 0.6
            try:
                await limiter.call(
                    lambda i=interactive, n=counted: _send(i, n),
                    counts_toward_cap=counted,
                    interactive=interactive,
                )
            except CkwError:
                continue

    tasks = [asyncio.create_task(_caller(seed)) for seed in range(8)]
    await clock.run(tasks)

    assert len(sent) > 400
    assert {outcome for *_, outcome in sent} == {
        "ok",
        "503",
        "429",
        "429-long",
        "403",
        "400",
    }
    slack = 1e-6
    low_interactive = c.INTERACTIVE_PAUSE_SECONDS[0]
    for before, after in itertools.pairwise(sent):
        pause = after[0] - before[1]
        # Never two at once, and the pause between any two requests.
        assert pause >= (low_interactive if after[2] else settings.pause_min) - slack
    background = [item for item in sent if not item[2]]
    for index, (_, finished, _, _, outcome) in enumerate(sent):
        following = [item[0] for item in sent[index + 1 :] if not item[2]]
        if not following:
            continue
        wait = following[0] - finished
        if outcome in ("503", "429"):
            # Backoff: no background request for at least the base delay.
            assert wait >= settings.backoff_base - slack
        if outcome == "429-long":
            assert wait >= 2 * HOUR - slack
        if outcome == "403":
            assert wait >= 2 * settings.breaker_seconds - slack
    # The cap: a background request is only sent while fewer than 40 counted
    # requests lie in the 24 hours before it.
    counted_times = [item[0] for item in sent if item[3]]
    for started, _, _, counted, _ in background:
        if counted:
            earlier = [
                stamp
                for stamp in counted_times
                if started - DAY_SECONDS < stamp < started
            ]
            assert len(earlier) < settings.daily_cap
    # Four failures in a row open the breaker for six hours at least.
    run = 0
    for index, item in enumerate(sent):
        run = run + 1 if item[4] != "ok" else 0
        following = [other[0] for other in sent[index + 1 :] if not other[2]]
        if run >= settings.breaker_threshold and following:
            assert following[0] - item[1] >= settings.breaker_seconds - slack


# --- what the simulations found --------------------------------------------------


@hass_tests
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("status", [503, 429, 404])
async def test_failing_data_endpoint_with_history_pending_is_left_alone(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str, status: int
) -> None:
    await sim.begin()
    await sim.add(sim.entry(method), backfilling_state())
    ckw.data_status = status
    await sim.run_to(3)

    stats = ckw.stats(
        f"{method}: data {status}, token fine, history pending", sim.at(0), sim.at(3)
    )
    # README: "Four failed requests in a row stop them for 6 to 9 hours."
    # Even the known gap (the daily update and its retry, 18 per 24 hours)
    # would pass here.
    assert stats.max_per_day <= 18


@hass_tests
@pytest.mark.parametrize(
    ("method", "refusal"), [(A, "400"), (B, "400"), (A, "too big")]
)
async def test_history_range_that_ckw_always_refuses_is_given_up(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str, refusal: str
) -> None:
    await sim.begin()
    coordinator = await sim.add(sim.entry(method), backfilling_state())
    if refusal == "400":
        ckw.oldest_day = START.date() - timedelta(days=200)
    else:
        ckw.max_days = 0
    await sim.run_to(4)

    ckw.stats(
        f"{method}: history range always refused ({refusal})", sim.at(0), sim.at(4)
    )
    stats = ckw.stats(f"{method}: the same, days 3 and 4 only", sim.at(2), sim.at(4))
    if refusal == "400":
        assert coordinator.state["daily"]["last_outcome"] == "ok"
    # Two days after the first refusal a handful of requests a day would be
    # plenty: the daily update, its retry, perhaps one more look at the range.
    assert stats.max_capped_per_day <= 6
    # A refused range of the history is asked for again about a day later,
    # not after the few minutes between two history requests.
    history = [
        (stamp, start, end)
        for stamp, start, end in ckw.asked
        if end < START.date() - timedelta(days=30)
    ]
    again = [
        later - earlier
        for (earlier, *first), (later, *second) in itertools.combinations(history, 2)
        if first == second
    ]
    assert again
    assert min(again) >= 20 * HOUR
    if refusal == "400":
        # Three times in all, then the history ends there.
        refused = [start for _, start, _ in history if start < ckw.oldest_day]
        assert len(refused) == 3
        assert coordinator.state["backfill"]["exhausted"]


@hass_tests
@pytest.mark.parametrize("method", METHODS)
async def test_refused_rest_of_the_window_is_given_up_too(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str
) -> None:
    """Three days per request, a re-import window of seven.

    The daily update fetches the newest three days; the four before them go
    to the history timer, newly every day. CKW refuses the oldest of them. A
    new day must not make the count of refusals start over.
    """
    await sim.begin()
    coordinator = await sim.add(
        sim.entry(method, {c.CONF_CHUNK_DAYS: 3}), steady_state()
    )
    # The first update, tomorrow, looks back as far as the day before this.
    ckw.oldest_day = START.date() - timedelta(days=5)
    await sim.run_to(9)

    ckw.stats(f"{method}: rest of the window refused", sim.at(0), sim.at(9))
    refused = [stamp for stamp, start, _ in ckw.asked if start < ckw.oldest_day]
    assert len(refused) == 3
    assert refused[-1] < sim.at(4)
    assert "catch_up" not in coordinator.state
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    # What CKW does deliver is fetched every day all the same.
    newest = max(end for _, _, end in ckw.asked)
    assert newest == START.date() + timedelta(days=8)
    for day in range(2, 9):
        asked = {
            start + timedelta(days=offset)
            for stamp, start, end in ckw.asked
            if sim.at(day) <= stamp < sim.at(day + 1)
            for offset in range((end - start).days + 1)
        }
        yesterday = START.date() + timedelta(days=day)
        assert {yesterday - timedelta(days=back) for back in range(5)} <= asked


@hass_tests
@pytest.mark.parametrize("method", METHODS)
async def test_wait_named_by_ckw_does_not_end_in_a_sign_in_prompt(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str
) -> None:
    await sim.begin()
    coordinator = await sim.add(sim.entry(method), steady_state())
    ckw.data_status = 429
    ckw.headers = {"Retry-After": "600"}
    # The gateway checks the token before it counts the request.
    ckw.auth_first = True
    await sim.run_to(2)

    ckw.stats(f"{method}: 429 with Retry-After 600", sim.at(0), sim.at(2))
    assert reauth_flows(hass) == []
    assert coordinator.state["daily"]["last_outcome"] == "error"


@hass_tests
@pytest.mark.parametrize("method", METHODS)
async def test_prompt_after_401_from_the_data_api_means_silence(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str
) -> None:
    await sim.begin()
    await sim.add(sim.entry(method), steady_state())
    ckw.data_unauthorized = True
    await sim.run_to(5)

    ckw.stats(f"{method}: data API answers 401, tokens fine", sim.at(0), sim.at(5))
    assert len(reauth_flows(hass)) == 1
    # The first update found out on day 1.
    assert ckw.times(since=sim.at(2)) == []


@hass_tests
async def test_keep_alive_rate_follows_the_session_lifetime_ckw_reports(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    await sim.begin()
    ckw.refresh_lifetime[A] = 1800.0
    await sim.add(sim.entry(A), steady_state())
    await sim.run_to(3)

    stats = ckw.stats(
        "openenergy: session with 30 minutes idle time", sim.at(0), sim.at(3)
    )
    assert stats.min_gap >= c.DEFAULT_PAUSE_MIN
    assert reauth_flows(hass) == []  # the session is kept alive
    # One refresh after 50 to 80 % of the 30 minutes, evenly spaced: 60 to 96
    # a day (measured: 76). That is what keeping such a session alive costs;
    # the README states it. It must not be more, and never a burst.
    assert stats.max_per_day <= 100
    assert ckw.max_in(600, kinds=("token",)) <= 2


@hass_tests
@pytest.mark.parametrize("method", METHODS)
async def test_daily_update_is_not_a_train_of_requests(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, method: str
) -> None:
    ckw.publish_hour = 7
    await sim.begin()
    await sim.add(sim.entry(method, FASTEST))
    await sim.run_to(3)

    stats = ckw.stats(
        f"{method}: fastest options the form accepts", sim.at(0), sim.at(3)
    )
    # What does hold: the pause and the cap as configured.
    assert stats.min_gap >= c.MIN_PAUSE_MIN
    assert stats.max_capped_per_day <= c.MAX_DAILY_CAP
    assert ckw.max_in(300) <= 10
