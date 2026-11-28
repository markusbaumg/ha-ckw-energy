"""Pure logic: slugs, time zones, aggregation, running sums, chunking."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.ckw_energy.logic import (
    aggregate_hourly,
    assign_slugs,
    covers_day,
    detect_end_exclusive,
    hours_in_local_day,
    last_complete_day,
    latest_interval_end,
    local_day_bounds_utc,
    localize_naive,
    merge_series,
    next_backfill_chunk,
    split_range,
)
from custom_components.ckw_energy.model import (
    DeliveryPoint,
    DiscoveredMeter,
    IntervalRow,
    MeterKind,
    StatRow,
)

ZURICH = ZoneInfo("Europe/Zurich")
POINT = "CH1003600000000000000000000000001"


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def quarter_series(first: datetime, count: int) -> list[datetime]:
    return [first + timedelta(minutes=15 * index) for index in range(count)]


# --- slugs --------------------------------------------------------------------


def test_slug_is_last_six_characters_lowercase() -> None:
    meters = [
        DiscoveredMeter(id=point, kind=MeterKind.CONSUMPTION)
        for point in (POINT, "CH10036-00ABC-DEF", "")
    ]
    assert [point.slug for point in assign_slugs(meters)] == [
        "000001",
        "abcdef",
        "meter",
    ]


def test_assign_slugs_keeps_six_characters_when_unique() -> None:
    meters = [
        DiscoveredMeter(id=POINT, kind=MeterKind.CONSUMPTION),
        DiscoveredMeter(id=POINT[:-1] + "2", kind=MeterKind.RETURN),
    ]
    points = assign_slugs(meters)
    assert [point.slug for point in points] == ["000001", "000002"]
    assert points[1].kind is MeterKind.RETURN


def test_assign_slugs_lengthens_only_on_collision() -> None:
    meters = [
        DiscoveredMeter(id="CH0000000A000001", kind=MeterKind.CONSUMPTION),
        DiscoveredMeter(id="CH0000000B000001", kind=MeterKind.CONSUMPTION),
    ]
    points = assign_slugs(meters)
    assert points[0].slug == "000001"
    assert points[1].slug == "b000001"


def test_assign_slugs_respects_taken_and_falls_back_to_counter() -> None:
    meters = [DiscoveredMeter(id="000001", kind=MeterKind.CONSUMPTION)]
    assert assign_slugs(meters, taken={"000001"})[0].slug == "000001_2"


def test_delivery_point_round_trips_through_dict() -> None:
    point = DeliveryPoint(
        id=POINT,
        kind=MeterKind.PRODUCTION,
        slug="000001",
        supply_start=date(2020, 1, 1),
        extra={"location": "1"},
    )
    assert DeliveryPoint.from_dict(point.as_dict()) == point


# --- time zones ---------------------------------------------------------------


def test_localize_ordinary_day() -> None:
    naive = [datetime(2026, 11, 21, 0, 0), datetime(2026, 7, 1, 12, 15)]
    assert localize_naive(naive, ZURICH) == [
        utc(2026, 11, 20, 23, 0),
        utc(2026, 7, 1, 10, 15),
    ]


def test_localize_25_hour_day_resolves_the_repeated_hour_by_order() -> None:
    """2026-10-25: 02:00-02:59 happens twice (CEST, then CET)."""
    naive = (
        quarter_series(datetime(2026, 10, 25, 0, 0), 12)  # 00:00-02:45 (first)
        + quarter_series(datetime(2026, 10, 25, 2, 0), 4)  # 02:00-02:45 again
        + quarter_series(datetime(2026, 10, 25, 3, 0), 84)  # 03:00-23:45
    )
    assert len(naive) == 100
    converted = localize_naive(naive, ZURICH)
    assert None not in converted
    # 100 distinct instants, 15 minutes apart, covering exactly the local day.
    assert converted == quarter_series(utc(2026, 10, 24, 22, 0), 100)
    assert converted[8] == utc(2026, 10, 25, 0, 0)  # first 02:00 is CEST (+2)
    assert converted[12] == utc(2026, 10, 25, 1, 0)  # second 02:00 is CET (+1)
    assert converted[-1] + timedelta(minutes=15) == utc(2026, 10, 25, 23, 0)


def test_localize_25_hour_day_single_occurrence_is_the_earlier_instant() -> None:
    """If CKW sends the repeated hour once, the later hour stays empty."""
    naive = quarter_series(datetime(2026, 10, 25, 0, 0), 96)
    converted = localize_naive(naive, ZURICH)
    assert converted[8] == utc(2026, 10, 25, 0, 0)
    assert converted[12] == utc(2026, 10, 25, 2, 0)  # 03:00 CET
    assert utc(2026, 10, 25, 1, 0) not in converted


def test_localize_23_hour_day() -> None:
    """2026-03-29: 02:00-02:59 does not exist."""
    naive = quarter_series(datetime(2026, 3, 29, 0, 0), 8) + quarter_series(
        datetime(2026, 3, 29, 3, 0), 84
    )
    assert len(naive) == 92
    converted = localize_naive(naive, ZURICH)
    assert converted == quarter_series(utc(2026, 3, 28, 23, 0), 92)


def test_localize_23_hour_day_drops_times_that_do_not_exist() -> None:
    naive = quarter_series(datetime(2026, 3, 29, 1, 45), 3)  # 01:45, 02:00, 02:15
    assert localize_naive(naive, ZURICH) == [utc(2026, 3, 29, 0, 45), None, None]


def test_localize_passes_aware_timestamps_through() -> None:
    aware = datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=1)
    assert localize_naive([aware], ZURICH) == [utc(2026, 10, 25, 1, 30)]


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (date(2026, 3, 29), 23),
        (date(2026, 10, 25), 25),
        (date(2026, 11, 21), 24),
    ],
)
def test_hours_in_local_day(day: date, hours: int) -> None:
    assert hours_in_local_day(day, ZURICH) == hours


def test_local_day_bounds() -> None:
    assert local_day_bounds_utc(date(2026, 10, 25), ZURICH) == (
        utc(2026, 10, 24, 22, 0),
        utc(2026, 10, 25, 23, 0),
    )


# --- aggregation --------------------------------------------------------------


def rows(first: datetime, count: int, energy: float = 0.25, cost: float | None = 0.1):
    return [
        IntervalRow(start_utc=start, energy_kwh=energy, cost_chf=cost)
        for start in quarter_series(first, count)
    ]


def test_aggregate_sums_quarters_into_hours() -> None:
    hours = aggregate_hourly(rows(utc(2026, 11, 20, 23, 0), 8))
    assert [hour.start_utc for hour in hours] == [
        utc(2026, 11, 20, 23, 0),
        utc(2026, 11, 21, 0, 0),
    ]
    assert hours[0].energy_kwh == pytest.approx(1.0)
    assert hours[0].cost_chf == pytest.approx(0.4)


def test_aggregate_drops_incomplete_hours() -> None:
    # Starts at xx:15, so the first hour has three rows; the last has two.
    hours = aggregate_hourly(rows(utc(2026, 11, 21, 0, 15), 9))
    assert [hour.start_utc for hour in hours] == [utc(2026, 11, 21, 1, 0)]


def test_aggregate_duplicate_rows_last_wins() -> None:
    data = rows(utc(2026, 11, 21, 0, 0), 4)
    data.append(IntervalRow(start_utc=utc(2026, 11, 21, 0, 15), energy_kwh=1.25))
    hours = aggregate_hourly(data)
    assert len(hours) == 1
    assert hours[0].energy_kwh == pytest.approx(2.0)
    # The replacement has no cost: the hour is not completely priced.
    assert hours[0].cost_chf is None


def test_aggregate_cost_needs_every_row_of_the_hour() -> None:
    """Two priced quarters out of four are not the cost of the hour."""
    data = rows(utc(2026, 11, 21, 0, 0), 2) + rows(
        utc(2026, 11, 21, 0, 30), 2, cost=None
    )
    data += rows(utc(2026, 11, 21, 1, 0), 4)
    hours = aggregate_hourly(data)
    assert [hour.cost_chf for hour in hours] == [None, pytest.approx(0.4)]
    assert [hour.energy_kwh for hour in hours] == [pytest.approx(1.0)] * 2


def test_aggregate_cost_is_none_when_no_row_has_one() -> None:
    hours = aggregate_hourly(rows(utc(2026, 11, 21, 0, 0), 4, cost=None))
    assert hours[0].cost_chf is None


def test_aggregate_ignores_rows_off_the_grid_and_normalises_zones() -> None:
    data = [
        IntervalRow(
            start_utc=start.astimezone(ZURICH), energy_kwh=0.5
        )  # same instants, other zone
        for start in quarter_series(utc(2026, 11, 21, 5, 0), 4)
    ]
    data.append(IntervalRow(start_utc=utc(2026, 11, 21, 5, 7), energy_kwh=99.0))
    hours = aggregate_hourly(data)
    assert hours == [
        type(hours[0])(start_utc=utc(2026, 11, 21, 5, 0), energy_kwh=2.0, cost_chf=None)
    ]


def test_aggregate_25_hour_day_gives_25_hours() -> None:
    naive = (
        quarter_series(datetime(2026, 10, 25, 0, 0), 12)
        + quarter_series(datetime(2026, 10, 25, 2, 0), 4)
        + quarter_series(datetime(2026, 10, 25, 3, 0), 84)
    )
    data = [
        IntervalRow(start_utc=start, energy_kwh=0.25)
        for start in localize_naive(naive, ZURICH)
        if start is not None
    ]
    hours = aggregate_hourly(data)
    assert len(hours) == 25
    assert sum(hour.energy_kwh for hour in hours) == pytest.approx(25.0)


def test_aggregate_rejects_naive_rows_and_odd_intervals() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        aggregate_hourly([IntervalRow(datetime(2026, 1, 1), 1.0)])
    with pytest.raises(ValueError, match="unsupported interval"):
        aggregate_hourly([], interval_minutes=7)


def test_aggregate_other_interval() -> None:
    data = [
        IntervalRow(start_utc=utc(2026, 1, 1, 0, 0), energy_kwh=1.0),
        IntervalRow(start_utc=utc(2026, 1, 1, 0, 30), energy_kwh=2.0),
    ]
    assert aggregate_hourly(data, interval_minutes=30)[0].energy_kwh == 3.0


def test_latest_interval_end_and_covers_day() -> None:
    data = rows(utc(2026, 11, 20, 23, 0), 96)  # local 2026-11-21, complete
    end = latest_interval_end(data)
    assert end == utc(2026, 11, 21, 23, 0)
    assert covers_day(end, date(2026, 11, 21), ZURICH)
    assert not covers_day(end, date(2026, 11, 22), ZURICH)
    assert not covers_day(end - timedelta(minutes=15), date(2026, 11, 21), ZURICH)
    assert latest_interval_end([]) is None
    assert not covers_day(None, date(2026, 11, 21), ZURICH)


def test_last_complete_day() -> None:
    hours = [
        (utc(2026, 11, 19, 23, 0) + timedelta(hours=index), 1.0) for index in range(24)
    ]  # local 2026-11-20 complete
    hours += [
        (utc(2026, 11, 20, 23, 0) + timedelta(hours=index), 2.0) for index in range(10)
    ]  # local 2026-11-21 partial
    assert last_complete_day(hours, ZURICH) == (date(2026, 11, 20), 24.0)
    assert last_complete_day(hours[24:], ZURICH) is None


def test_last_complete_day_knows_the_25_hour_day() -> None:
    start = utc(2026, 10, 24, 22, 0)
    hours = [(start + timedelta(hours=index), 1.0) for index in range(24)]
    assert last_complete_day(hours, ZURICH) is None
    hours.append((start + timedelta(hours=24), 1.0))
    assert last_complete_day(hours, ZURICH) == (date(2026, 10, 25), 25.0)


# --- running sums -------------------------------------------------------------


def stat_rows(first: datetime, states: list[float], base: float = 0.0) -> list[StatRow]:
    out = []
    total = base
    for index, state in enumerate(states):
        total += state
        out.append(StatRow(first + timedelta(hours=index), state, total))
    return out


H0 = utc(2026, 11, 20, 0, 0)


def test_merge_into_empty_series() -> None:
    new = {H0: 1.0, H0 + timedelta(hours=1): 2.0}
    assert merge_series(0.0, [], new) == stat_rows(H0, [1.0, 2.0])


def test_merge_nothing() -> None:
    assert merge_series(5.0, [], {}) == []


def test_merge_appends_after_base_sum() -> None:
    new = {H0: 1.0, H0 + timedelta(hours=1): 2.0}
    assert merge_series(10.0, [], new) == stat_rows(H0, [1.0, 2.0], base=10.0)


def test_merge_same_data_again_is_idempotent() -> None:
    existing = stat_rows(H0, [1.0, 2.0, 3.0], base=10.0)
    new = {row.start: row.state for row in existing}
    assert merge_series(10.0, existing, new) == existing


def test_merge_correction_inside_window_shifts_the_tail() -> None:
    existing = stat_rows(H0, [1.0, 2.0, 3.0, 4.0], base=10.0)
    # Hour 1 is corrected from 2.0 to 2.5; hours 2 and 3 are not in the window.
    out = merge_series(10.0, existing, {H0: 1.0, H0 + timedelta(hours=1): 2.5})
    assert out == stat_rows(H0, [1.0, 2.5, 3.0, 4.0], base=10.0)


def test_merge_unchanged_window_leaves_the_tail_alone() -> None:
    existing = stat_rows(H0, [1.0, 2.0, 3.0, 4.0], base=10.0)
    out = merge_series(10.0, existing, {H0: 1.0, H0 + timedelta(hours=1): 2.0})
    assert out == existing[:2]


def test_merge_older_history_in_front_of_newer() -> None:
    """Backfill: new hours lie before everything stored."""
    newer = stat_rows(H0 + timedelta(hours=5), [3.0, 4.0])  # sums 3, 7
    older = {H0: 1.0, H0 + timedelta(hours=1): 2.0}
    out = merge_series(0.0, newer, older)
    assert out == [
        StatRow(H0, 1.0, 1.0),
        StatRow(H0 + timedelta(hours=1), 2.0, 3.0),
        StatRow(H0 + timedelta(hours=5), 3.0, 6.0),
        StatRow(H0 + timedelta(hours=6), 4.0, 10.0),
    ]


def test_merge_keeps_stored_hours_the_window_does_not_mention() -> None:
    existing = stat_rows(H0, [1.0, 2.0, 3.0])
    # New data has hours 0 and 2 only (hour 1 was incomplete this time).
    out = merge_series(0.0, existing, {H0: 1.5, H0 + timedelta(hours=2): 3.0})
    assert out == stat_rows(H0, [1.5, 2.0, 3.0])


def test_merge_fills_a_gap_between_stored_rows() -> None:
    existing = [StatRow(H0 + timedelta(hours=2), 5.0, 6.0)]  # after base 1.0
    out = merge_series(1.0, existing, {H0 + timedelta(hours=1): 2.0})
    assert out == [
        StatRow(H0 + timedelta(hours=1), 2.0, 3.0),
        StatRow(H0 + timedelta(hours=2), 5.0, 8.0),
    ]


def test_merge_total_equals_sum_of_values_after_any_order() -> None:
    """Import three chunks newest first; the end sum is the plain total."""
    chunks = [
        {H0 + timedelta(hours=index): float(index + 1) for index in span}
        for span in (range(8, 12), range(4, 8), range(4))
    ]
    stored: list[StatRow] = []
    for chunk in chunks:
        first = min(chunk)
        before = [row for row in stored if row.start < first]
        base = before[-1].sum if before else 0.0
        written = merge_series(
            base, [row for row in stored if row.start >= first], chunk
        )
        merged = {row.start: row for row in stored}
        merged.update({row.start: row for row in written})
        stored = [merged[start] for start in sorted(merged)]
    assert [row.state for row in stored] == [float(i + 1) for i in range(12)]
    running = 0.0
    for row in stored:
        running += row.state
        assert row.sum == pytest.approx(running)


# --- date ranges --------------------------------------------------------------


def test_split_range_newest_first() -> None:
    assert split_range(date(2026, 11, 1), date(2026, 11, 10), 4) == [
        (date(2026, 11, 7), date(2026, 11, 10)),
        (date(2026, 11, 3), date(2026, 11, 6)),
        (date(2026, 11, 1), date(2026, 11, 2)),
    ]
    assert split_range(date(2026, 11, 2), date(2026, 11, 1), 4) == []
    assert split_range(date(2026, 11, 1), date(2026, 11, 1), 1) == [
        (date(2026, 11, 1), date(2026, 11, 1))
    ]
    with pytest.raises(ValueError, match="at least 1"):
        split_range(date(2026, 11, 1), date(2026, 11, 2), 0)


def test_next_backfill_chunk() -> None:
    assert next_backfill_chunk(date(2026, 11, 10), date(2026, 1, 1), 7) == (
        date(2026, 11, 4),
        date(2026, 11, 10),
    )
    assert next_backfill_chunk(date(2026, 1, 3), date(2026, 1, 1), 7) == (
        date(2026, 1, 1),
        date(2026, 1, 3),
    )
    assert next_backfill_chunk(date(2025, 12, 31), date(2026, 1, 1), 7) is None


def test_detect_end_exclusive() -> None:
    end = date(2026, 6, 10)
    # Local days (CEST): 10 June runs from 9 June 22:00Z to 10 June 22:00Z.
    # Data to the end of the end day, or beyond: inclusive.
    assert detect_end_exclusive(end, utc(2026, 6, 10, 22, 0), ZURICH) is False
    assert detect_end_exclusive(end, utc(2026, 6, 11, 0, 0), ZURICH) is False
    # Data stops where the end day starts: exclusive.
    assert detect_end_exclusive(end, utc(2026, 6, 9, 22, 0), ZURICH) is True
    # The same with days cut in UTC: 02:00 local time on the end day.
    assert detect_end_exclusive(end, utc(2026, 6, 10, 0, 0), ZURICH) is True
    # A partly delivered end day, older data or none: no conclusion.
    assert detect_end_exclusive(end, utc(2026, 6, 10, 12, 0), ZURICH) is None
    assert detect_end_exclusive(end, utc(2026, 6, 8, 22, 0), ZURICH) is None
    assert detect_end_exclusive(end, utc(2026, 6, 5, 12, 0), ZURICH) is None
    assert detect_end_exclusive(end, None, ZURICH) is None


def test_detect_end_exclusive_in_winter_with_utc_days() -> None:
    """Days cut in UTC end at 01:00 local time in winter."""
    end = date(2026, 11, 12)
    assert detect_end_exclusive(end, utc(2026, 11, 12, 0, 0), ZURICH) is True
    assert detect_end_exclusive(end, utc(2026, 11, 13, 0, 0), ZURICH) is False
