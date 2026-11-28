"""Turn OpenEnergy API answers into the internal model.

No Home Assistant imports and no I/O. The authoritative description of the
payloads is CKW's official OpenEnergy specification (RAML, not included in
this repository).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .errors import CkwApiError
from .model import (
    Account,
    DiscoveredMeter,
    IntervalRow,
    MeterKind,
    MeterSeries,
    parse_date,
    parse_number,
)

INTERVAL_MINUTES = 15

_KIND_BY_TYPE = {
    "import": MeterKind.CONSUMPTION,
    "consumption": MeterKind.CONSUMPTION,
    "export": MeterKind.RETURN,
    "production": MeterKind.PRODUCTION,
}
_USER_KEYS = ("user", "users")


@dataclass(frozen=True, slots=True)
class ParsedMeasurements:
    """Result of parsing a measurement answer."""

    series: tuple[MeterSeries, ...]
    # Rows that could not be used (bad timestamp, not a 15-minute interval,
    # no quantity). Counted, never logged with their content.
    skipped_rows: int


def _users(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).lower() in _USER_KEYS and isinstance(value, list):
                return value
    raise CkwApiError("customer answer has no user list")


def parse_customer(payload: Any) -> Account:
    """Parse GET /v1/smartmeter/customer.

    Electricity meters only. A delivery point listed more than once is taken
    once. The account id is the first user's id.
    """
    users = _users(payload)
    account_id: str | None = None
    meters: dict[str, DiscoveredMeter] = {}
    for user in users:
        if not isinstance(user, dict):
            continue
        if account_id is None and user.get("id") not in (None, ""):
            account_id = str(user["id"])
        for location in user.get("locations") or []:
            if not isinstance(location, dict):
                continue
            for meter in location.get("meters") or []:
                if not isinstance(meter, dict):
                    continue
                point = str(meter.get("deliverypointnumber") or "").strip()
                kind = _KIND_BY_TYPE.get(str(meter.get("type") or "").lower())
                fuel = str(meter.get("fuel") or "elec").lower()
                if not point or kind is None or fuel != "elec" or point in meters:
                    continue
                meters[point] = DiscoveredMeter(
                    id=point,
                    kind=kind,
                    supply_start=parse_date(meter.get("supply_start_date")),
                    supply_end=parse_date(meter.get("supply_end_date")),
                )
    if account_id is None:
        raise CkwApiError("customer answer has no user id")
    return Account(id=account_id, meters=tuple(meters.values()))


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse CKW's naive UTC timestamp ("2020-09-25T16:30:00") as aware UTC."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith(("Z", "z")):
        text = text[:-1]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sum_known(*values: float | None) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def parse_measurements(payload: Any) -> ParsedMeasurements:
    """Parse GET /v1/smartmeter/measurement/{from}/{to}/minutes.

    Energy is high tariff plus low tariff (kWh), cost likewise (CHF, base
    price without VAT and surcharges).
    """
    if not isinstance(payload, list):
        raise CkwApiError("measurement answer is not a list")
    skipped = 0
    rows_by_point: dict[str, list[IntervalRow]] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        point = str(entry.get("deliverypointnumber") or "").strip()
        if not point:
            continue
        rows = rows_by_point.setdefault(point, [])
        for item in entry.get("measurements") or []:
            if not isinstance(item, dict):
                skipped += 1
                continue
            start = parse_utc_timestamp(item.get("zeitstempel_von_utc"))
            end = parse_utc_timestamp(item.get("zeitstempel_bis_utc"))
            energy = _sum_known(
                parse_number(item.get("menge_fakturiert_ht")),
                parse_number(item.get("menge_fakturiert_nt")),
            )
            if (
                start is None
                or energy is None
                or (
                    end is not None
                    and end - start != timedelta(minutes=INTERVAL_MINUTES)
                )
            ):
                skipped += 1
                continue
            rows.append(
                IntervalRow(
                    start_utc=start,
                    energy_kwh=energy,
                    cost_chf=_sum_known(
                        parse_number(item.get("betrag_ht")),
                        parse_number(item.get("betrag_nt")),
                    ),
                )
            )
    series = tuple(
        MeterSeries(
            delivery_point_id=point,
            rows=tuple(sorted(rows, key=lambda row: row.start_utc)),
            interval_minutes=INTERVAL_MINUTES,
        )
        for point, rows in rows_by_point.items()
    )
    return ParsedMeasurements(series=series, skipped_rows=skipped)
