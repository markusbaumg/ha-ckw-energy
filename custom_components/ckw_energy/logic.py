"""Pure data logic shared by both sign-in methods.

No Home Assistant imports and no I/O: time-zone conversion, hourly aggregation,
running sums, date-range chunking and slugs.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
import re

from .model import (
    DeliveryPoint,
    DiscoveredMeter,
    HourValue,
    IntervalRow,
    StatRow,
)

SLUG_LENGTH = 6
_NOT_SLUG = re.compile(r"[^a-z0-9]")
# Sums are floats; differences below this are rounding noise, not corrections.
SUM_TOLERANCE = 1e-6

# --- Slugs -------------------------------------------------------------------


def assign_slugs(
    meters: Sequence[DiscoveredMeter], taken: Iterable[str] = ()
) -> list[DeliveryPoint]:
    """Give every meter a slug that is unique among `meters` and `taken`.

    The slug is the last six characters. Only when two meters would collide is
    it lengthened one character at a time; as a last resort a counter is added.
    """
    used = set(taken)
    result: list[DeliveryPoint] = []
    for meter in meters:
        cleaned = _NOT_SLUG.sub("", meter.id.lower()) or "meter"
        slug = cleaned[-SLUG_LENGTH:]
        length = SLUG_LENGTH
        while slug in used and length < len(cleaned):
            length += 1
            slug = cleaned[-length:]
        counter = 2
        base = slug
        while slug in used:
            slug = f"{base}_{counter}"
            counter += 1
        used.add(slug)
        result.append(
            DeliveryPoint(
                id=meter.id,
                kind=meter.kind,
                slug=slug,
                supply_start=meter.supply_start,
                supply_end=meter.supply_end,
                extra=dict(meter.extra),
            )
        )
    return result


# --- Time zones --------------------------------------------------------------


def _round_trips(naive: datetime, tz: tzinfo, fold: int) -> bool:
    aware = naive.replace(tzinfo=tz, fold=fold)
    return aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) == naive


def _classify(naive: datetime, tz: tzinfo) -> str:
    """Return "normal", "ambiguous" (happens twice) or "missing" (never happens)."""
    first = naive.replace(tzinfo=tz, fold=0).utcoffset()
    second = naive.replace(tzinfo=tz, fold=1).utcoffset()
    if first == second:
        return "normal"
    return "ambiguous" if _round_trips(naive, tz, 0) else "missing"


def localize_naive(
    naive_starts: Sequence[datetime], tz: tzinfo
) -> list[datetime | None]:
    """Convert naive local timestamps, in the order CKW sent them, to UTC.

    Used for sources that report local wall-clock time without an offset (the
    portal). Two days a year need care:

    * The 25-hour day in autumn repeats the hour 02:00-02:59. The first time a
      repeated timestamp appears in the sequence it is taken as the earlier
      instant (summer time, CEST), the second time as the later one (winter
      time, CET). If CKW sends the repeated hour only once, it lands on the
      earlier instant and the later hour stays empty, so that hour is
      incomplete and is not imported.
    * The 23-hour day in spring has no 02:00-02:59. A timestamp in that gap
      does not exist; it is returned as None and the caller drops the row.

    The result has the same length and order as the input.
    """
    seen: set[datetime] = set()
    result: list[datetime | None] = []
    for naive in naive_starts:
        if naive.tzinfo is not None:
            result.append(naive.astimezone(UTC))
            continue
        fold = 0
        kind = _classify(naive, tz)
        if kind == "missing":
            result.append(None)
            continue
        if kind == "ambiguous":
            if naive in seen:
                fold = 1
            seen.add(naive)
        result.append(naive.replace(tzinfo=tz, fold=fold).astimezone(UTC))
    return result


def local_day_bounds_utc(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """Return the UTC instants at which a local calendar day starts and ends."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


def hours_in_local_day(day: date, tz: tzinfo) -> int:
    """Return 23, 24 or 25: the number of hours the local day has."""
    start, end = local_day_bounds_utc(day, tz)
    return round((end - start).total_seconds() / 3600)


# --- Aggregation -------------------------------------------------------------


def aggregate_hourly(
    rows: Iterable[IntervalRow], interval_minutes: int = 15
) -> list[HourValue]:
    """Sum interval rows into hours and keep only complete hours.

    An hour is complete when every interval of it is present (four rows at 15
    minutes). Rows with the same start replace each other, the last one wins.
    The cost of an hour follows the same rule: it is the sum of its rows'
    costs when every row has one, and None otherwise, so that a partly priced
    hour is not written as if it were complete (a later overlap run fills it
    in once CKW has priced all of it).
    """
    if interval_minutes <= 0 or 60 % interval_minutes:
        raise ValueError(f"unsupported interval of {interval_minutes} minutes")
    expected = 60 // interval_minutes

    by_start: dict[datetime, IntervalRow] = {}
    for row in rows:
        start = row.start_utc
        if start.tzinfo is None:
            raise ValueError("interval rows must be timezone-aware")
        start = start.astimezone(UTC)
        if start.second or start.microsecond or start.minute % interval_minutes:
            continue  # not aligned to the interval grid: unusable
        by_start[start] = row

    hours: dict[datetime, list[IntervalRow]] = {}
    for start, row in by_start.items():
        hours.setdefault(start.replace(minute=0), []).append(row)

    result: list[HourValue] = []
    for hour in sorted(hours):
        parts = hours[hour]
        if len(parts) != expected:
            continue
        costs = [part.cost_chf for part in parts if part.cost_chf is not None]
        complete_cost = len(costs) == expected
        result.append(
            HourValue(
                start_utc=hour,
                energy_kwh=sum(part.energy_kwh for part in parts),
                cost_chf=sum(costs) if complete_cost else None,
            )
        )
    return result


def latest_interval_end(
    rows: Iterable[IntervalRow], interval_minutes: int = 15
) -> datetime | None:
    """Return the end of the newest interval, or None without rows."""
    newest = max((row.start_utc for row in rows), default=None)
    if newest is None:
        return None
    return newest + timedelta(minutes=interval_minutes)


def covers_day(latest_end: datetime | None, day: date, tz: tzinfo) -> bool:
    """Return True when data reaches the end of the given local day."""
    if latest_end is None:
        return False
    return latest_end >= local_day_bounds_utc(day, tz)[1]


def last_complete_day(
    hours: Iterable[tuple[datetime, float]], tz: tzinfo
) -> tuple[date, float] | None:
    """Return the newest local day whose hours are all present, and its energy.

    `hours` are (top-of-hour UTC start, kWh) pairs in any order.
    """
    per_day: dict[date, list[float]] = {}
    for start, value in hours:
        per_day.setdefault(start.astimezone(tz).date(), []).append(value)
    for day in sorted(per_day, reverse=True):
        if len(per_day[day]) == hours_in_local_day(day, tz):
            return day, sum(per_day[day])
    return None


# --- Running sums ------------------------------------------------------------


def merge_series(
    base_sum: float, existing: Sequence[StatRow], new: Mapping[datetime, float]
) -> list[StatRow]:
    """Merge new hourly values into a stored series and return the rows to write.

    `new` maps top-of-hour starts to the value of that hour. `existing` holds
    every stored row from the first new hour onwards, ascending. `base_sum` is
    the stored running sum just before the first new hour (0 for an empty
    series).

    Inside the window (first to last new hour) the running sum is rebuilt from
    `base_sum`: a new value replaces the stored one, stored hours that are not
    in `new` keep their value. Stored rows after the window keep their value;
    their sums are shifted by whatever the window changed. So importing the
    same data twice changes nothing, a corrected value moves every later sum by
    exactly the correction, and older history can be inserted in front of
    newer history without double counting.
    """
    if not new:
        return []
    first = min(new)
    last = max(new)
    stored = {row.start: row for row in existing if row.start >= first}

    out: list[StatRow] = []
    running = base_sum
    old_end_sum = base_sum
    for start in sorted(set(new) | {s for s in stored if s <= last}):
        old = stored.get(start)
        if start in new:
            state = new[start]
        else:
            assert old is not None
            state = old.state
        running += state
        if old is not None:
            old_end_sum = old.sum
        out.append(StatRow(start=start, state=state, sum=running))

    delta = running - old_end_sum
    if abs(delta) > SUM_TOLERANCE:
        out.extend(
            StatRow(start=row.start, state=row.state, sum=row.sum + delta)
            for row in sorted(stored.values(), key=lambda r: r.start)
            if row.start > last
        )
    return out


# --- Date ranges -------------------------------------------------------------


def split_range(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    """Split an inclusive day range into chunks, newest chunk first."""
    if chunk_days < 1:
        raise ValueError("chunk_days must be at least 1")
    chunks: list[tuple[date, date]] = []
    chunk_end = end
    while chunk_end >= start:
        chunk_start = max(start, chunk_end - timedelta(days=chunk_days - 1))
        chunks.append((chunk_start, chunk_end))
        chunk_end = chunk_start - timedelta(days=1)
    return chunks


def next_backfill_chunk(
    next_end: date, target_start: date, chunk_days: int
) -> tuple[date, date] | None:
    """Return the next (start, end) the backfill should fetch, or None when done.

    The backfill walks backwards in time: `next_end` is the newest day that is
    still missing, `target_start` the oldest day wanted.
    """
    if next_end < target_start:
        return None
    return split_range(target_start, next_end, chunk_days)[0]


# Data that stops this long after the start of the requested end day (or
# earlier) means the end day was left out. An API that cuts days in UTC ends
# at 01:00 or 02:00 Swiss time; anything later is a partly delivered day.
END_EXCLUSIVE_SLACK = timedelta(hours=3)


def detect_end_exclusive(
    requested_end: date, latest_end: datetime | None, tz: tzinfo
) -> bool | None:
    """Tell from an answer about past days how CKW treats the end date.

    `latest_end` is the end of the newest interval in the answer. Returns
    False when the data reaches the end of the requested end day (inclusive),
    True when it stops at the start of that day, give or take the offset
    between UTC and local time (exclusive), and None when the answer does not
    allow a conclusion: no data, data that stops earlier than the day before,
    or an end day that is only partly there.
    """
    if latest_end is None:
        return None
    day_start, day_end = local_day_bounds_utc(requested_end, tz)
    if latest_end >= day_end:
        return False
    previous_start = local_day_bounds_utc(requested_end - timedelta(days=1), tz)[0]
    if previous_start < latest_end <= day_start + END_EXCLUSIVE_SLACK:
        return True
    return None
