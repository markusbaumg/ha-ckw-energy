"""Shared fixtures. All identifiers and tokens here are made up."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import itertools
import logging
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.model import DeliveryPoint, MeterKind

# The test plugin sets this logger to INFO. The recorder's thread then writes
# every SQL statement, some of them past pytest's capture and into the output.
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

POINT_CONSUMPTION = "CH1003600000000000000000000000001"
POINT_RETURN = "CH1003600000000000000000000000002"
GPNR = "0000001"
USER_ID = "user-0001"
CLIENT_ID = "fake-client-id"
ACCESS_TOKEN = "fake-access-token"
REFRESH_TOKEN = "fake-refresh-token"

CUSTOMER_URL = f"{c.OPENENERGY_BASE_URL}/v1/smartmeter/customer"


def measurement_url(start: str, end: str) -> str:
    """Return the measurement URL for YYYYMMDD bounds."""
    return f"{c.OPENENERGY_BASE_URL}/v1/smartmeter/measurement/{start}/{end}/minutes"


def customer_payload() -> dict[str, Any]:
    """Return a customer answer in the shape of the RAML example."""
    return {
        "User": [
            {
                "id": USER_ID,
                "name": "Forename Surname",
                "email": "",
                "phone": "",
                "locations": [
                    {
                        "id": "location-1",
                        "gpnr": GPNR,
                        "address": {
                            "street_address": "Street 1",
                            "postal_code": "0000",
                            "city": "Nowhere",
                        },
                        "meters": [
                            {
                                "id": "meter-1",
                                "model": "SMART",
                                "type": "import",
                                "fuel": "elec",
                                "deliverypointnumber": POINT_CONSUMPTION,
                                "supply_start_date": "2020-01-01",
                                "supply_end_date": None,
                            },
                            {
                                "id": "meter-2",
                                "model": "SMART",
                                "type": "export",
                                "fuel": "elec",
                                "deliverypointnumber": POINT_RETURN,
                                "supply_start_date": "2020-01-01",
                            },
                        ],
                    }
                ],
            }
        ]
    }


def quarter_rows(
    first: datetime, count: int, *, energy: float = 0.25, cost: float | None = 0.05
) -> list[dict[str, Any]]:
    """Return `count` consecutive 15-minute rows in OpenEnergy's shape."""
    rows = []
    for index in range(count):
        start = first + timedelta(minutes=15 * index)
        row: dict[str, Any] = {
            "zeitstempel_von_utc": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "zeitstempel_bis_utc": (start + timedelta(minutes=15)).strftime(
                "%Y-%m-%dT%H:%M:%S"
            ),
            "menge_fakturiert_ht": energy,
            "menge_fakturiert_nt": 0.0,
        }
        if cost is not None:
            row["betrag_ht"] = cost
            row["betrag_nt"] = 0.0
        rows.append(row)
    return rows


def measurement_payload(
    first: datetime, count: int, *, point: str = POINT_CONSUMPTION, **kwargs: Any
) -> list[dict[str, Any]]:
    """Return a measurement answer for one delivery point."""
    return [
        {
            "deliverypointnumber": point,
            "measurements": quarter_rows(first, count, **kwargs),
        }
    ]


def token_data(now: float | None = None, **overrides: Any) -> dict[str, Any]:
    """Return stored token data that is valid for a while."""
    now = datetime.now(tz=UTC).timestamp() if now is None else now
    data: dict[str, Any] = {
        "access_token": ACCESS_TOKEN,
        "refresh_token": REFRESH_TOKEN,
        "token_type": "Bearer",
        "expires_in": 300,
        "expires_at": now + 300,
        "refresh_expires_in": 1800,
        "refresh_expires_at": now + 1800,
        "refreshed_at": now,
    }
    data.update(overrides)
    return data


def delivery_point(
    point_id: str = POINT_CONSUMPTION, kind: MeterKind = MeterKind.CONSUMPTION
) -> DeliveryPoint:
    """Return a delivery point with the default slug."""
    return DeliveryPoint(id=point_id, kind=kind, slug=point_id[-6:].lower())


def entry_data(now: float | None = None, **token_overrides: Any) -> dict[str, Any]:
    """Return config entry data for an OpenEnergy entry."""
    return {
        c.CONF_METHOD: c.METHOD_OPENENERGY,
        c.CONF_ACCOUNT_ID: USER_ID,
        c.CONF_CLIENT_ID: CLIENT_ID,
        c.CONF_CLIENT_SECRET: "",
        c.CONF_TOKEN: token_data(now, **token_overrides),
        c.CONF_DELIVERY_POINTS: [
            delivery_point().as_dict(),
            delivery_point(POINT_RETURN, MeterKind.RETURN).as_dict(),
        ],
    }


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Let Home Assistant load the integration from custom_components.

    Only for tests that use `hass`; the pure-logic tests run without Home
    Assistant. The recorder fixture has to be set up before `hass`, so it is
    requested first when a test uses it.
    """
    if "hass" not in request.fixturenames:
        return
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_mock")
    request.getfixturevalue("enable_custom_integrations")


@pytest.fixture
def no_sleep() -> Iterator[list[float]]:
    """Make the limiter's pauses instant and record them."""
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    with patch("custom_components.ckw_energy.limiter._default_sleep", _sleep):
        yield slept


@pytest.fixture
def mock_entry() -> MockConfigEntry:
    """Return an OpenEnergy config entry (not yet added to hass)."""
    return MockConfigEntry(
        domain=c.DOMAIN,
        title="CKW Energy (OpenEnergy)",
        unique_id=f"{c.METHOD_OPENENERGY}_{USER_ID}",
        data=entry_data(),
    )


# --- traffic simulations (tests/traffic_fakes.py) -------------------------------


@pytest.fixture
def seeded() -> Iterator[None]:
    """Give every limiter and coordinator its own fixed random sequence.

    Both create a `random.Random()` when none is passed in, also for the
    timers they start during setup; here each of them gets a seed that
    depends only on the order of creation, so a scenario always sees the
    same traffic.
    """
    from custom_components.ckw_energy import (
        coordinator as coordinator_module,
        limiter as limiter_module,
    )

    from .traffic_fakes import SEED

    counter = itertools.count(1)

    def _random(seed: int | None = None) -> random.Random:
        return random.Random(SEED * 1000 + next(counter) if seed is None else seed)

    stand_in = SimpleNamespace(Random=_random)
    with (
        patch.object(coordinator_module, "random", stand_in),
        patch.object(limiter_module, "random", stand_in),
    ):
        yield


@pytest.fixture
def ckw(aioclient_mock: Any, freezer: Any) -> Iterator[Any]:
    """The fake CKW; the limiter's sleeps move the simulated clock."""
    from .traffic_fakes import START, FakeCkw

    async def _sleep(seconds: float) -> None:
        freezer.tick(seconds)

    freezer.move_to(START)
    with patch("custom_components.ckw_energy.limiter._default_sleep", _sleep):
        yield FakeCkw(aioclient_mock)


@pytest.fixture
def sim(
    hass: Any, freezer: Any, hass_storage: dict[str, Any], ckw: Any, seeded: None
) -> Any:
    """The simulation driver."""
    from .traffic_fakes import Sim

    return Sim(hass, freezer, hass_storage, ckw)


@pytest.fixture
def no_import() -> Iterator[None]:
    """Leave the recorder out: only the requests matter."""
    from custom_components.ckw_energy.statistics import (
        MeterSummary,
        StatisticsImporter,
    )

    with (
        patch.object(StatisticsImporter, "async_import", AsyncMock()),
        patch.object(
            StatisticsImporter,
            "async_read_summary",
            AsyncMock(return_value=MeterSummary()),
        ),
    ):
        yield


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """Print the traffic simulations' numbers when CKW_TRAFFIC_REPORT is set."""
    from .traffic_fakes import REPORT, report_wanted

    if REPORT and report_wanted():
        terminalreporter.section("CKW traffic simulation")
        for line in REPORT:
            terminalreporter.write_line(line)
