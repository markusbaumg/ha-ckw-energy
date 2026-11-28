"""Traffic simulation: 42 days in the life of one entry, per sign-in method.

Every request the fake CKW sees is counted (`traffic_fakes.FakeCkw`): the
steps of the sign-in, account lookups, token refreshes and data requests.
The sign-in and the later second sign-in run through the real config flow.

Day  0     sign-in, then two years of history are imported
Day  5     steady state (yesterday's values are published at 07:00, so on
           some days the update needs its retry)
Day 12     CKW is down for ten days (data and token endpoint answer 503)
Day 22     CKW is back: the missed days are fetched
Day 24     the data endpoint answers 429 for two days (no headers)
Day 27     the data endpoint answers 503 for two days, tokens still work
Day 30     the login session ends; nobody signs in until day 34
Day 34     late sign-in, the missed days are fetched
Day 36     Home Assistant is restarted every hour for a day
Day 37     steady state until day 42

Run with CKW_TRAFFIC_REPORT=1 to get the numbers of every phase printed.
"""

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.ckw_energy import const as c

from .conftest import CLIENT_ID
from .portal_fakes import EMAIL, PASSWORD, SMS_CODE
from .test_config_flow import come_back_from_ckw, start_openenergy
from .test_config_flow_portal import open_portal_form, submit
from .test_init import reauth_flows
from .traffic_fakes import METHODS, ZURICH, A, FakeCkw, Sim, Stats

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "no_import", "current_request_with_host"
)

BACKGROUND_PAUSE = float(c.DEFAULT_PAUSE_MIN)
INTERACTIVE_PAUSE = c.INTERACTIVE_PAUSE_SECONDS[0]


async def _sign_in(
    hass: HomeAssistant, method: str, client: ClientSessionGenerator
) -> Any:
    if method == A:
        result = await start_openenergy(hass)
        result = await come_back_from_ckw(hass, client, result)
    else:
        result = await open_portal_form(hass)
        result = await submit(hass, result, email=EMAIL, password=PASSWORD)
        assert result["step_id"] == "portal_code"
        result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return result["result"]


async def _sign_in_again(
    hass: HomeAssistant, method: str, client: ClientSessionGenerator
) -> None:
    (flow,) = reauth_flows(hass)
    flow_id = flow["flow_id"]
    if method == A:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {c.CONF_CLIENT_ID: CLIENT_ID}
        )
        result = await come_back_from_ckw(hass, client, result)
    else:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {c.FIELD_PASSWORD: PASSWORD}
        )
        assert result["step_id"] == "portal_code"
        result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


@pytest.mark.parametrize("method", METHODS)
async def test_42_days_stay_inside_the_documented_limits(
    hass: HomeAssistant,
    sim: Sim,
    ckw: FakeCkw,
    hass_client_no_auth: ClientSessionGenerator,
    method: str,
) -> None:
    ckw.publish_hour = 7
    await sim.begin()

    def phase(
        name: str, first: float, last: float, *, pause: float = BACKGROUND_PAUSE
    ) -> Stats:
        stats = ckw.stats(
            f"{method}: {name}", sim.at(first), sim.at(last), backend=method
        )
        # README, Throttling: the pause between any two requests, and the
        # cap on data requests in any 24 hours.
        assert stats.min_gap >= pause, name
        assert stats.max_capped_per_day <= c.DEFAULT_DAILY_CAP, name
        return stats

    # -- day 0: sign-in and history -------------------------------------------
    entry = await _sign_in(hass, method, hass_client_no_auth)
    signed_in = len(ckw.log)
    # A: code exchange, customer. B: login page, password, code, exchange,
    # accounts, contracts. Nothing else until the first update is due.
    assert signed_in == (2 if method == A else 6)
    await sim.run(25 / 86400)
    assert len(ckw.log) == signed_in

    await sim.run_to(5)
    stats = phase("fresh install, 2 years of history", 0, 5, pause=INTERACTIVE_PAUSE)
    assert entry.runtime_data.coordinator.state["backfill"]["done"]
    # 104 chunks of history plus the daily updates and their retries.
    assert 104 <= stats.kinds["data"] <= 115
    # At most one token refresh per data request, plus the keep-alive.
    assert stats.kinds["token"] <= stats.kinds["data"] + 10
    assert ckw.min_gap(since=sim.at(0.01), until=sim.at(5)) >= BACKGROUND_PAUSE
    # History: one request per wake-up, wake-ups at least 4 minutes apart.
    assert ckw.max_in(3600, kinds=("data",)) <= 16
    # A token refresh and its data request; when the daily timer and the
    # history timer fall together, the second data request follows after
    # the limiter's pause.
    assert ckw.max_in(60, since=sim.at(0.01)) <= 3

    # -- day 5: steady state ----------------------------------------------------
    await sim.run_to(12)
    stats = phase("steady state", 5, 12)
    assert 7 <= stats.kinds["data"] <= 14  # the update and at most one retry
    assert stats.max_capped_per_day <= 3
    assert stats.max_per_day <= 8
    for stamp in ckw.times(kinds=("data",), since=sim.at(5), until=sim.at(12)):
        local = datetime.fromtimestamp(stamp, tz=ZURICH)
        # In the window, or the retry two to eight hours later.
        assert 5 <= local.hour < 18, local

    # -- day 12: CKW is down ----------------------------------------------------
    ckw.data_status = ckw.token_status = 503
    await sim.run_to(22)
    stats = phase("10-day outage (data and token 503)", 12, 22)
    # Four failures in a row open the breaker for 6 to 9 hours; after that
    # every further failure opens it again.
    assert stats.max_per_day <= 8
    assert stats.total <= 40
    assert stats.min_gap >= 60
    assert reauth_flows(hass) == []

    ckw.data_status = ckw.token_status = 200
    await sim.run_to(24)
    stats = phase("catch-up after the outage", 22, 24)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    assert "catch_up" not in coordinator.state  # missed days are fetched
    assert stats.max_per_day <= 12

    # -- day 24: 429 storm --------------------------------------------------------
    ckw.data_status = 429
    await sim.run_to(26)
    stats = phase("429 storm (no headers)", 24, 26)
    # The known gap: the token refresh before each update succeeds and
    # resets the failure count, so the update and its retry make three
    # attempts each, every day, and the breaker stays closed.
    assert stats.max_per_day <= 18
    assert ckw.max_in(300, since=sim.at(24), until=sim.at(26)) <= 4
    ckw.data_status = 200
    await sim.run_to(27)
    phase("recovery", 26, 27)

    # -- day 27: data endpoint down, token endpoint fine ----------------------
    ckw.data_status = 503
    await sim.run_to(29)
    stats = phase("data 503, token endpoint fine", 27, 29)
    assert stats.max_per_day <= 18  # the same known gap
    ckw.data_status = 200
    await sim.run_to(30)
    phase("recovery", 29, 30)
    assert entry.runtime_data.coordinator.state["daily"]["last_outcome"] == "ok"

    # -- day 30: the session ends, nobody signs in --------------------------------
    if method == A:
        ckw.revoked.add(A)  # the portal's session ends by itself on day 30.4
    await sim.run_to(34)
    stats = phase("session ended, sign-in left waiting", 30.5, 34)
    assert len(reauth_flows(hass)) == 1
    # Method A learns it from one rejected refresh, method B from the clock.
    assert stats.total <= (1 if method == A else 0)

    await _sign_in_again(hass, method, hass_client_no_auth)
    await sim.run_to(36)
    stats = phase("late sign-in on day 34, catch-up", 34, 36, pause=INTERACTIVE_PAUSE)
    assert stats.kinds["login"] == (1 if method == A else 4)
    assert stats.max_per_day <= 16
    coordinator = entry.runtime_data.coordinator
    assert coordinator.state["daily"]["last_outcome"] == "ok"
    assert "catch_up" not in coordinator.state

    # -- day 36: a restart every hour ---------------------------------------------
    for _ in range(24):
        await sim.restart()
        before = len(ckw.log)
        await sim.run(25 / 86400)
        assert len(ckw.log) == before  # starting sends nothing
        await sim.run(1 / 24 - 25 / 86400)
    stats = phase("restart every hour for a day", 36, 37)
    assert stats.max_per_day <= 6

    # -- day 37: steady state -------------------------------------------------------
    await sim.run_to(42)
    stats = phase("steady state again", 37, 42)
    assert stats.max_per_day <= 8
    stats = phase("all 42 days", 0, 42, pause=INTERACTIVE_PAUSE)
    assert entry.runtime_data.coordinator.state["daily"]["last_outcome"] == "ok"
    assert reauth_flows(hass) == []
