"""Traffic simulation: every request to CKW over several simulated days.

Home Assistant runs with a frozen clock that is stepped in one-minute ticks.
The limiter's sleeps advance the same clock, so the request timestamps are
what CKW would see. Unless a test asks for the real recorder, the statistics
import is stubbed out (it is tested elsewhere); what is counted is HTTP only.

Scenarios, for each sign-in method: fresh install with full backfill, steady
state, CKW outage, 429 storm, 403, expired session, two entries side by side
and a reload loop.

The last section holds the defects found in review; they are fixed and the
tests now guard against their return.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import itertools
import json
import random
import re
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.errors import CkwTransientError
from custom_components.ckw_energy.limiter import RequestLimiter
from custom_components.ckw_energy.statistics import MeterSummary, StatisticsImporter

from .conftest import GPNR, USER_ID, entry_data
from .portal_fakes import (
    MEASUREMENTS_URL,
    local_rows,
    measurements_payload,
    portal_entry_data,
    portal_point,
)
from .test_init import ENERGY_ID, days_payload, reauth_flows, stored_state

ZURICH = ZoneInfo("Europe/Zurich")
START = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)  # Friday noon in Zurich
MONTH = 30 * 86400
DAY = 86400.0
STEP_SECONDS = 60
SEED = 1

OPENENERGY_DATA = re.compile(r".*/v1/smartmeter/measurement/.*")
METHODS = [c.METHOD_OPENENERGY, c.METHOD_PORTAL]


@dataclass
class Traffic:
    """What the fake CKW saw, and how it is told to answer."""

    data_status: int = 200
    token_status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    requests: list[tuple[float, str]] = field(default_factory=list)
    ranges: list[tuple[date, date]] = field(default_factory=list)
    counter: int = 0
    # Seconds after START at which the login session ends for good, whatever
    # is refreshed in between (None: every refresh reports a fresh 30 days).
    session_end: float | None = None
    # Largest number of days one OpenEnergy request may cover (None: any).
    max_days: int | None = None

    def note(self, kind: str) -> None:
        self.requests.append((dt_util.utcnow().timestamp(), kind))

    def times(self, kind: str | None = None) -> list[float]:
        return [stamp for stamp, what in self.requests if kind in (None, what)]

    def max_in_window(self, seconds: float, kind: str | None = None) -> int:
        """Return the largest number of requests in any window of that length."""
        times = self.times(kind)
        best = start = 0
        for end, stamp in enumerate(times):
            while stamp - times[start] >= seconds:
                start += 1
            best = max(best, end - start + 1)
        return best

    def min_gap(self) -> float:
        times = self.times()
        return min(
            (b - a for a, b in itertools.pairwise(times)),
            default=float("inf"),
        )


def _yesterday() -> date:
    return dt_util.utcnow().astimezone(ZURICH).date() - timedelta(days=1)


def _register(aioclient_mock: AiohttpClientMocker, traffic: Traffic) -> None:
    async def _token(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        traffic.note("token")
        lifetime = float(MONTH)
        if traffic.session_end is not None:
            lifetime = (
                START.timestamp() + traffic.session_end - dt_util.utcnow().timestamp()
            )
        if traffic.token_status != 200 or lifetime <= 0:
            return AiohttpClientMockResponse(
                method,
                url,
                status=400 if lifetime <= 0 else traffic.token_status,
                json={"error": "invalid_grant"},
                headers=traffic.headers,
            )
        traffic.counter += 1
        return AiohttpClientMockResponse(
            method,
            url,
            json={
                "access_token": f"access-{traffic.counter}",
                "refresh_token": f"refresh-{traffic.counter}",
                "token_type": "Bearer",
                "expires_in": 300,
                "refresh_expires_in": int(lifetime),
            },
        )

    def _error(method: str, url: Any) -> AiohttpClientMockResponse | None:
        if traffic.data_status == 200:
            return None
        return AiohttpClientMockResponse(
            method, url, status=traffic.data_status, text="", headers=traffic.headers
        )

    async def _openenergy(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        traffic.note("data")
        if (error := _error(method, url)) is not None:
            return error
        first, last = str(url).split("/measurement/")[1].split("/")[:2]
        start = datetime.strptime(first, "%Y%m%d").replace(tzinfo=UTC).date()
        asked_end = datetime.strptime(last, "%Y%m%d").replace(tzinfo=UTC).date()
        traffic.ranges.append((start, asked_end))
        if (
            traffic.max_days is not None
            and (asked_end - start).days + 1 > traffic.max_days
        ):
            return AiohttpClientMockResponse(
                method,
                url,
                status=400,
                text="response too big, please adjust aggregation or duration",
            )
        end = min(asked_end, _yesterday())
        payload = days_payload(start, end) if end >= start else []
        return AiohttpClientMockResponse(method, url, json=payload)

    async def _portal(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        traffic.note("data")
        if (error := _error(method, url)) is not None:
            return error
        body = data if isinstance(data, dict) else json.loads(data)
        start = date.fromisoformat(body["startDate"])
        asked_end = date.fromisoformat(body["endDate"])
        traffic.ranges.append((start, asked_end))
        end = min(asked_end, _yesterday())
        rows = local_rows(start, end) if end >= start else []
        return AiohttpClientMockResponse(method, url, json=measurements_payload(rows))

    aioclient_mock.post(c.OAUTH_TOKEN_URL, side_effect=_token)
    aioclient_mock.get(OPENENERGY_DATA, side_effect=_openenergy)
    aioclient_mock.post(MEASUREMENTS_URL, side_effect=_portal)


@pytest.fixture
def traffic(
    aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> Iterator[Traffic]:
    """Fake CKW plus a limiter whose sleeps move the simulated clock."""
    traffic = Traffic()
    _register(aioclient_mock, traffic)

    async def _sleep(seconds: float) -> None:
        freezer.tick(seconds)

    with patch("custom_components.ckw_energy.limiter._default_sleep", _sleep):
        yield traffic


@pytest.fixture
def no_import() -> Iterator[None]:
    """Leave the recorder out: only the requests matter."""
    with (
        patch.object(StatisticsImporter, "async_import", AsyncMock()),
        patch.object(
            StatisticsImporter,
            "async_read_summary",
            AsyncMock(return_value=MeterSummary()),
        ),
    ):
        yield


def _entry(method: str, **token_overrides: Any) -> MockConfigEntry:
    now = START.timestamp()
    overrides = {"refresh_expires_at": now + MONTH, **token_overrides}
    if method == c.METHOD_OPENENERGY:
        return MockConfigEntry(
            domain=c.DOMAIN,
            title="CKW Energy (OpenEnergy)",
            unique_id=f"{method}_{USER_ID}",
            data=entry_data(now, **overrides),
        )
    return MockConfigEntry(
        domain=c.DOMAIN,
        title="CKW Energy (myCKW)",
        unique_id=f"{method}_{GPNR}",
        data=portal_entry_data(now, expires_at=now - 10, **overrides),
    )


def _steady_state() -> dict[str, Any]:
    """Progress of an entry whose history is complete; next update tomorrow."""
    today = START.astimezone(ZURICH).date()
    return {
        "daily": {
            "last_attempt_day": today.isoformat(),
            "last_outcome": "ok",
            "is_retry": False,
            "next_run": (START + timedelta(hours=18, minutes=30)).timestamp(),
        },
        "backfill": {
            "next_end": "2024-11-01",
            "target_start": "2024-11-20",
            "empty_days": 0,
            "done": True,
            "exhausted": False,
        },
        "end_exclusive": False,
    }


async def _start(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    entry: MockConfigEntry,
    state: dict[str, Any] | None = None,
) -> Any:
    freezer.move_to(START)
    await hass.config.async_set_time_zone("Europe/Zurich")
    entry.add_to_hass(hass)
    if state is not None:
        key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
        hass_storage[key] = stored_state(entry, state)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data.coordinator
    # Fixed seeds: every run of a scenario sees the same traffic, so a
    # failure can be reproduced.
    coordinator._rng = random.Random(SEED)
    coordinator.limiter._rng = random.Random(SEED + 1000)
    return coordinator


async def _run(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    days: float,
    *,
    flush_recorder: bool = False,
) -> None:
    end = dt_util.utcnow() + timedelta(days=days)
    step = 0
    while dt_util.utcnow() < end:
        freezer.tick(STEP_SECONDS)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        step += 1
        if flush_recorder and step % 60 == 0:
            await async_wait_recording_done(hass)


# --- what must hold (and does) ---------------------------------------------------


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
async def test_fresh_install_with_full_backfill(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
) -> None:
    coordinator = await _start(hass, freezer, hass_storage, _entry(method))
    assert traffic.requests == []  # setup sends nothing

    await _run(hass, freezer, 5)

    # Two years in 7-day chunks: 104 history requests plus the daily ones.
    assert coordinator.state["backfill"]["done"]
    assert 104 <= len(traffic.times("data")) <= 115
    assert traffic.max_in_window(DAY, "data") <= c.DEFAULT_DAILY_CAP
    assert traffic.min_gap() >= c.DEFAULT_PAUSE_MIN
    # A data request and its token refresh, never more, inside a minute.
    assert traffic.max_in_window(60) <= 2
    # Access tokens live 300 s here: at most one refresh per data request,
    # plus the keep-alive.
    assert len(traffic.times("token")) <= len(traffic.times("data")) + 10


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
async def test_steady_state(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
) -> None:
    await _start(hass, freezer, hass_storage, _entry(method), _steady_state())
    await _run(hass, freezer, 4)

    assert len(traffic.times("data")) == 4  # one a day
    assert traffic.max_in_window(DAY, "data") <= 2
    # The daily refresh plus a keep-alive every 12 hours at most.
    assert traffic.max_in_window(DAY, "token") <= 4
    assert traffic.min_gap() >= c.DEFAULT_PAUSE_MIN


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    ("data_status", "token_status", "headers", "most_per_day"),
    [
        pytest.param(503, 503, {}, 6, id="outage"),
        # Token requests succeed here, and a success resets the limiter's
        # failure count, so the daily update and its retry each make three
        # attempts (one token request before them). Two days' updates and
        # retries can fall into one 24-hour window: 4 x 4 requests, plus two
        # keep-alives. (The bound was 14 and failed about one run in ten
        # before the random sources were seeded.)
        pytest.param(503, 200, {}, 18, id="data-outage"),
        pytest.param(429, 200, {}, 18, id="429"),
        pytest.param(429, 200, {"x-ratelimit-reset": "3600000"}, 8, id="429-reset"),
        pytest.param(403, 200, {}, 5, id="403"),
        pytest.param(200, 403, {}, 2, id="token-403"),
    ],
)
async def test_failures_do_not_cause_retry_storms_and_recover(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
    data_status: int,
    token_status: int,
    headers: dict[str, str],
    most_per_day: int,
) -> None:
    traffic.data_status = data_status
    traffic.token_status = token_status
    traffic.headers = headers
    coordinator = await _start(
        hass, freezer, hass_storage, _entry(method), _steady_state()
    )
    await _run(hass, freezer, 4)

    assert traffic.max_in_window(DAY) <= most_per_day
    assert traffic.max_in_window(60) <= 2
    assert traffic.min_gap() >= c.DEFAULT_PAUSE_MIN
    assert reauth_flows(hass) == []

    # CKW recovers: the import comes back by itself.
    traffic.data_status = traffic.token_status = 200
    traffic.headers = {}
    await _run(hass, freezer, 2)
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    assert coordinator.last_update_success


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
async def test_expired_session_asks_once_and_then_stays_quiet(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
) -> None:
    traffic.token_status = 400
    await _start(hass, freezer, hass_storage, _entry(method), _steady_state())
    await _run(hass, freezer, 4)

    assert len(reauth_flows(hass)) == 1
    assert traffic.times("data") == []
    # The keep-alive and the daily update each learn it once.
    assert len(traffic.times("token")) <= 2


@pytest.mark.usefixtures("no_import")
async def test_two_entries_share_one_budget_and_one_pace(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
) -> None:
    first = _entry(c.METHOD_OPENENERGY)
    second = _entry(c.METHOD_PORTAL)
    other_point = portal_point("CH1003600000000000000000000000007")
    second = MockConfigEntry(
        domain=c.DOMAIN,
        title="second",
        unique_id=f"{c.METHOD_PORTAL}_0000002",
        data={**second.data, c.CONF_DELIVERY_POINTS: [other_point.as_dict()]},
    )
    freezer.move_to(START)
    await hass.config.async_set_time_zone("Europe/Zurich")
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert second.state is ConfigEntryState.LOADED

    await _run(hass, freezer, 3)

    assert traffic.max_in_window(DAY, "data") <= c.DEFAULT_DAILY_CAP
    assert traffic.min_gap() >= c.DEFAULT_PAUSE_MIN
    for entry in (first, second):
        assert entry.runtime_data.coordinator.state["daily"]["last_outcome"] == "ok"


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("minutes", [3, 20])
async def test_reload_loop_does_not_multiply_requests(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
    minutes: int,
) -> None:
    entry = _entry(method)
    await _start(hass, freezer, hass_storage, entry)
    for _ in range(int(12 * 60 / minutes)):
        await _run(hass, freezer, minutes / 1440)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert traffic.max_in_window(DAY, "data") <= c.DEFAULT_DAILY_CAP
    assert traffic.min_gap() >= c.DEFAULT_PAUSE_MIN
    assert traffic.max_in_window(60) <= 2


# --- defects found in review (fixed) -------------------------------------------------


@pytest.mark.parametrize("method", METHODS)
async def test_outage_longer_than_the_overlap_leaves_no_hole(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
) -> None:
    state = _steady_state()
    state["daily"]["last_attempt_day"] = "2026-11-19"  # today's update is due
    await _start(hass, freezer, hass_storage, _entry(method), state)
    await _run(hass, freezer, 1, flush_recorder=True)  # imports up to 19 Nov
    traffic.data_status = 503
    await _run(hass, freezer, 12, flush_recorder=True)
    traffic.data_status = 200
    await _run(hass, freezer, 2, flush_recorder=True)

    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=UTC),
        None,
        {ENERGY_ID},
        "hour",
        None,
        {"sum"},
    )
    starts = [row["start"] for row in stats[ENERGY_ID]]
    assert len(starts) > 24 * 7
    gaps = [b - a for a, b in itertools.pairwise(starts) if b - a > 3600]
    assert gaps == []


@pytest.mark.usefixtures("no_import")
@pytest.mark.parametrize("method", METHODS)
async def test_keep_alive_does_not_bunch_up_before_an_absolute_session_end(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
    method: str,
) -> None:
    end = 3 * DAY
    traffic.session_end = end
    entry = _entry(method, refresh_expires_at=START.timestamp() + end)
    await _start(hass, freezer, hass_storage, entry, _steady_state())
    await _run(hass, freezer, 3.5)

    assert len(reauth_flows(hass)) == 1
    before_end = [end - (stamp - START.timestamp()) for stamp in traffic.times("token")]
    # Refreshing cannot extend this session; one refresh in its last hour is
    # already more than needed.
    assert len([left for left in before_end if 0 < left < 3600]) <= 1


@pytest.mark.usefixtures("no_import")
async def test_daily_update_keeps_its_budget_when_chunks_shrink(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    traffic: Traffic,
) -> None:
    """Noon: the backfill starts. 06:30 next morning: the daily update is due."""
    traffic.max_days = 1
    state = _steady_state()
    state["chunk_days"] = 1  # learned from "response too big"
    state["backfill"] = {
        "next_end": "2026-11-12",
        "target_start": "2024-11-20",
        "empty_days": 0,
        "done": False,
        "exhausted": False,
    }
    coordinator = await _start(
        hass, freezer, hass_storage, _entry(c.METHOD_OPENENERGY), state
    )
    # Until 07:00 local, before the earliest possible retry of the daily update.
    await _run(hass, freezer, 19 / 24)

    assert traffic.max_in_window(DAY, "data") <= c.DEFAULT_DAILY_CAP  # holds
    assert coordinator.state["daily"]["last_attempt_day"] == "2026-11-21"
    assert coordinator.state["daily"]["last_outcome"] == "ok"


async def test_interactive_request_does_not_wait_out_a_background_backoff() -> None:
    now = [1_000_000.0]
    waited: list[float] = []
    in_backoff = asyncio.Event()
    release = asyncio.Event()

    async def _sleep(seconds: float) -> None:
        if seconds >= 60:  # the backoff of the background request
            in_backoff.set()
            await release.wait()
        waited.append(seconds)
        now[0] += seconds

    limiter = RequestLimiter(clock=lambda: now[0], sleep=_sleep, rng=random.Random(1))
    attempts = 0

    async def _failing_once() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CkwTransientError("503")
        return "background"

    async def _interactive() -> str:
        return "interactive"

    background = asyncio.create_task(limiter.call(_failing_once))
    await in_backoff.wait()
    interactive = asyncio.create_task(limiter.call(_interactive, interactive=True))
    for _ in range(5):
        await asyncio.sleep(0)
    try:
        assert interactive.done()
    finally:
        release.set()
        assert await background == "background"
        assert await interactive == "interactive"
