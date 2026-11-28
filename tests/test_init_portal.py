"""A portal entry (method B) running in Home Assistant: the shared pipeline.

Everything after the backend is the same code as for OpenEnergy and is tested
in test_init.py; here is what differs: the portal's requests, its token
endpoint, local timestamps, and several requests per fetch.
"""

from datetime import UTC, date, datetime, timedelta
import itertools
import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ckw_energy.model import MeterKind
from custom_components.ckw_energy.portal import PortalBackend
from custom_components.ckw_energy.throttle import async_get_limiter

from .conftest import ACCESS_TOKEN, GPNR, POINT_CONSUMPTION, REFRESH_TOKEN
from .portal_fakes import (
    ACCOUNT_URL,
    CONTRACTS_URL,
    EMAIL,
    LOCATION_ID,
    MEASUREMENTS_URL,
    MONTH,
    PASSWORD,
    SMS_CODE,
    FakeKeycloak,
    accounts_payload,
    contracts_payload,
    local_rows,
    measurements_payload,
    portal_entry_data,
    portal_point,
)
from .test_init import (
    COST_ID,
    ENERGY_ID,
    NOW,
    YESTERDAY,
    advance,
    backfill_state,
    daily_done_state,
    next_run,
    read_sums,
    reauth_flows,
    setup,
    start_with_backfill,
    state_of,
)

pytestmark = pytest.mark.usefixtures("no_sleep")

WEEK_START = date(2026, 11, 13)


@pytest.fixture
def keycloak(aioclient_mock: AiohttpClientMocker) -> FakeKeycloak:
    """CKW's token endpoint, knowing the refresh token the entry has stored."""
    fake = FakeKeycloak()
    fake.refresh_token = REFRESH_TOKEN
    fake.register(aioclient_mock)
    return fake


@pytest.fixture
async def entry(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """Return a portal entry, added but not yet set up, at a frozen time."""
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Zurich")
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        title="CKW Energy (myCKW)",
        unique_id=f"{c.METHOD_PORTAL}_{GPNR}",
        data=portal_entry_data(
            NOW.timestamp(),
            # The portal's access tokens live 300 s: by the time anything is
            # fetched, the stored one has always run out.
            expires_at=NOW.timestamp() - 10,
            refresh_expires_at=NOW.timestamp() + MONTH,
        ),
    )
    entry.add_to_hass(hass)
    return entry


def measurement_bodies(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if str(call[1]) == MEASUREMENTS_URL
    ]


async def test_setup_builds_the_portal_backend_and_sends_nothing(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup(hass, entry)
    assert isinstance(entry.runtime_data.backend, PortalBackend)
    assert aioclient_mock.call_count == 0
    session = state_of(hass, f"{entry.entry_id}_session_expires")
    assert session.state == (NOW + timedelta(seconds=MONTH)).isoformat()


async def test_daily_update_refreshes_fetches_and_imports(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(WEEK_START, YESTERDAY))
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    # The access token had run out: one refresh, then the data request with
    # the new token.
    assert keycloak.paths() == ["POST token"]
    assert keycloak.forms[0] == {
        "grant_type": "refresh_token",
        "client_id": "dtp-web",
        "refresh_token": REFRESH_TOKEN,
    }
    (body,) = measurement_bodies(aioclient_mock)
    assert body == {
        "aggregation": "FIFTEEN_MINUTES",
        "startDate": "2026-11-13",
        "endDate": "2026-11-19",
        "locationId": LOCATION_ID,
        "activeMeterGroupType": "BASIC",
    }
    headers = aioclient_mock.mock_calls[-1][3]
    assert headers["authorization"] == "Bearer portal-access-1"
    assert headers["x-ckw-gpnr"] == GPNR

    # The rotated refresh token went into the config entry right away, and
    # the entry was not reloaded because of it.
    token = entry.data[c.CONF_TOKEN]
    assert token["refresh_token"] == "portal-refresh-1"
    assert token["access_token"] == "portal-access-1"
    assert "id_token" not in token
    assert entry.runtime_data.coordinator is coordinator

    # Seven local days, 24 complete hours each, as hourly statistics.
    energy = await read_sums(hass, ENERGY_ID)
    assert len(energy) == 7 * 24
    assert energy[-1] == pytest.approx(7 * 24 * 1.0)
    assert (await read_sums(hass, COST_ID))[-1] == pytest.approx(7 * 24 * 0.2)
    measured = state_of(hass, "000001_last_measurement")
    # The last interval ends at local midnight, which is 23:00 UTC in winter.
    assert measured.state == "2026-11-19T23:00:00+00:00"
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    # Only the data request counts toward the daily cap.
    assert (await async_get_limiter(hass)).data_requests_last_day() == 1


@pytest.mark.parametrize(
    ("day", "clock_hours", "hours_in_day"),
    [
        # Summer time ends: 02:00 to 02:59 happens twice.
        (date(2026, 10, 25), [0, 1, 2, 2, *range(3, 24)], 25),
        # Summer time begins: 02:00 to 02:59 does not exist.
        (date(2026, 3, 29), [0, 1, *range(3, 24)], 23),
    ],
)
async def test_daylight_saving_day_from_the_fetch_to_the_statistics_and_the_sensor(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    day: date,
    clock_hours: list[int],
    hours_in_day: int,
) -> None:
    """The day after a clock change: its 25 or 23 hours arrive as they are."""
    # Noon in Zurich on the day after.
    freezer.move_to(datetime(day.year, day.month, day.day + 1, 10, 30, tzinfo=UTC))
    hass.config_entries.async_update_entry(entry, options={c.CONF_HISTORY_DAYS: 0})
    week_start = day - timedelta(days=6)
    rows = local_rows(week_start, day - timedelta(days=1)) + [
        {
            "timestampStartOfPeriod": f"{day.isoformat()}T{hour:02d}:{minute:02d}",
            "energy": "0.25",
            "amount": {"total": "0.05"},
        }
        for hour in clock_hours
        for minute in (0, 15, 30, 45)
    ]
    aioclient_mock.post(MEASUREMENTS_URL, json=measurements_payload(rows))
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    (body,) = measurement_bodies(aioclient_mock)
    assert (body["startDate"], body["endDate"]) == (
        week_start.isoformat(),
        day.isoformat(),
    )
    assert coordinator.state["daily"]["last_outcome"] == "ok"

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=UTC),
        None,
        {ENERGY_ID},
        "hour",
        None,
        {"state", "sum"},
    )
    hourly = stats[ENERGY_ID]
    zone = await dt_util.async_get_time_zone("Europe/Zurich")
    of_the_day = [
        row
        for row in hourly
        if datetime.fromtimestamp(row["start"], tz=zone).date() == day
    ]
    assert len(of_the_day) == hours_in_day
    assert all(row["state"] == pytest.approx(1.0) for row in hourly)
    # No hour missing and none twice: consecutive hours, a running sum.
    assert len(hourly) == 6 * 24 + hours_in_day
    assert {b["start"] - a["start"] for a, b in itertools.pairwise(hourly)} == {3600.0}
    assert hourly[-1]["sum"] == pytest.approx(6 * 24 + hours_in_day)
    assert (await read_sums(hass, COST_ID))[-1] == pytest.approx(
        (6 * 24 + hours_in_day) * 0.2
    )

    last_day = state_of(hass, "000001_last_day_energy")
    assert last_day.attributes["day"] == day.isoformat()
    assert float(last_day.state) == pytest.approx(float(hours_in_day))


async def test_running_the_same_days_again_does_not_count_twice(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(WEEK_START, YESTERDAY))
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    first = await read_sums(hass, ENERGY_ID)

    async with coordinator._work_lock:
        pass
    await coordinator.async_refresh()
    assert await read_sums(hass, ENERGY_ID) == first


async def test_yesterday_missing_means_a_retry_later(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The portal answers a day without data with fewer rows, not an error."""
    aioclient_mock.post(
        MEASUREMENTS_URL,
        json=measurements_payload(
            local_rows(WEEK_START, YESTERDAY - timedelta(days=1))
        ),
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))
    assert coordinator.state["daily"]["last_outcome"] == "incomplete"
    assert coordinator.state["daily"]["is_retry"] is True
    assert len(await read_sums(hass, ENERGY_ID)) == 6 * 24


async def test_rejected_refresh_starts_the_password_and_sms_reauth(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    keycloak.refresh_token = "something-newer"  # the stored one was rotated away
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    assert measurement_bodies(aioclient_mock) == []
    (flow,) = reauth_flows(hass)
    assert flow["step_id"] == "portal_reauth"
    # A single try: a dead refresh token is not sent again and again.
    assert keycloak.paths() == ["POST token"]


async def test_keep_alive_refreshes_through_the_portal_token_endpoint(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Keep the daily update out of this test.
    await start_with_backfill(hass, entry, hass_storage, daily_done_state())
    await advance(hass, freezer, NOW + timedelta(hours=12, minutes=1))

    # With 30 days left the refresh comes at most 12 hours after the last one.
    assert keycloak.paths() == ["POST token"]
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "portal-refresh-1"
    assert (await async_get_limiter(hass)).data_requests_last_day() == 0


async def test_backfill_keeps_a_reserve_for_every_request_of_a_fetch(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    hass_storage: dict[str, Any],
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Two locations mean two requests per chunk, and per daily update."""
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Zurich")
    data = portal_entry_data(
        NOW.timestamp(), refresh_expires_at=NOW.timestamp() + MONTH
    )
    data[c.CONF_DELIVERY_POINTS] = [
        portal_point().as_dict(),
        portal_point(
            "CH1003600000000000000000000000003",
            MeterKind.CONSUMPTION,
            location_id="900002",
        ).as_dict(),
    ]
    entry = MockConfigEntry(domain=c.DOMAIN, unique_id=f"portal_{GPNR}", data=data)
    entry.add_to_hass(hass)
    aioclient_mock.post(
        MEASUREMENTS_URL,
        json=measurements_payload(local_rows(date(2026, 11, 6), date(2026, 11, 12))),
    )
    # 35 of 40 used: 5 left. The daily update and its retry need two each;
    # the two requests of a chunk on top of that do not fit.
    used = [NOW.timestamp() - 3600 - index for index in range(35)]
    hass_storage[c.STORAGE_KEY_LIMITER] = {
        "version": c.STORAGE_VERSION,
        "minor_version": 1,
        "key": c.STORAGE_KEY_LIMITER,
        "data": {"data_requests": used, "blocked_until": 0, "failures": 0},
    }
    state = backfill_state()
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    await start_with_backfill(hass, entry, hass_storage, state)

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    await advance(hass, freezer, NOW + timedelta(hours=5))
    assert measurement_bodies(aioclient_mock) == []

    # Once the old requests leave the 24-hour window the chunk is fetched,
    # one request per location.
    await advance(hass, freezer, NOW + timedelta(hours=23, minutes=13))
    assert [body["locationId"] for body in measurement_bodies(aioclient_mock)] == [
        LOCATION_ID,
        "900002",
    ]
    assert {body["startDate"] for body in measurement_bodies(aioclient_mock)} == {
        "2026-11-06"
    }


async def test_diagnostics_contain_nothing_personal(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(WEEK_START, YESTERDAY))
    )
    coordinator = await setup(hass, entry)
    await advance(hass, freezer, next_run(coordinator))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    for secret in (
        EMAIL,
        EMAIL.split("@", maxsplit=1)[0],
        GPNR,
        LOCATION_ID,
        POINT_CONSUMPTION,
        POINT_CONSUMPTION[:-6],
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        "portal-access-1",
        "portal-refresh-1",
    ):
        assert secret not in text
    assert diagnostics["entry"]["data"]["method"] == "portal"
    assert diagnostics["entry"]["data"]["email"] == "**REDACTED**"
    assert diagnostics["delivery_points"] == [
        {
            "slug": "000001",
            "kind": "consumption",
            "supply_start": "2020-01-01",
            "supply_end": None,
        }
    ]
    assert diagnostics["session"]["has_refresh_token"] is True
    assert diagnostics["summaries"]["000001"]["last_day"] == "2026-11-19"


async def test_reauth_on_a_running_entry_reloads_it_without_an_update_listener(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The monthly sign-in on a loaded entry, as Home Assistant will have it.

    `async_update_reload_and_abort` on an entry with an update listener is
    deprecated (it stops working in Home Assistant 2026.12), so there must be
    none.
    """
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    aioclient_mock.get(CONTRACTS_URL, json=contracts_payload())
    keycloak.refresh_token = "something-newer"  # the stored one is dead
    coordinator = await setup(hass, entry)
    assert entry.update_listeners == []
    await advance(hass, freezer, next_run(coordinator))
    (flow,) = reauth_flows(hass)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": PASSWORD}
    )
    assert result["step_id"] == "portal_code"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"code": SMS_CODE}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinator is not coordinator
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "portal-refresh-1"
    assert "update listener" not in caplog.text
    assert reauth_flows(hass) == []


async def test_cap_too_low_for_the_reserve_warns_and_history_still_loads(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    keycloak: FakeKeycloak,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cap 4, two locations: update and retry need 4, a history chunk 2 more.

    The backfill must neither wake up for ever without sending anything nor
    stay silent about it.
    """
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Zurich")
    data = portal_entry_data(
        NOW.timestamp(), refresh_expires_at=NOW.timestamp() + MONTH
    )
    data[c.CONF_DELIVERY_POINTS] = [
        portal_point().as_dict(),
        portal_point(
            "CH1003600000000000000000000000003",
            MeterKind.CONSUMPTION,
            location_id="900002",
        ).as_dict(),
    ]
    entry = MockConfigEntry(
        domain=c.DOMAIN,
        unique_id=f"portal_{GPNR}",
        data=data,
        options={c.CONF_DAILY_CAP: 4},
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(
        MEASUREMENTS_URL,
        json=measurements_payload(local_rows(date(2026, 11, 6), date(2026, 11, 12))),
    )
    state = backfill_state()
    state["daily"]["next_run"] = (NOW + timedelta(days=3)).timestamp()
    await start_with_backfill(hass, entry, hass_storage, state)

    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))

    assert len(measurement_bodies(aioclient_mock)) == 2
    assert "requests per 24 hours is low" in caplog.text
    # The second chunk has to wait until the budget is free again.
    await advance(hass, freezer, NOW + timedelta(hours=5))
    assert len(measurement_bodies(aioclient_mock)) == 2
