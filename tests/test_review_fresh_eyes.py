"""Findings of the fresh-eyes review of the whole integration, each as a test.

Every test here describes behaviour the README promises. They failed against
the code as reviewed on 2026-11-23 and guard the fixes now.

All of them run on the simulated clock of `traffic_fakes.Sim` against the
fake CKW; nothing leaves the machine and all identifiers are made up.
"""

from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest

from custom_components.ckw_energy import const as c

from .test_init import reauth_flows, state_of, stored_state
from .traffic_fakes import ZURICH, A, FakeCkw, Sim, backfilling_state, steady_state

pytestmark = pytest.mark.usefixtures("recorder_mock", "no_import")


@pytest.mark.parametrize(("overlap_days", "lag_days"), [(7, 10), (2, 4)])
async def test_days_published_later_than_the_reimport_window_are_still_fetched(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, overlap_days: int, lag_days: int
) -> None:
    """CKW answers every request, but its data stops for a while.

    (README, "The data is a day late ... and not always early".) For
    `lag_days` days the newest published day stays 19 November; every daily
    update is answered with 200 and finds nothing new. Then CKW publishes
    everything at once. The daily update re-reads its last `overlap_days`
    days only, and nothing has noted the older days as missing, so they stay
    a hole in the statistics for good.
    """
    await sim.begin()
    await sim.add(sim.entry(A, {c.CONF_OVERLAP_DAYS: overlap_days}), steady_state())
    with patch.object(ckw, "_newest_day", lambda: date(2026, 11, 19)):
        await sim.run(lag_days)
    asked_during_the_lag = len(ckw.ranges)

    await sim.run(4)

    first_missing_day = date(2026, 11, 20)
    assert any(
        start <= first_missing_day <= end
        for start, end in ckw.ranges[asked_during_the_lag:]
    ), "20 November was never requested after CKW had published it"


@pytest.mark.parametrize("history_days", [30, 0])
async def test_lowering_the_history_depth_stops_a_history_import_in_progress(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, history_days: int
) -> None:
    """The user shortens "History to import" while two years are loading.

    The import has reached June 2026 on its way back to November 2024. With
    30 days (or 0: "imports no history") wanted from now on, there is nothing
    left to load. It goes on all the same, one request every 4 to 12
    minutes, until the old target is reached.
    """
    await sim.begin()
    today = dt_util.utcnow().astimezone(ZURICH).date()
    await sim.add(
        sim.entry(A, {c.CONF_HISTORY_DAYS: history_days}), backfilling_state()
    )

    await sim.run(1)

    # The daily update may reach a week back; nothing may reach further than
    # the history that is wanted.
    wanted_from = today - timedelta(days=max(history_days, 8))
    too_old = [start for start, _ in ckw.ranges if start < wanted_from]
    assert not too_old, f"{len(too_old)} requests for history that is not wanted"


async def test_rejected_refresh_token_is_not_sent_again_after_a_restart(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    """CKW ends the session; the user leaves the sign-in prompt open.

    README: "A refresh token that CKW has rejected is not sent again" and
    "While the session is ended these daily checks send nothing to CKW".
    That holds until Home Assistant restarts (or the entry is reloaded):
    then the rejected token goes to CKW's login server once more, after
    every restart.
    """
    await sim.begin()
    await sim.add(sim.entry(A), steady_state())
    ckw.revoked.add(A)
    await sim.run(2)
    assert len(reauth_flows(hass)) == 1
    sent = len(ckw.times(kinds=("token",)))
    assert sent == 1

    for _ in range(3):
        await sim.restart()
        await sim.run(1)

    assert len(ckw.times(kinds=("token",))) == sent


async def test_update_after_a_restart_keeps_its_retry(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    """A retry was planned, then Home Assistant was off for two days.

    The update that runs after the start is that day's first attempt. CKW has
    not published yesterday yet (it does so at 07:00), so the README's "one
    retry at a random time 2 to 8 hours later" is due. It is skipped, because
    the run is taken for the retry that was planned two days earlier, and
    yesterday arrives a day late.
    """
    await sim.begin()
    ckw.publish_hour = 7
    state: dict[str, Any] = steady_state()
    state["daily"].update(
        last_outcome="incomplete",
        is_retry=True,
        next_run=(dt_util.utcnow() + timedelta(hours=2)).timestamp(),
    )
    entry = sim.entry(A)
    entry.add_to_hass(hass)
    key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
    sim.storage[key] = stored_state(entry, state)

    # Off until 05:30 (Zurich) two days later.
    sim.freezer.move_to(datetime(2026, 11, 22, 5, 30, tzinfo=ZURICH))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await sim.run(10 / (24 * 60))

    daily = entry.runtime_data.coordinator.state["daily"]
    assert daily["last_attempt_day"] == "2026-11-22"
    assert daily["last_outcome"] == "incomplete"
    planned = dt_util.utc_from_timestamp(daily["next_run"]).astimezone(ZURICH)
    assert daily["is_retry"], "no retry planned"
    assert planned.date() == date(2026, 11, 22)


async def test_pause_sensor_is_unknown_again_when_the_pause_is_over(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw
) -> None:
    """README: the sensor is "unknown while requests are allowed"."""
    await sim.begin()
    entry = sim.entry(A)
    coordinator = await sim.add(entry, steady_state())
    unique_id = f"{entry.entry_id}_requests_paused_until"
    ckw.data_status = 403
    await sim.run(0.8)  # the daily update runs 18.5 hours after the start
    paused_until = coordinator.limiter.blocked_until
    assert paused_until is not None
    assert state_of(hass, unique_id).state != "unknown"

    ckw.data_status = 200
    await sim.run_to((paused_until - sim.at(0)) / 86400 + 5 / (24 * 60))

    assert coordinator.limiter.blocked_until is None
    assert state_of(hass, unique_id).state == "unknown"


async def test_history_import_leaves_the_daily_retry_its_budget(
    hass: HomeAssistant, sim: Sim, ckw: FakeCkw, caplog: pytest.LogCaptureFixture
) -> None:
    """A fresh install with default options; CKW publishes late in the day.

    README: "The history import leaves untouched what the daily update and
    its one retry need". On the day after the installation the retry is the
    41st data request within 24 hours (first update and retry of the day
    before, 37 history requests, this morning's update) and is refused by
    the integration's own cap.
    """
    await sim.begin()
    ckw.publish_hour = 20
    await sim.add(sim.entry(A))

    await sim.run(2)

    assert "daily request cap reached" not in caplog.text
