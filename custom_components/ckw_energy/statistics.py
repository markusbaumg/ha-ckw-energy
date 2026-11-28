"""Write hourly values into Home Assistant's long-term statistics.

Modelled on the Opower integration in Home Assistant core: external
statistics (not tied to an entity) with a running sum that this importer
maintains. The arithmetic lives in `logic.merge_series`; this module only
reads from and writes to the recorder.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN
from .logic import last_complete_day, merge_series
from .model import DeliveryPoint, HourValue, MeterKind, StatRow

_LOGGER = logging.getLogger(__name__)

CURRENCY = "CHF"
# Enough hourly rows to find a complete day even right after a 25-hour day.
SUMMARY_ROWS = 80

_KIND_NAME = {
    MeterKind.CONSUMPTION: "consumption",
    MeterKind.PRODUCTION: "production",
    MeterKind.RETURN: "return",
}


@dataclass(frozen=True, slots=True)
class MeterSummary:
    """What the sensors of one delivery point show."""

    last_measurement: datetime | None = None
    last_day: date | None = None
    last_day_energy: float | None = None


def energy_statistic_id(point: DeliveryPoint) -> str:
    """Return e.g. `ckw_energy:000001_energy_consumption`."""
    return f"{DOMAIN}:{point.slug}_energy_{_KIND_NAME[point.kind]}"


def cost_statistic_id(point: DeliveryPoint) -> str:
    """Return e.g. `ckw_energy:000001_energy_cost`."""
    return f"{DOMAIN}:{point.slug}_energy_cost"


def energy_metadata(point: DeliveryPoint) -> StatisticMetaData:
    """Describe the energy statistic (kWh, sum only)."""
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"CKW {point.slug} {_KIND_NAME[point.kind]}",
        source=DOMAIN,
        statistic_id=energy_statistic_id(point),
        unit_class=EnergyConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def cost_metadata(point: DeliveryPoint) -> StatisticMetaData:
    """Describe the cost statistic (CHF, sum only, no unit conversion)."""
    label = "cost" if point.kind is MeterKind.CONSUMPTION else "compensation"
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"CKW {point.slug} {label}",
        source=DOMAIN,
        statistic_id=cost_statistic_id(point),
        unit_class=None,
        unit_of_measurement=CURRENCY,
    )


class StatisticsImporter:
    """Merge hourly values into the recorder's statistics."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Remember hass."""
        self._hass = hass

    async def async_import(
        self, point: DeliveryPoint, hours: Sequence[HourValue]
    ) -> int:
        """Import complete hours of one delivery point; return rows written."""
        if not hours:
            return 0
        # Earlier imports may still sit in the recorder's queue. The merge
        # reads what is stored, so let the recorder catch up first.
        await get_instance(self._hass).async_block_till_done()

        written = await self._async_merge(
            energy_metadata(point), {hour.start_utc: hour.energy_kwh for hour in hours}
        )
        costs = {
            hour.start_utc: hour.cost_chf for hour in hours if hour.cost_chf is not None
        }
        if costs:
            written += await self._async_merge(cost_metadata(point), costs)
        return written

    async def _async_merge(
        self, metadata: StatisticMetaData, new: dict[datetime, float]
    ) -> int:
        statistic_id = metadata["statistic_id"]
        first = min(new)
        existing = await self._async_rows(statistic_id, first, None)
        base_sum = await self._async_sum_before(statistic_id, first)
        rows = merge_series(base_sum, existing, new)
        async_add_external_statistics(
            self._hass,
            metadata,
            [
                StatisticData(start=row.start, state=row.state, sum=row.sum)
                for row in rows
            ],
        )
        _LOGGER.debug("Wrote %d rows to %s", len(rows), statistic_id)
        return len(rows)

    async def _async_rows(
        self, statistic_id: str, start: datetime, end: datetime | None
    ) -> list[StatRow]:
        stats = await get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        rows: list[StatRow] = []
        previous_sum: float | None = None
        for item in stats.get(statistic_id, []):
            total = float(item.get("sum") or 0.0)
            state = item.get("state")
            if state is None:
                # Written by something else without a state: derive the value
                # of the hour from the sums where possible.
                state = total - previous_sum if previous_sum is not None else 0.0
            previous_sum = total
            rows.append(
                StatRow(
                    start=dt_util.utc_from_timestamp(item["start"]),
                    state=float(state),
                    sum=total,
                )
            )
        return rows

    async def _async_sum_before(self, statistic_id: str, start: datetime) -> float:
        """Return the stored running sum of the last hour before `start`."""
        # Usually the hour right before exists. Only when it does not (a gap,
        # or history being inserted in front) look at everything older.
        for since in (start - timedelta(hours=1), dt_util.utc_from_timestamp(0)):
            rows = await self._async_rows(statistic_id, since, start)
            rows = [row for row in rows if row.start < start]
            if rows:
                return rows[-1].sum
        return 0.0

    async def async_read_summary(
        self, point: DeliveryPoint, tz: tzinfo
    ) -> MeterSummary:
        """Return the newest imported hour and the last complete local day."""
        statistic_id = energy_statistic_id(point)
        instance = get_instance(self._hass)
        # Earlier imports may still sit in the recorder's queue. While Home
        # Assistant is starting, the recorder does not work through its queue
        # (it waits for the start to finish) and entry setup is part of the
        # start: waiting here would hold the start up until it times out.
        # Nothing of ours can be queued that early, so the read is enough.
        if self._hass.is_running:
            await instance.async_block_till_done()
        stats = await instance.async_add_executor_job(
            get_last_statistics,
            self._hass,
            SUMMARY_ROWS,
            statistic_id,
            False,
            {"state"},
        )
        hours = [
            (dt_util.utc_from_timestamp(item["start"]), float(item.get("state") or 0.0))
            for item in stats.get(statistic_id, [])
        ]
        if not hours:
            return MeterSummary()
        newest = max(start for start, _ in hours)
        day = last_complete_day(hours, tz)
        return MeterSummary(
            last_measurement=newest + timedelta(hours=1),
            last_day=day[0] if day else None,
            last_day_energy=round(day[1], 3) if day else None,
        )
