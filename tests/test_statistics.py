"""Statistics import against a real (in-memory) recorder."""

from datetime import UTC, date, datetime, timedelta
import time
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.ckw_energy import statistics as statistics_module
from custom_components.ckw_energy.model import HourValue, MeterKind
from custom_components.ckw_energy.statistics import (
    MeterSummary,
    StatisticsImporter,
    cost_metadata,
    cost_statistic_id,
    energy_metadata,
    energy_statistic_id,
)

from .conftest import POINT_CONSUMPTION, POINT_RETURN, delivery_point

ZURICH = ZoneInfo("Europe/Zurich")
ENERGY_ID = "ckw_energy:000001_energy_consumption"
COST_ID = "ckw_energy:000001_energy_cost"
DAY = datetime(2026, 11, 10, 23, 0, tzinfo=UTC)  # 11 Nov 00:00 in Zurich


def hours(
    first: datetime, count: int, energy: float = 1.0, cost: float | None = 0.25
) -> list[HourValue]:
    return [
        HourValue(first + timedelta(hours=index), energy, cost)
        for index in range(count)
    ]


async def read(
    hass: HomeAssistant, statistic_id: str
) -> list[tuple[datetime, float, float]]:
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (
            datetime.fromtimestamp(row["start"], tz=UTC),
            row["state"],
            row["sum"],
        )
        for row in stats.get(statistic_id, [])
    ]


def sums(rows: list[tuple[datetime, float, float]]) -> list[float]:
    return [row[2] for row in rows]


def states(rows: list[tuple[datetime, float, float]]) -> list[float]:
    return [row[1] for row in rows]


# --- ids and metadata ---------------------------------------------------------


def test_statistic_ids_carry_only_the_slug() -> None:
    consumption = delivery_point()
    feed_in = delivery_point(POINT_RETURN, MeterKind.RETURN)
    production = delivery_point(POINT_RETURN, MeterKind.PRODUCTION)
    assert energy_statistic_id(consumption) == ENERGY_ID
    assert cost_statistic_id(consumption) == COST_ID
    assert energy_statistic_id(feed_in) == "ckw_energy:000002_energy_return"
    assert energy_statistic_id(production) == "ckw_energy:000002_energy_production"
    for point in (consumption, feed_in, production):
        for statistic_id in (energy_statistic_id(point), cost_statistic_id(point)):
            assert point.id not in statistic_id
            assert point.id[:-6] not in statistic_id


def test_metadata_has_every_field_the_recorder_expects() -> None:
    point = delivery_point()
    assert energy_metadata(point) == {
        "mean_type": StatisticMeanType.NONE,
        "has_sum": True,
        "name": "CKW 000001 consumption",
        "source": "ckw_energy",
        "statistic_id": ENERGY_ID,
        "unit_class": "energy",
        "unit_of_measurement": "kWh",
    }
    assert cost_metadata(point) == {
        "mean_type": StatisticMeanType.NONE,
        "has_sum": True,
        "name": "CKW 000001 cost",
        "source": "ckw_energy",
        "statistic_id": COST_ID,
        "unit_class": None,
        "unit_of_measurement": "CHF",
    }
    feed_in = delivery_point(POINT_RETURN, MeterKind.RETURN)
    assert cost_metadata(feed_in)["name"] == "CKW 000002 compensation"
    assert POINT_CONSUMPTION not in str(energy_metadata(point))


# --- import -------------------------------------------------------------------


async def test_first_import_writes_hourly_rows_with_a_running_sum(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    written = await importer.async_import(delivery_point(), hours(DAY, 3))
    assert written == 6

    energy = await read(hass, ENERGY_ID)
    assert [row[0] for row in energy] == [DAY + timedelta(hours=n) for n in range(3)]
    assert states(energy) == [1.0, 1.0, 1.0]
    assert sums(energy) == [1.0, 2.0, 3.0]
    cost = await read(hass, COST_ID)
    assert sums(cost) == [0.25, 0.5, 0.75]


async def test_the_energy_dashboard_can_offer_the_statistics(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    await StatisticsImporter(hass).async_import(delivery_point(), hours(DAY, 2))
    await async_wait_recording_done(hass)
    listed = {
        item["statistic_id"]: item
        for item in await get_instance(hass).async_add_executor_job(
            list_statistic_ids, hass
        )
    }
    energy = listed[ENERGY_ID]
    assert energy["has_sum"] is True
    assert energy["source"] == "ckw_energy"
    assert energy["unit_class"] == "energy"
    assert energy["statistics_unit_of_measurement"] == "kWh"
    assert listed[COST_ID]["statistics_unit_of_measurement"] == "CHF"
    assert listed[COST_ID]["unit_class"] is None


async def test_nothing_to_import(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    assert await StatisticsImporter(hass).async_import(delivery_point(), []) == 0
    assert await read(hass, ENERGY_ID) == []


async def test_importing_the_same_window_again_changes_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    await importer.async_import(delivery_point(), hours(DAY, 48))
    before = await read(hass, ENERGY_ID)

    # The daily run fetches the overlap window again.
    await importer.async_import(delivery_point(), hours(DAY + timedelta(hours=24), 24))
    after = await read(hass, ENERGY_ID)

    assert after == before
    assert sums(after)[-1] == 48.0


async def test_overlap_window_plus_a_new_day_continues_the_sum(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    await importer.async_import(delivery_point(), hours(DAY, 48))
    # Next day: yesterday's overlap again, plus 24 new hours.
    await importer.async_import(delivery_point(), hours(DAY + timedelta(hours=24), 48))
    energy = await read(hass, ENERGY_ID)
    assert len(energy) == 72
    assert sums(energy) == [float(n) for n in range(1, 73)]
    assert sums(await read(hass, COST_ID))[-1] == 18.0


class _BusyRecorderTask(RecorderTask):
    """Keep the recorder's thread busy for a moment, as a large write would."""

    def run(self, instance: Recorder) -> None:
        time.sleep(0.3)


async def test_import_waits_for_the_one_before_it_to_be_written(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Two imports right after each other, the recorder being slow.

    The second one continues the running sum of the first. It reads that sum
    from what is stored, so it must not read before the first is written.
    """

    def slow_add(hass: HomeAssistant, *args: Any) -> None:
        get_instance(hass).queue_task(_BusyRecorderTask())
        async_add_external_statistics(hass, *args)

    importer = StatisticsImporter(hass)
    with patch.object(statistics_module, "async_add_external_statistics", slow_add):
        await importer.async_import(delivery_point(), hours(DAY, 24))
        await importer.async_import(
            delivery_point(), hours(DAY + timedelta(hours=24), 24)
        )

    energy = await read(hass, ENERGY_ID)
    assert sums(energy) == [float(n) for n in range(1, 49)]
    assert sums(await read(hass, COST_ID))[-1] == 12.0


async def test_corrected_values_are_rewritten_without_double_counting(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    await importer.async_import(delivery_point(), hours(DAY, 72))

    # CKW corrects the middle day from 1.0 to 1.5 kWh per hour. The window
    # that is re-imported covers only that day.
    await importer.async_import(
        delivery_point(), hours(DAY + timedelta(hours=24), 24, energy=1.5, cost=0.5)
    )

    energy = await read(hass, ENERGY_ID)
    assert states(energy) == [1.0] * 24 + [1.5] * 24 + [1.0] * 24
    assert sums(energy)[23] == 24.0
    assert sums(energy)[47] == 60.0
    # The day after the window keeps its values; its sums move by the correction.
    assert sums(energy)[48] == 61.0
    assert sums(energy)[-1] == 84.0
    cost = await read(hass, COST_ID)
    assert sums(cost)[-1] == 6.0 + 12.0 + 6.0


async def test_older_history_is_inserted_in_front_of_newer_data(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    # Newest first, as the backfill does it.
    await importer.async_import(delivery_point(), hours(DAY + timedelta(hours=48), 24))
    await importer.async_import(
        delivery_point(), hours(DAY + timedelta(hours=24), 24, energy=2.0)
    )
    await importer.async_import(delivery_point(), hours(DAY, 24, energy=3.0))

    energy = await read(hass, ENERGY_ID)
    assert len(energy) == 72
    assert states(energy) == [3.0] * 24 + [2.0] * 24 + [1.0] * 24
    assert sums(energy)[23] == 72.0
    assert sums(energy)[47] == 120.0
    assert sums(energy)[-1] == 144.0
    # Strictly increasing: no hour is counted twice or lost.
    assert sums(energy) == sorted(set(sums(energy)))


async def test_a_gap_is_bridged_by_the_last_stored_sum(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    await importer.async_import(delivery_point(), hours(DAY, 2))
    await importer.async_import(delivery_point(), hours(DAY + timedelta(hours=10), 2))
    assert sums(await read(hass, ENERGY_ID)) == [1.0, 2.0, 3.0, 4.0]


async def test_hours_without_cost_leave_the_cost_statistic_alone(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    written = await importer.async_import(delivery_point(), hours(DAY, 2, cost=None))
    assert written == 2
    assert await read(hass, COST_ID) == []


async def test_delivery_points_do_not_mix(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    feed_in = delivery_point(POINT_RETURN, MeterKind.RETURN)
    await importer.async_import(delivery_point(), hours(DAY, 2))
    await importer.async_import(feed_in, hours(DAY, 2, energy=5.0))
    assert sums(await read(hass, ENERGY_ID)) == [1.0, 2.0]
    assert sums(await read(hass, "ckw_energy:000002_energy_return")) == [5.0, 10.0]


# --- what the sensors show ----------------------------------------------------


async def test_summary_of_an_empty_statistic(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    summary = await StatisticsImporter(hass).async_read_summary(
        delivery_point(), ZURICH
    )
    assert summary == MeterSummary()


async def test_summary_reports_the_last_complete_local_day(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    importer = StatisticsImporter(hass)
    # 11 November complete, 12 November only the first five hours.
    await importer.async_import(delivery_point(), hours(DAY, 24, energy=0.5))
    await importer.async_import(
        delivery_point(), hours(DAY + timedelta(hours=24), 5, energy=9.0)
    )
    summary = await importer.async_read_summary(delivery_point(), ZURICH)
    assert summary.last_measurement == DAY + timedelta(hours=29)
    assert summary.last_day == date(2026, 11, 11)
    assert summary.last_day_energy == 12.0
