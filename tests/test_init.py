"""Setup, schedule, import, sensors and diagnostics with Home Assistant running.

HTTP is mocked, time is frozen, the limiter's pauses are instant. Randomised
times are read back from the stored schedule, so no test depends on a seed.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
import json
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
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
from custom_components.ckw_energy.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ckw_energy.errors import (
    CkwForbiddenError,
    CkwTransientError,
)
from custom_components.ckw_energy.throttle import async_get_limiter

from .conftest import (
    ACCESS_TOKEN,
    CLIENT_ID,
    GPNR,
    POINT_CONSUMPTION,
    POINT_RETURN,
    REFRESH_TOKEN,
    USER_ID,
    entry_data,
    measurement_payload,
    measurement_url,
)

ZURICH = ZoneInfo("Europe/Zurich")
NOW = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)  # Friday noon in Zurich
TODAY = date(2026, 11, 20)
YESTERDAY = date(2026, 11, 19)
ENERGY_ID = "ckw_energy:000001_energy_consumption"
COST_ID = "ckw_energy:000001_energy_cost"
# The daily update asks for yesterday and the six days before it.
DAILY_URL = measurement_url("20261113", "20261119")
MONTH = 30 * 86400

pytestmark = pytest.mark.usefixtures("no_sleep")


def days_payload(
    first: date, last: date, *, drop_last_quarters: int = 0, energy: float = 0.25
) -> list[dict[str, Any]]:
    """Return 15-minute rows covering the local days first..last completely."""
    start = datetime(first.year, first.month, first.day, tzinfo=ZURICH).astimezone(UTC)
    nxt = last + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=ZURICH).astimezone(UTC)
    count = int((end - start).total_seconds() // 900) - drop_last_quarters
    return measurement_payload(start, count, energy=energy)


def token_answer(number: int = 1, refresh_expires_in: int = MONTH) -> dict[str, Any]:
    return {
        "access_token": f"new-access-{number}",
        "refresh_token": f"new-refresh-{number}",
        "token_type": "Bearer",
        "expires_in": 300,
        "refresh_expires_in": refresh_expires_in,
    }


def stored_state(entry: MockConfigEntry, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": c.STORAGE_VERSION,
        "minor_version": 1,
        "key": c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id),
        "data": data,
    }


def daily_done_state() -> dict[str, Any]:
    """Progress of an entry whose daily update already ran today."""
    return {
        "daily": {
            "last_attempt_day": TODAY.isoformat(),
            "last_outcome": "ok",
            "is_retry": False,
            "next_run": (NOW + timedelta(hours=19)).timestamp(),
        }
    }


@pytest.fixture
async def entry(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """Return an OpenEnergy entry, added but not yet set up, at a frozen time."""
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Zurich")
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        title="CKW Energy (OpenEnergy)",
        unique_id=f"{c.METHOD_OPENENERGY}_{USER_ID}",
        data=entry_data(NOW.timestamp(), refresh_expires_at=NOW.timestamp() + MONTH),
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry.runtime_data.coordinator


async def advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, when: datetime
) -> None:
    """Move the clock, fire every timer that is due and let the work finish."""
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def next_run(coordinator: Any) -> datetime:
    return datetime.fromtimestamp(coordinator.state["daily"]["next_run"], tz=UTC)


async def read_sums(hass: HomeAssistant, statistic_id: str) -> list[float]:
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return [row["sum"] for row in stats.get(statistic_id, [])]


def state_of(hass: HomeAssistant, unique_id: str) -> Any:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", c.DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return hass.states.get(entity_id)


def measurement_calls(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [
        str(call[1]).rsplit("/measurement/", 1)[1]
        for call in aioclient_mock.mock_calls
        if "/measurement/" in str(call[1])
    ]


def token_calls(aioclient_mock: AiohttpClientMocker) -> list[Any]:
    return [
        call for call in aioclient_mock.mock_calls if str(call[1]) == c.OAUTH_TOKEN_URL
    ]


def recorded_timers(coordinator: Any) -> list[tuple[str, datetime]]:
    """Record every timer the coordinator sets from now on: (name, due time)."""
    seen: list[tuple[str, datetime]] = []
    original = coordinator._set_timer

    def _set_timer(name: str, when: datetime, action: Any) -> None:
        seen.append((name, when))
        original(name, when, action)

    coordinator._set_timer = _set_timer
    return seen


def reauth_flows(hass: HomeAssistant) -> list[Any]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


# --- setup --------------------------------------------------------------------


async def test_setup_sends_nothing_to_ckw(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    coordinator = await setup(hass, entry)

    assert aioclient_mock.call_count == 0
    # The first update is soon, but not instantly.
    delay = (next_run(coordinator) - NOW).total_seconds()
    assert 30.0 <= delay <= 120.0
    assert "backfill" not in coordinator.state


async def test_sensors_exist_without_state_class_and_without_the_metering_point(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    # Two per delivery point, the session end and the request pause.
    assert len(entities) == 6

    for entity in entities:
        state = hass.states.get(entity.entity_id)
        assert state is not None
        assert "state_class" not in state.attributes
        for secret in (POINT_CONSUMPTION, POINT_CONSUMPTION[:-6], USER_ID, CLIENT_ID):
            assert secret not in entity.entity_id
            assert secret not in entity.unique_id
            assert secret not in state.name

    assert state_of(hass, "000001_last_measurement").state == "unknown"
    assert state_of(hass, "000001_last_day_energy").state == "unknown"
    assert state_of(hass, "000002_last_day_energy") is not None
    session = state_of(hass, f"{entry.entry_id}_session_expires")
    assert session.state == (NOW + timedelta(seconds=MONTH)).isoformat()
    assert registry.async_get(session.entity_id).entity_category == "diagnostic"


async def test_unknown_method_fails_setup_cleanly(
    recorder_mock: Recorder, hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entry = MockConfigEntry(
        domain=c.DOMAIN, data={**entry_data(), c.CONF_METHOD: "carrier-pigeon"}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR


# --- daily update -------------------------------------------------------------


async def test_daily_update_imports_and_plans_tomorrow(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))
    coordinator = await setup(hass, entry)
    first_run = next_run(coordinator)

    await advance(hass, freezer, first_run)

    assert measurement_calls(aioclient_mock) == ["20261113/20261119/minutes"]
    assert aioclient_mock.mock_calls[0][3]["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert token_calls(aioclient_mock) == []

    energy = await read_sums(hass, ENERGY_ID)
    assert len(energy) == 7 * 24
    assert energy[-1] == pytest.approx(7 * 24 * 1.0)
    assert (await read_sums(hass, COST_ID))[-1] == pytest.approx(7 * 24 * 0.2)

    measured = state_of(hass, "000001_last_measurement")
    assert measured.state == "2026-11-19T23:00:00+00:00"
    last_day = state_of(hass, "000001_last_day_energy")
    assert float(last_day.state) == pytest.approx(24.0)
    assert last_day.attributes["day"] == "2026-11-19"
    assert last_day.attributes["unit_of_measurement"] == "kWh"

    daily = coordinator.state["daily"]
    assert daily["last_attempt_day"] == "2026-11-20"
    assert daily["last_outcome"] == "ok"
    assert daily["is_retry"] is False
    tomorrow = next_run(coordinator).astimezone(ZURICH)
    assert tomorrow.date() == date(2026, 11, 21)
    assert 5 <= tomorrow.hour < 9

    # The history backfill starts where the daily window ends, newest first.
    backfill = coordinator.state["backfill"]
    assert backfill["next_end"] == "2026-11-12"
    assert backfill["target_start"] == "2024-11-20"
    assert backfill["done"] is False


async def test_progress_is_persisted_and_survives_a_restart(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    planned = next_run(coordinator)
    key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
    assert hass_storage[key]["data"]["daily"]["next_run"] == planned.timestamp()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restarted = entry.runtime_data.coordinator

    assert restarted is not coordinator
    assert next_run(restarted) == planned
    assert restarted.state["backfill"]["next_end"] == "2026-11-12"
    # Restarting did not cost a request.
    assert len(measurement_calls(aioclient_mock)) == 1
    # What was imported shows up again right away.
    assert state_of(hass, "000001_last_day_energy").attributes["day"] == "2026-11-19"


async def test_update_missed_while_home_assistant_was_off_catches_up_gently(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    state = daily_done_state()
    state["daily"]["last_attempt_day"] = "2026-11-19"
    state["daily"]["next_run"] = (NOW - timedelta(hours=5)).timestamp()
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, state
    )
    coordinator = await setup(hass, entry)
    delay = (next_run(coordinator) - NOW).total_seconds()
    assert 60.0 <= delay <= 300.0
    assert aioclient_mock.call_count == 0


async def test_yesterday_missing_means_one_retry_later_the_same_day(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    # No history wanted, so the backfill stays out of the picture.
    hass.config_entries.async_update_entry(entry, options={c.CONF_HISTORY_DAYS: 0})
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    # CKW has not published yesterday yet: data ends with the day before.
    aioclient_mock.get(
        DAILY_URL, json=days_payload(date(2026, 11, 13), date(2026, 11, 18))
    )
    coordinator = await setup(hass, entry)
    first_run = next_run(coordinator)
    await advance(hass, freezer, first_run)

    daily = coordinator.state["daily"]
    assert daily["last_outcome"] == "incomplete"
    assert daily["is_retry"] is True
    retry = next_run(coordinator)
    assert timedelta(hours=2) <= retry - first_run <= timedelta(hours=8)
    assert retry.astimezone(ZURICH).date() == TODAY
    assert len(await read_sums(hass, ENERGY_ID)) == 6 * 24

    # The retry still finds nothing new: no second retry, tomorrow it is.
    await advance(hass, freezer, retry)
    assert len(measurement_calls(aioclient_mock)) == 2
    assert coordinator.state["daily"]["is_retry"] is False
    assert next_run(coordinator).astimezone(ZURICH).date() == date(2026, 11, 21)


async def test_retry_that_finds_yesterday_completes_the_day(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    # No history wanted, so the backfill stays out of the picture.
    hass.config_entries.async_update_entry(entry, options={c.CONF_HISTORY_DAYS: 0})
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        DAILY_URL, json=days_payload(date(2026, 11, 13), date(2026, 11, 18))
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    aioclient_mock.clear_requests()
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))

    await advance(hass, freezer, next_run(coordinator))

    assert coordinator.state["daily"]["last_outcome"] == "ok"
    energy = await read_sums(hass, ENERGY_ID)
    # Six days were imported twice, yet counted once.
    assert len(energy) == 7 * 24
    assert energy[-1] == pytest.approx(7 * 24 * 1.0)


async def test_incomplete_last_hour_is_not_imported(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(
        DAILY_URL,
        json=days_payload(date(2026, 11, 13), YESTERDAY, drop_last_quarters=1),
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    assert len(await read_sums(hass, ENERGY_ID)) == 7 * 24 - 1
    assert coordinator.state["daily"]["last_outcome"] == "incomplete"


async def test_server_error_is_retried_by_the_limiter_and_then_succeeds(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    no_sleep: list[float],
) -> None:
    answers = iter([503, 200])
    payload = days_payload(date(2026, 11, 13), YESTERDAY)

    async def answer(method: str, url: Any, data: Any) -> Any:
        return _response(url, next(answers), payload)

    aioclient_mock.get(DAILY_URL, side_effect=answer)
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    assert len(measurement_calls(aioclient_mock)) == 2
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    # One backoff of at least a minute between the two attempts.
    assert [pause for pause in no_sleep if pause >= 60.0]


async def test_403_pauses_everything_and_the_update_fails_quietly(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(DAILY_URL, status=403)
    coordinator = await setup(hass, entry)
    first_run = next_run(coordinator)
    await advance(hass, freezer, first_run)

    limiter = await async_get_limiter(hass)
    assert limiter.blocked_reason == "forbidden"
    assert limiter.blocked_until - first_run.timestamp() >= 12 * 3600
    assert coordinator.last_update_success is False
    assert coordinator.state["daily"]["last_outcome"] == "error"
    assert reauth_flows(hass) == []
    # Sensors stay available: what was imported before is still true.
    assert state_of(hass, "000001_last_day_energy").state != "unavailable"

    # The retry later that day is not sent at all.
    await advance(hass, freezer, next_run(coordinator))
    assert len(measurement_calls(aioclient_mock)) == 1
    assert "backfill" not in coordinator.state


async def test_range_too_large_halves_the_chunk_size(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        DAILY_URL,
        status=400,
        json={
            "message": "response too big, please adjust aggregation or duration"
            " accordingly"
        },
    )
    aioclient_mock.get(
        measurement_url("20261117", "20261119"),
        json=days_payload(date(2026, 11, 17), YESTERDAY),
    )
    aioclient_mock.get(
        measurement_url("20261114", "20261116"),
        json=days_payload(date(2026, 11, 14), date(2026, 11, 16)),
    )
    aioclient_mock.get(
        measurement_url("20261113", "20261113"),
        json=days_payload(date(2026, 11, 13), date(2026, 11, 13)),
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    assert coordinator.state["chunk_days"] == 3
    assert coordinator.state["daily"]["last_outcome"] == "error"

    # The update itself sends one request, for the newest days ...
    await advance(hass, freezer, next_run(coordinator))
    assert measurement_calls(aioclient_mock) == [
        "20261113/20261119/minutes",
        "20261117/20261119/minutes",
    ]
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    # ... and the rest of the re-import window follows at the pace of the
    # history import, minutes apart (here as the first step of the history,
    # which starts right below what the update fetched).
    assert coordinator.state["backfill"]["next_end"] == "2026-11-16"
    await advance(hass, freezer, dt_util.utcnow() + timedelta(minutes=12, seconds=5))
    assert measurement_calls(aioclient_mock)[2:] == ["20261114/20261116/minutes"]
    assert coordinator.state["backfill"]["next_end"] == "2026-11-13"
    assert len(await read_sums(hass, ENERGY_ID)) == 6 * 24


async def test_expired_access_token_is_refreshed_and_the_rotation_is_stored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(
            NOW.timestamp(),
            expires_at=NOW.timestamp() - 10,
            refresh_expires_at=NOW.timestamp() + MONTH,
        ),
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    (call,) = token_calls(aioclient_mock)
    assert call[2]["grant_type"] == "refresh_token"
    assert call[2]["refresh_token"] == REFRESH_TOKEN
    assert call[2]["client_id"] == CLIENT_ID
    assert "client_secret" not in call[2]
    measurement = next(
        call for call in aioclient_mock.mock_calls if "/measurement/" in str(call[1])
    )
    assert measurement[3]["authorization"] == "Bearer new-access-1"

    # The rotated refresh token is in the config entry, and the entry was not
    # reloaded because of it.
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "new-refresh-1"
    assert entry.data[c.CONF_TOKEN]["access_token"] == "new-access-1"
    assert entry.runtime_data.coordinator is coordinator


async def test_rejected_refresh_starts_reauth(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(NOW.timestamp(), expires_at=NOW.timestamp() - 10),
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    coordinator = await setup(hass, entry)
    first_run = next_run(coordinator)
    await advance(hass, freezer, first_run)

    (flow,) = reauth_flows(hass)
    assert flow["context"]["entry_id"] == entry.entry_id
    assert measurement_calls(aioclient_mock) == []
    # No retry today; the next look is in tomorrow's window.
    assert coordinator.state["daily"]["last_outcome"] == "auth"
    assert coordinator.state["daily"]["is_retry"] is False
    assert next_run(coordinator).astimezone(ZURICH).date() == TODAY + timedelta(days=1)


async def test_closed_sign_in_prompt_comes_back_the_next_day_without_requests(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The user closes the prompt, or the sign-in ends in an abort.

    Home Assistant removes the prompt with the flow. The entry must not stay
    loaded and silent for good: the daily timer goes on and asks again. The
    refresh token CKW has rejected is not sent a second time.
    """
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Zurich")
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(NOW.timestamp(), expires_at=NOW.timestamp() - 10),
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    (flow,) = reauth_flows(hass)
    assert len(token_calls(aioclient_mock)) == 1

    for _ in range(3):
        hass.config_entries.flow.async_abort(flow["flow_id"])
        await hass.async_block_till_done()
        assert reauth_flows(hass) == []

        await advance(hass, freezer, next_run(coordinator))
        (flow,) = reauth_flows(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert len(token_calls(aioclient_mock)) == 1
    assert measurement_calls(aioclient_mock) == []


async def test_session_that_ran_out_starts_reauth_without_a_request(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(
            NOW.timestamp(),
            expires_at=NOW.timestamp() - 10,
            refresh_expires_at=NOW.timestamp() - 5,
        ),
    )
    entry.add_to_hass(hass)
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    assert len(reauth_flows(hass)) == 1
    assert aioclient_mock.call_count == 0


async def test_keep_alive_refreshes_at_a_fraction_of_the_session_lifetime(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        # The session ends in 30 minutes unless it is refreshed.
        data=entry_data(NOW.timestamp(), refresh_expires_at=NOW.timestamp() + 1800),
    )
    entry.add_to_hass(hass)
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer(refresh_expires_in=1800))
    coordinator = await setup(hass, entry)

    # 50-80 % of 30 minutes: nothing before 15 minutes ...
    await advance(hass, freezer, NOW + timedelta(minutes=14, seconds=50))
    assert token_calls(aioclient_mock) == []
    # ... and done by 24 minutes.
    refreshed_by = NOW + timedelta(minutes=24, seconds=5)
    await advance(hass, freezer, refreshed_by)
    assert len(token_calls(aioclient_mock)) == 1
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "new-refresh-1"
    assert entry.runtime_data.coordinator is coordinator

    # The sensor follows the new session end.
    session = state_of(hass, f"{entry.entry_id}_session_expires")
    expires = datetime.fromisoformat(session.state)
    assert timedelta(minutes=29) <= expires - refreshed_by <= timedelta(minutes=30)

    # The next refresh is planned from the new lifetime, not sooner.
    await advance(hass, freezer, refreshed_by + timedelta(minutes=5))
    assert len(token_calls(aioclient_mock)) == 1
    await advance(hass, freezer, refreshed_by + timedelta(minutes=25))
    assert len(token_calls(aioclient_mock)) == 2
    # Keeping the session alive never uses the data budget.
    assert (await async_get_limiter(hass)).data_requests_last_day() == 0


async def test_keep_alive_is_at_most_twelve_hours_apart_for_a_long_session(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    await setup(hass, entry)
    await advance(hass, freezer, NOW + timedelta(hours=11, minutes=59))
    assert token_calls(aioclient_mock) == []
    await advance(hass, freezer, NOW + timedelta(hours=12, seconds=5))
    assert len(token_calls(aioclient_mock)) == 1


async def test_keep_alive_rejected_starts_reauth(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    await setup(hass, entry)
    await advance(hass, freezer, NOW + timedelta(hours=12, seconds=5))
    assert len(reauth_flows(hass)) == 1
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == REFRESH_TOKEN


async def test_failed_keep_alive_waits_ten_minutes_and_lets_a_short_session_end(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The keep-alive never comes back sooner than its shortest interval.

    Here that is later than the end of the session: it is left to end, and
    the prompt to sign in appears without another request.
    """
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(NOW.timestamp(), refresh_expires_at=NOW.timestamp() + 1800),
    )
    entry.add_to_hass(hass)
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, status=500)
    coordinator = await setup(hass, entry)
    timers = recorded_timers(coordinator)

    # Due after 15 to 24 minutes; the limiter tries three times.
    failed_at = NOW + timedelta(minutes=24, seconds=5)
    await advance(hass, freezer, failed_at)
    assert len(token_calls(aioclient_mock)) == 3
    assert timers == [("keepalive", failed_at + timedelta(seconds=600))]

    await advance(hass, freezer, failed_at + timedelta(seconds=590))
    assert len(token_calls(aioclient_mock)) == 3
    assert reauth_flows(hass) == []
    await advance(hass, freezer, failed_at + timedelta(seconds=605))
    assert len(token_calls(aioclient_mock)) == 3
    assert len(reauth_flows(hass)) == 1


async def test_update_entity_does_not_fetch_from_ckw(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """`homeassistant.update_entity` must not be a way to send requests."""
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))
    assert await async_setup_component(hass, "homeassistant", {})
    await setup(hass, entry)
    registry = er.async_get(hass)
    entity_ids = [
        entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    ]
    assert len(entity_ids) == 6

    for _ in range(3):
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": entity_ids}, blocking=True
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    assert aioclient_mock.call_count == 0


# --- history backfill ---------------------------------------------------------


def backfill_state(**overrides: Any) -> dict[str, Any]:
    state = daily_done_state()
    state["backfill"] = {
        "next_end": "2026-11-12",
        "target_start": "2026-10-20",
        "empty_days": 0,
        "done": False,
        "exhausted": False,
        **overrides,
    }
    return state


async def start_with_backfill(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    state: dict[str, Any],
    options: dict[str, Any] | None = None,
) -> Any:
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, state
    )
    if options is not None:
        hass.config_entries.async_update_entry(entry, options=options)
    return await setup(hass, entry)


async def test_backfill_fetches_one_chunk_per_wake_up_newest_first(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 12)),
    )
    aioclient_mock.get(
        measurement_url("20261030", "20261105"),
        json=days_payload(date(2026, 10, 30), date(2026, 11, 5), energy=0.5),
    )
    coordinator = await start_with_backfill(hass, entry, hass_storage, backfill_state())

    # Nothing during the first minutes: the gap is 4 to 12 minutes.
    await advance(hass, freezer, NOW + timedelta(minutes=3, seconds=50))
    assert measurement_calls(aioclient_mock) == []

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert measurement_calls(aioclient_mock) == ["20261106/20261112/minutes"]
    assert coordinator.state["backfill"]["next_end"] == "2026-11-05"
    # The answer included the end day, so CKW's end date is inclusive.
    assert coordinator.state["end_exclusive"] is False
    key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
    assert hass_storage[key]["data"]["backfill"]["next_end"] == "2026-11-05"

    # Exactly one more chunk after the next gap, never two at once.
    await advance(hass, freezer, NOW + timedelta(minutes=24, seconds=10))
    assert measurement_calls(aioclient_mock) == [
        "20261106/20261112/minutes",
        "20261030/20261105/minutes",
    ]
    assert coordinator.state["backfill"]["next_end"] == "2026-10-29"

    energy = await read_sums(hass, ENERGY_ID)
    assert len(energy) == 14 * 24
    # Older, larger values sit in front; the total counts every hour once.
    assert energy[7 * 24 - 1] == pytest.approx(7 * 24 * 2.0)
    assert energy[-1] == pytest.approx(7 * 24 * 2.0 + 7 * 24 * 1.0)


async def test_backfill_finds_out_that_the_end_date_is_exclusive(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    # Asked for 6..12 November, the answer stops with the 11th.
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 11)),
    )
    aioclient_mock.get(
        measurement_url("20261106", "20261113"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 12)),
    )
    coordinator = await start_with_backfill(hass, entry, hass_storage, backfill_state())
    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert coordinator.state["end_exclusive"] is True
    # The missing day is not skipped.
    assert coordinator.state["backfill"]["next_end"] == "2026-11-12"

    await advance(hass, freezer, NOW + timedelta(minutes=24, seconds=10))
    assert measurement_calls(aioclient_mock)[-1] == "20261106/20261113/minutes"
    assert coordinator.state["backfill"]["next_end"] == "2026-11-05"
    assert len(await read_sums(hass, ENERGY_ID)) == 7 * 24


async def test_backfill_stops_at_the_target(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261110", "20261112"),
        json=days_payload(date(2026, 11, 10), date(2026, 11, 12)),
    )
    # The target follows the "History to import" option: ten days back.
    coordinator = await start_with_backfill(
        hass,
        entry,
        hass_storage,
        backfill_state(target_start="2024-11-20"),
        {c.CONF_HISTORY_DAYS: 10},
    )
    assert coordinator.state["backfill"]["target_start"] == "2026-11-10"
    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert coordinator.state["backfill"]["done"] is True
    assert coordinator.state["backfill"]["exhausted"] is False

    await advance(hass, freezer, NOW + timedelta(hours=2))
    assert len(measurement_calls(aioclient_mock)) == 1


async def test_rejected_refresh_during_the_history_import_starts_reauth(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    recorder_mock: Recorder,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The history timer finds the dead session: prompt, and it rests."""
    freezer.move_to(NOW)
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        data=entry_data(
            NOW.timestamp(),
            expires_at=NOW.timestamp() - 10,
            refresh_expires_at=NOW.timestamp() + MONTH,
        ),
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    state = backfill_state()
    # Keep the daily update out of this test.
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    coordinator = await start_with_backfill(hass, entry, hass_storage, state)
    timers = recorded_timers(coordinator)

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))

    (flow,) = reauth_flows(hass)
    assert flow["context"]["entry_id"] == entry.entry_id
    assert len(token_calls(aioclient_mock)) == 1
    assert measurement_calls(aioclient_mock) == []
    # No further history timer, and nothing more is sent.
    assert timers == []
    await advance(hass, freezer, NOW + timedelta(hours=11))
    assert aioclient_mock.call_count == 1
    assert len(reauth_flows(hass)) == 1


def with_supply_start(entry: MockConfigEntry, *starts: str | None) -> dict[str, Any]:
    """Return the entry's data with these supply starts, one per delivery point."""
    points = [
        {**point, "supply_start": start}
        for point, start in zip(entry.data[c.CONF_DELIVERY_POINTS], starts, strict=True)
    ]
    return {**entry.data, c.CONF_DELIVERY_POINTS: points}


async def test_backfill_does_not_ask_for_days_before_the_supply_began(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(
        entry, data=with_supply_start(entry, "2026-11-10", "2026-11-08")
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261108", "20261112"),
        json=days_payload(date(2026, 11, 8), date(2026, 11, 12)),
    )
    state = backfill_state(target_start="2024-11-20")
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    coordinator = await start_with_backfill(hass, entry, hass_storage, state)
    # The earliest start of any delivery point, not two years back.
    assert coordinator.state["backfill"]["target_start"] == "2026-11-08"

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert coordinator.state["backfill"]["done"] is True
    assert coordinator.state["backfill"]["exhausted"] is False
    await advance(hass, freezer, NOW + timedelta(hours=2))
    assert measurement_calls(aioclient_mock) == ["20261108/20261112/minutes"]


async def test_supply_start_limits_the_history_only_when_every_point_has_one(
    hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any]
) -> None:
    hass.config_entries.async_update_entry(
        entry, data=with_supply_start(entry, "2026-11-08", None)
    )
    coordinator = await start_with_backfill(
        hass, entry, hass_storage, backfill_state(target_start="2026-01-01")
    )
    assert coordinator.state["backfill"]["target_start"] == "2024-11-20"


async def test_failed_history_request_is_asked_again_much_later_than_the_usual_gap(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A timeout or a server error: four times the gap of 4 to 12 minutes."""
    state = backfill_state()
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    coordinator = await start_with_backfill(hass, entry, hass_storage, state)
    timers = recorded_timers(coordinator)
    fired_at = NOW + timedelta(minutes=12, seconds=5)

    with patch.object(
        coordinator.backend, "async_fetch", AsyncMock(side_effect=CkwTransientError())
    ) as fetch:
        await advance(hass, freezer, fired_at)

    assert fetch.await_count == 1
    ((name, when),) = timers
    assert name == "backfill"
    assert 4 * 240.0 <= (when - fired_at).total_seconds() <= 4 * 720.0
    assert coordinator.state["backfill"]["next_end"] == "2026-11-12"


async def test_history_request_the_limiter_holds_back_waits_for_the_time_it_names(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """With the circuit breaker open the timer sleeps until it closes."""
    state = backfill_state()
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    coordinator = await start_with_backfill(hass, entry, hass_storage, state)
    limiter = await async_get_limiter(hass)

    async def forbidden() -> None:
        raise CkwForbiddenError("403")

    with pytest.raises(CkwForbiddenError):
        await limiter.call(forbidden)
    blocked_until = limiter.blocked_until
    assert blocked_until is not None
    timers = recorded_timers(coordinator)

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))

    ((name, when),) = timers
    assert name == "backfill"
    assert 240.0 <= when.timestamp() - blocked_until <= 720.0
    assert aioclient_mock.call_count == 0


async def test_backfill_with_one_day_per_request_survives_a_short_hole(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Empty days are counted, not empty requests: three are no reason to stop."""
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    for day in (12, 11, 10):
        aioclient_mock.get(measurement_url(f"202611{day}", f"202611{day}"), json=[])
    aioclient_mock.get(
        measurement_url("20261109", "20261109"),
        json=days_payload(date(2026, 11, 9), date(2026, 11, 9)),
    )
    state = backfill_state(target_start="2026-11-09") | {"end_exclusive": False}
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    coordinator = await start_with_backfill(
        hass,
        entry,
        hass_storage,
        state,
        {c.CONF_CHUNK_DAYS: 1, c.CONF_HISTORY_DAYS: 11},
    )
    for step in range(1, 4):
        await advance(hass, freezer, NOW + timedelta(minutes=12 * step, seconds=5))
    assert coordinator.state["backfill"]["empty_days"] == 3
    assert coordinator.state["backfill"]["done"] is False

    await advance(hass, freezer, NOW + timedelta(minutes=48, seconds=5))
    assert len(measurement_calls(aioclient_mock)) == 4
    assert coordinator.state["backfill"]["empty_days"] == 0
    assert coordinator.state["backfill"]["done"] is True
    assert coordinator.state["backfill"]["exhausted"] is False
    assert len(await read_sums(hass, ENERGY_ID)) == 24


async def test_backfill_gives_up_after_three_empty_weeks(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    for start, end in (
        ("20261106", "20261112"),
        ("20261030", "20261105"),
        ("20261023", "20261029"),
    ):
        aioclient_mock.get(measurement_url(start, end), json=[])
    coordinator = await start_with_backfill(
        hass,
        entry,
        hass_storage,
        backfill_state(target_start="2025-01-01") | {"end_exclusive": False},
    )
    for step in range(1, 6):
        await advance(hass, freezer, NOW + timedelta(minutes=12 * step, seconds=5))
    assert len(measurement_calls(aioclient_mock)) == 3
    assert coordinator.state["backfill"]["empty_days"] == 21
    assert coordinator.state["backfill"]["done"] is True
    assert coordinator.state["backfill"]["exhausted"] is True


async def test_backfill_leaves_budget_for_the_daily_update(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 12)),
    )
    # 38 of the 40 requests of the last 24 hours are used. Two are left, and
    # two are what the daily update and its retry need (one request each).
    used = [NOW.timestamp() - 3600 - index for index in range(38)]
    hass_storage[c.STORAGE_KEY_LIMITER] = {
        "version": c.STORAGE_VERSION,
        "minor_version": 1,
        "key": c.STORAGE_KEY_LIMITER,
        "data": {"data_requests": used, "blocked_until": 0, "failures": 0},
    }
    state = backfill_state()
    # Keep the daily update out of this test.
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    await start_with_backfill(hass, entry, hass_storage, state)
    limiter = await async_get_limiter(hass)
    assert limiter.remaining_budget() == 2

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    await advance(hass, freezer, NOW + timedelta(hours=5))
    assert measurement_calls(aioclient_mock) == []

    # Once the old requests leave the 24-hour window, the backfill continues.
    await advance(hass, freezer, NOW + timedelta(hours=23, minutes=13))
    assert "20261106/20261112/minutes" in measurement_calls(aioclient_mock)


async def test_backfill_waits_while_the_circuit_breaker_is_open(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 12)),
    )
    state = backfill_state()
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    await start_with_backfill(hass, entry, hass_storage, state)
    limiter = await async_get_limiter(hass)

    async def forbidden() -> None:
        raise CkwForbiddenError("403")

    with pytest.raises(CkwForbiddenError):
        await limiter.call(forbidden)
    blocked_until = limiter.blocked_until
    assert blocked_until is not None

    await advance(hass, freezer, NOW + timedelta(hours=3))
    assert aioclient_mock.call_count == 0

    await advance(
        hass,
        freezer,
        datetime.fromtimestamp(blocked_until, tz=UTC) + timedelta(minutes=13),
    )
    assert "20261106/20261112/minutes" in measurement_calls(aioclient_mock)


async def test_no_history_wanted_means_no_backfill(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    hass.config_entries.async_update_entry(entry, options={c.CONF_HISTORY_DAYS: 0})
    aioclient_mock.get(DAILY_URL, json=days_payload(date(2026, 11, 13), YESTERDAY))
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    assert "backfill" not in coordinator.state


# --- options, limiter, unload -------------------------------------------------


async def test_options_change_reloads_and_reaches_the_shared_limiter(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    coordinator = await setup(hass, entry)
    limiter = await async_get_limiter(hass)
    assert (limiter.settings.pause_min, limiter.settings.pause_max) == (5.0, 20.0)
    assert limiter.settings.daily_cap == 40

    # Through the options dialog: that is what reloads (OptionsFlowWithReload).
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            c.CONF_PAUSE_MIN: 30,
            c.CONF_PAUSE_MAX: 90,
            c.CONF_DAILY_CAP: 10,
            c.CONF_HISTORY_DAYS: 730,
            c.CONF_BACKFILL_GAP_MIN: 4,
            c.CONF_BACKFILL_GAP_MAX: 12,
            c.CONF_OVERLAP_DAYS: 3,
            c.CONF_CHUNK_DAYS: 7,
            c.CONF_WINDOW_START: "05:00:00",
            c.CONF_WINDOW_END: "09:00:00",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator is not coordinator
    assert entry.runtime_data.coordinator.settings.overlap_days == 3
    assert await async_get_limiter(hass) is limiter
    assert (limiter.settings.pause_min, limiter.settings.pause_max) == (30.0, 90.0)
    assert limiter.settings.daily_cap == 10


async def test_two_entries_share_one_limiter_with_the_strictest_settings(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    other_data = entry_data(NOW.timestamp())
    other_data[c.CONF_DELIVERY_POINTS] = []
    other = MockConfigEntry(
        domain=c.DOMAIN,
        data=other_data,
        options={c.CONF_PAUSE_MIN: 10, c.CONF_PAUSE_MAX: 15, c.CONF_DAILY_CAP: 80},
    )
    other.add_to_hass(hass)
    await setup(hass, entry)
    assert other.state is ConfigEntryState.LOADED
    assert entry.runtime_data.limiter is other.runtime_data.limiter
    settings = entry.runtime_data.limiter.settings
    assert (settings.pause_min, settings.pause_max, settings.daily_cap) == (
        10.0,
        20.0,
        40,
    )

    assert await hass.config_entries.async_unload(other.entry_id)
    await hass.async_block_till_done()
    settings = entry.runtime_data.limiter.settings
    assert (settings.pause_min, settings.pause_max, settings.daily_cap) == (
        5.0,
        20.0,
        40,
    )


async def test_unload_cancels_the_timers_and_removal_deletes_the_progress(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
    hass_storage[key] = stored_state(entry, backfill_state())
    await setup(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    await advance(hass, freezer, NOW + timedelta(days=2))
    assert aioclient_mock.call_count == 0

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_unload_waits_for_a_token_refresh_that_ckw_is_still_answering(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A reload in the middle of a refresh must read the rotated token."""
    hass_storage[c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)] = stored_state(
        entry, daily_done_state()
    )
    release = asyncio.Event()

    async def held_back(method: str, url: Any, data: Any) -> Any:
        await release.wait()
        return AiohttpClientMockResponse("post", url, json=token_answer())

    aioclient_mock.post(c.OAUTH_TOKEN_URL, side_effect=held_back)
    await setup(hass, entry)

    # The keep-alive is due and its request goes out.
    when = NOW + timedelta(hours=12, seconds=5)
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    for _ in range(500):
        await asyncio.sleep(0)
        if token_calls(aioclient_mock):
            break
    assert len(token_calls(aioclient_mock)) == 1

    unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
    for _ in range(50):
        await asyncio.sleep(0)
    assert not unload.done()
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == REFRESH_TOKEN

    release.set()
    assert await unload
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "new-refresh-1"
    assert entry.data[c.CONF_TOKEN]["access_token"] == "new-access-1"


# --- diagnostics --------------------------------------------------------------


async def test_diagnostics_are_useful_and_contain_nothing_personal(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(
        DAILY_URL,
        json=days_payload(date(2026, 11, 13), YESTERDAY),
        headers={"x-ratelimit-limit": "100", "x-ratelimit-remaining": "99"},
    )
    # A confidential client: its secret is in the entry.
    client_secret = "fake-client-secret"
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, c.CONF_CLIENT_SECRET: client_secret}
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)

    assert diagnostics["entry"]["data"][c.CONF_CLIENT_SECRET] == "**REDACTED**"
    for secret in (
        client_secret,
        POINT_CONSUMPTION,
        POINT_RETURN,
        POINT_CONSUMPTION[:-6],
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        CLIENT_ID,
        USER_ID,
        GPNR,
    ):
        assert secret not in text

    assert [point["slug"] for point in diagnostics["delivery_points"]] == [
        "000001",
        "000002",
    ]
    assert diagnostics["session"]["has_refresh_token"] is True
    assert diagnostics["session"]["session_expires_at"].startswith("2026-12-20")
    assert diagnostics["limiter"]["data_requests_last_24h"] == 1
    assert diagnostics["limiter"]["daily_cap"] == 40
    assert diagnostics["limiter"]["ckw_quota"]["remaining"] == 99
    assert diagnostics["limiter"]["paused_until"] is None
    assert diagnostics["progress"]["daily"]["last_outcome"] == "ok"
    assert diagnostics["summaries"]["000001"]["last_day"] == "2026-11-19"
    assert diagnostics["entry"]["data"]["token"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["method"] == "openenergy"


def _response(url: Any, status: int, payload: Any) -> Any:
    return AiohttpClientMockResponse("get", url, status=status, json=payload)


async def test_pause_sensor_shows_a_lasting_refusal(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 403 is not a sign-in problem: no prompt, but it must be visible."""
    aioclient_mock.get(DAILY_URL, status=403)
    coordinator = await setup(hass, entry)
    unique_id = f"{entry.entry_id}_requests_paused_until"
    assert state_of(hass, unique_id).state == "unknown"

    await advance(hass, freezer, next_run(coordinator))

    state = state_of(hass, unique_id)
    paused_until = datetime.fromisoformat(state.state)
    assert paused_until - dt_util.utcnow() >= timedelta(hours=12)
    assert state.attributes["reason"] == "forbidden"
    assert state.attributes["last_update"] == "error"
    assert reauth_flows(hass) == []


async def test_setup_during_the_start_does_not_wait_for_the_recorder(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Entry setup is part of Home Assistant's start.

    Until the start is over the recorder does not work through its queue, so
    waiting for the queue from setup would hold the start up until it times
    out (300 s) and leave the entry in `setup_error`.
    """
    hass.set_state(CoreState.not_running)

    async def _must_not_wait(self: Recorder) -> None:
        raise AssertionError("waited for the recorder queue during the start")

    with patch.object(Recorder, "async_block_till_done", _must_not_wait):
        assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.runtime_data.coordinator.data) == {
        POINT_CONSUMPTION,
        POINT_RETURN,
    }
    assert aioclient_mock.call_count == 0
    hass.set_state(CoreState.running)
