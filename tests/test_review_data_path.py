"""Review findings on the data path, each as a test.

Added by the data-path review as failing tests; the defects are fixed and the
tests now guard against their return.
"""

from datetime import UTC, date, datetime, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.portal_parse import parse_measurements

from .conftest import measurement_payload, measurement_url
from .test_init import (
    NOW,
    advance,
    backfill_state,
    days_payload,
    entry,  # noqa: F401  (fixture)
    measurement_calls,
    start_with_backfill,
    token_answer,
)

ZURICH = ZoneInfo("Europe/Zurich")

pytestmark = pytest.mark.usefixtures("no_sleep")


def _covered_days(calls: list[str]) -> set[date]:
    days: set[date] = set()
    for call in calls:
        first, last, _ = call.split("/")
        day = date(int(first[:4]), int(first[4:6]), int(first[6:]))
        end = date(int(last[:4]), int(last[4:6]), int(last[6:]))
        while day <= end:
            days.add(day)
            day += timedelta(days=1)
    return days


async def test_days_missed_during_a_long_outage_are_fetched_afterwards(
    hass: HomeAssistant,
    entry: MockConfigEntry,  # noqa: F811
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Home Assistant was off (or reauth was pending) for 15 days.

    The last daily update ran on 5 November and imported up to the 4th. The
    history backfill had finished long before. Today is the 20th; the daily
    window is 13..19 November. The days 5..12 November must still be fetched
    by something.
    """
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(re.compile(r".*/v1/smartmeter/measurement/.*"), json=[])
    state = {
        "daily": {
            "last_attempt_day": "2026-11-05",
            "last_outcome": "ok",
            "is_retry": False,
            "next_run": datetime(2026, 11, 6, 6, 0, tzinfo=UTC).timestamp(),
            "fetched_until": "2026-11-04",
        },
        "backfill": {
            "next_end": "2024-10-20",
            "target_start": "2024-10-21",
            "empty_days": 0,
            "done": True,
            "exhausted": False,
        },
        "end_exclusive": False,
    }
    await start_with_backfill(hass, entry, hass_storage, state)

    for minutes in range(10, 6 * 60, 10):
        await advance(hass, freezer, NOW + timedelta(minutes=minutes))

    covered = _covered_days(measurement_calls(aioclient_mock))
    assert date(2026, 11, 19) in covered  # the daily update did run
    missing = {date(2026, 11, day) for day in range(5, 13)} - covered
    assert not missing


async def test_end_day_is_not_lost_when_the_last_chunk_reveals_an_exclusive_end(
    hass: HomeAssistant,
    entry: MockConfigEntry,  # noqa: F811
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The first backfill chunk is also the last one (short history).

    Its answer shows that CKW leaves out the end day. The coordinator keeps
    `next_end` to fetch that day again, but marks the backfill done in the
    same breath, so 12 November is never requested.
    """
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 11)),
    )
    aioclient_mock.get(
        measurement_url("20261106", "20261113"),
        json=days_payload(date(2026, 11, 6), date(2026, 11, 12)),
    )
    coordinator = await start_with_backfill(
        hass,
        entry,
        hass_storage,
        backfill_state(target_start="2026-11-06"),
        {c.CONF_HISTORY_DAYS: 14},
    )
    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert coordinator.state["end_exclusive"] is True

    for minutes in range(20, 120, 10):
        await advance(hass, freezer, NOW + timedelta(minutes=minutes))
    assert "20261106/20261113/minutes" in measurement_calls(aioclient_mock)


async def test_exclusive_end_is_recognised_when_ckw_cuts_days_in_utc(
    hass: HomeAssistant,
    entry: MockConfigEntry,  # noqa: F811
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Conditional on CKW behaviour that the RAML leaves open.

    The API's timestamps are UTC. If its date bounds are UTC days too and the
    end is exclusive, a request for 6..12 November returns rows up to
    2026-11-12T00:00Z, i.e. 01:00 local time on the 12th. The last row then
    carries the local date of the requested end day, and the coordinator
    concludes "inclusive" although 23 hours of the end day are missing.
    """
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=token_answer())
    aioclient_mock.get(
        measurement_url("20261106", "20261112"),
        json=measurement_payload(datetime(2026, 11, 6, tzinfo=UTC), 6 * 96),
    )
    coordinator = await start_with_backfill(hass, entry, hass_storage, backfill_state())
    await advance(hass, freezer, NOW + timedelta(minutes=12, seconds=5))
    assert coordinator.state.get("end_exclusive") is not False


def test_unusable_row_in_the_repeated_hour_does_not_shift_the_second_pass() -> None:
    """25-hour day, the repeated hour sent twice, one first-pass row has no energy.

    The row without energy is dropped before the time-zone conversion, so the
    second-pass 02:15 looks like the first occurrence and lands in the summer
    time hour. That hour then has four rows and is imported with a value that
    belongs to the next hour.
    """

    def row(stamp: str, energy: str | None) -> dict[str, Any]:
        return {
            "timestampStartOfPeriod": stamp,
            "energy": energy,
            "amount": {"total": "0.01"},
        }

    quarters = ("02:00", "02:15", "02:30", "02:45")
    first_pass = [
        row(f"2026-10-25T{q}", None if q == "02:15" else "1.0") for q in quarters
    ]
    second_pass = [row(f"2026-10-25T{q}", "5.0") for q in quarters]
    parsed = parse_measurements(
        {"type": "consumption", "measurements": first_pass + second_pass}, ZURICH
    )
    by_start = {item.start_utc: item.energy_kwh for item in parsed.rows}
    # 02:15 CEST is 00:15 UTC: CKW sent no usable value for it.
    assert datetime(2026, 10, 25, 0, 15, tzinfo=UTC) not in by_start
    # 02:15 CET is 01:15 UTC: that is where the 5.0 belongs.
    assert by_start.get(datetime(2026, 10, 25, 1, 15, tzinfo=UTC)) == 5.0
