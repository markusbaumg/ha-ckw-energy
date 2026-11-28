"""Internal data model shared by both sign-in methods.

No Home Assistant imports. Everything a backend returns is expressed in these
types; everything after the backend (aggregation, statistics, sensors) only
knows these types.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class MeterKind(StrEnum):
    """What a delivery point measures, in Energy dashboard terms."""

    CONSUMPTION = "consumption"  # energy taken from the grid
    PRODUCTION = "production"  # energy produced (e.g. solar)
    RETURN = "return"  # energy fed into the grid


@dataclass(frozen=True, slots=True)
class DiscoveredMeter:
    """A delivery point as reported by a backend, before it gets a slug."""

    id: str
    kind: MeterKind
    supply_start: date | None = None
    supply_end: date | None = None
    # Backend-specific values needed to fetch this meter again (for example the
    # portal's location id). Strings only, so it survives JSON storage.
    extra: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Account:
    """Result of a backend's discovery call."""

    # Stable identifier of the CKW account for this sign-in method.
    id: str
    meters: tuple[DiscoveredMeter, ...]


@dataclass(frozen=True, slots=True)
class DeliveryPoint:
    """A delivery point the config entry imports.

    `id` is the full metering point number and stays inside the config entry.
    `slug` is the short form used in statistic ids and entity ids.
    """

    id: str
    kind: MeterKind
    slug: str
    supply_start: date | None = None
    supply_end: date | None = None
    extra: Mapping[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the config entry."""
        return {
            "id": self.id,
            "kind": self.kind.value,
            "slug": self.slug,
            "supply_start": self.supply_start.isoformat()
            if self.supply_start
            else None,
            "supply_end": self.supply_end.isoformat() if self.supply_end else None,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeliveryPoint:
        """Restore from the config entry."""
        return cls(
            id=str(data["id"]),
            kind=MeterKind(data["kind"]),
            slug=str(data["slug"]),
            supply_start=parse_date(data.get("supply_start")),
            supply_end=parse_date(data.get("supply_end")),
            extra={str(k): str(v) for k, v in (data.get("extra") or {}).items()},
        )


@dataclass(frozen=True, slots=True)
class IntervalRow:
    """One metered interval: start (timezone-aware UTC), energy and cost."""

    start_utc: datetime
    energy_kwh: float
    cost_chf: float | None = None


@dataclass(frozen=True, slots=True)
class MeterSeries:
    """Interval rows of one delivery point, as returned by a backend."""

    delivery_point_id: str
    rows: tuple[IntervalRow, ...]
    interval_minutes: int = 15


@dataclass(frozen=True, slots=True)
class HourValue:
    """Energy and cost of one complete hour (start is top of the hour, UTC)."""

    start_utc: datetime
    energy_kwh: float
    cost_chf: float | None = None


@dataclass(frozen=True, slots=True)
class StatRow:
    """One hourly statistics row: value of the hour and running sum after it."""

    start: datetime
    state: float
    sum: float


def parse_date(value: Any) -> date | None:
    """Return the calendar day at the start of an ISO date or timestamp."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_number(value: Any) -> float | None:
    """Return a number CKW sent as a number or as a string, else None."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if number == number else None  # NaN is not a value
