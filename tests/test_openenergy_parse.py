"""OpenEnergy answers -> internal model."""

from datetime import UTC, date, datetime

import pytest

from custom_components.ckw_energy.errors import CkwApiError
from custom_components.ckw_energy.model import MeterKind
from custom_components.ckw_energy.openenergy_parse import (
    parse_customer,
    parse_measurements,
    parse_utc_timestamp,
)

from .conftest import (
    POINT_CONSUMPTION,
    POINT_RETURN,
    USER_ID,
    customer_payload,
    measurement_payload,
)


def test_parse_customer() -> None:
    account = parse_customer(customer_payload())
    assert account.id == USER_ID
    assert [(meter.id, meter.kind) for meter in account.meters] == [
        (POINT_CONSUMPTION, MeterKind.CONSUMPTION),
        (POINT_RETURN, MeterKind.RETURN),
    ]
    assert account.meters[0].supply_start == date(2020, 1, 1)
    assert account.meters[0].supply_end is None


@pytest.mark.parametrize("key", ["User", "user", "users", "Users"])
def test_parse_customer_accepts_any_spelling_of_the_user_key(key: str) -> None:
    payload = {key: customer_payload()["User"]}
    assert len(parse_customer(payload).meters) == 2


def test_parse_customer_accepts_a_bare_list() -> None:
    assert parse_customer(customer_payload()["User"]).id == USER_ID


def test_parse_customer_maps_types_and_skips_gas_unknown_and_duplicates() -> None:
    payload = customer_payload()
    meters = payload["User"][0]["locations"][0]["meters"]
    meters[:] = [
        {"type": "consumption", "fuel": "elec", "deliverypointnumber": "A1"},
        {"type": "production", "fuel": "elec", "deliverypointnumber": "A2"},
        {"type": "import", "fuel": "gas", "deliverypointnumber": "A3"},
        {"type": "mystery", "fuel": "elec", "deliverypointnumber": "A4"},
        {"type": "export", "fuel": "elec", "deliverypointnumber": "A1"},
        {"type": "import", "fuel": "elec", "deliverypointnumber": ""},
        {"type": "import", "deliverypointnumber": "A5", "supply_end_date": "nonsense"},
        "not a meter",
    ]
    account = parse_customer(payload)
    assert [(meter.id, meter.kind) for meter in account.meters] == [
        ("A1", MeterKind.CONSUMPTION),
        ("A2", MeterKind.PRODUCTION),
        ("A5", MeterKind.CONSUMPTION),
    ]
    assert account.meters[2].supply_end is None


@pytest.mark.parametrize(
    "payload", [{}, {"User": "x"}, "text", None, {"User": []}, {"User": [{}]}]
)
def test_parse_customer_rejects_unusable_answers(payload: object) -> None:
    with pytest.raises(CkwApiError):
        parse_customer(payload)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2020-09-25T16:30:00", datetime(2020, 9, 25, 16, 30, tzinfo=UTC)),
        ("2020-09-25 16:30:00", datetime(2020, 9, 25, 16, 30, tzinfo=UTC)),
        ("2020-09-25T16:30:00Z", datetime(2020, 9, 25, 16, 30, tzinfo=UTC)),
        ("2020-09-25T16:30:00.000", datetime(2020, 9, 25, 16, 30, tzinfo=UTC)),
        ("2020-09-25T18:30:00+02:00", datetime(2020, 9, 25, 16, 30, tzinfo=UTC)),
        ("", None),
        ("yesterday", None),
        (None, None),
        (1600000000, None),
    ],
)
def test_parse_utc_timestamp(text: object, expected: datetime | None) -> None:
    assert parse_utc_timestamp(text) == expected


def test_parse_measurements_sums_tariffs() -> None:
    payload = [
        {
            "deliverypointnumber": POINT_CONSUMPTION,
            "measurements": [
                {
                    "zeitstempel_von_utc": "2020-09-25T16:30:00",
                    "zeitstempel_bis_utc": "2020-09-25T16:45:00",
                    "betrag_ht": 0.5,
                    "betrag_nt": 0.25,
                    "menge_fakturiert_ht": 13.0,
                    "menge_fakturiert_nt": 1.5,
                    "anzahl_linien_p": 1,
                },
                {
                    "zeitstempel_von_utc": "2020-09-25T16:15:00",
                    "zeitstempel_bis_utc": "2020-09-25T16:30:00",
                    "menge_fakturiert_nt": 2.0,
                },
            ],
        }
    ]
    parsed = parse_measurements(payload)
    assert parsed.skipped_rows == 0
    (series,) = parsed.series
    assert series.delivery_point_id == POINT_CONSUMPTION
    assert series.interval_minutes == 15
    first, second = series.rows  # sorted by time
    assert first.start_utc == datetime(2020, 9, 25, 16, 15, tzinfo=UTC)
    assert first.energy_kwh == 2.0
    assert first.cost_chf is None
    assert second.energy_kwh == 14.5
    assert second.cost_chf == 0.75


def test_parse_measurements_counts_unusable_rows() -> None:
    payload = measurement_payload(datetime(2026, 11, 20, 23, 0), 2)
    bad = payload[0]["measurements"]
    bad.append({"zeitstempel_von_utc": "nonsense", "menge_fakturiert_ht": 1})
    bad.append({"zeitstempel_von_utc": "2026-11-21T00:00:00"})  # no quantity
    bad.append(
        {
            "zeitstempel_von_utc": "2026-11-21T00:00:00",
            "zeitstempel_bis_utc": "2026-11-21T01:00:00",  # an hour, not 15 min
            "menge_fakturiert_ht": 1,
        }
    )
    bad.append(
        {"zeitstempel_von_utc": "2026-11-21T00:15:00", "menge_fakturiert_ht": True}
    )
    bad.append(
        {"zeitstempel_von_utc": "2026-11-21T00:15:00", "menge_fakturiert_ht": "x"}
    )
    bad.append("row")
    parsed = parse_measurements(payload)
    assert parsed.skipped_rows == 6
    assert len(parsed.series[0].rows) == 2


def test_parse_measurements_keeps_delivery_points_apart() -> None:
    payload = measurement_payload(
        datetime(2026, 11, 20, 23, 0), 4
    ) + measurement_payload(datetime(2026, 11, 20, 23, 0), 8, point=POINT_RETURN)
    payload.append({"measurements": []})  # no delivery point: ignored
    payload.append("junk")
    parsed = parse_measurements(payload)
    assert {item.delivery_point_id: len(item.rows) for item in parsed.series} == {
        POINT_CONSUMPTION: 4,
        POINT_RETURN: 8,
    }


def test_parse_measurements_empty_and_invalid() -> None:
    assert parse_measurements([]).series == ()
    with pytest.raises(CkwApiError):
        parse_measurements({"message": "no"})
