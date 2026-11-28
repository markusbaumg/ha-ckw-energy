"""The portal client and backend against mocked HTTP."""

from datetime import UTC, date, datetime
import random
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp.client_reqrep import ConnectionKey
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ckw_energy.auth import TokenManager
from custom_components.ckw_energy.errors import (
    CircuitOpenError,
    CkwApiError,
    CkwAuthError,
    CkwError,
    CkwForbiddenError,
    CkwNotSentError,
    CkwRateLimitedError,
    CkwTransientError,
    CkwUnauthorizedError,
)
from custom_components.ckw_energy.limiter import (
    LimiterSettings,
    QuotaInfo,
    RequestLimiter,
)
from custom_components.ckw_energy.model import MeterKind
from custom_components.ckw_energy.portal import (
    PortalBackend,
    PortalClient,
    group_by_location,
)

from .conftest import ACCESS_TOKEN, GPNR, POINT_CONSUMPTION, POINT_RETURN
from .portal_fakes import (
    ACCOUNT_URL,
    CONTRACTS_URL,
    LOCATION_ID,
    MEASUREMENTS_URL,
    accounts_payload,
    contract,
    contracts_payload,
    local_rows,
    measurements_payload,
    portal_point,
)

START = 1_800_000_000.0
ZURICH = ZoneInfo("Europe/Zurich")
LOCATION = (GPNR, LOCATION_ID, "BASIC")
DAY = date(2026, 11, 21)


class FakeClock:
    def __init__(self) -> None:
        self.now = START
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def client(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> PortalClient:
    return PortalClient(async_get_clientsession(hass))


# --- client -------------------------------------------------------------------


async def test_account_request(
    client: PortalClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    body, quota = await client.async_get_accounts(ACCESS_TOKEN)
    assert body["accounts"][0]["gpnr"] == GPNR
    assert quota is None
    method, url, _, headers = aioclient_mock.mock_calls[0]
    assert method.lower() == "get"
    assert str(url) == ACCOUNT_URL
    assert headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert headers["accept"] == "application/json"
    assert "x-ckw-gpnr" not in headers


async def test_contract_request_names_the_customer_and_the_market(
    client: PortalClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CONTRACTS_URL, json=contracts_payload())
    body, _ = await client.async_get_contracts(ACCESS_TOKEN, GPNR)
    assert body["activeContracts"][0]["meterId"] == POINT_CONSUMPTION
    _, url, _, headers = aioclient_mock.mock_calls[0]
    assert str(url) == f"{CONTRACTS_URL}?market=regulated"
    assert headers["x-ckw-gpnr"] == GPNR


async def test_measurement_request_body_and_quota_headers(
    client: PortalClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL,
        json=measurements_payload([]),
        headers={"x-ratelimit-limit": "100", "x-ratelimit-remaining": "97"},
    )
    body, quota = await client.async_post_measurements(
        ACCESS_TOKEN, LOCATION, date(2026, 11, 15), DAY
    )
    assert body["measurements"] == []
    assert quota == QuotaInfo(limit=100, remaining=97, reset_seconds=None)
    method, url, sent, headers = aioclient_mock.mock_calls[0]
    assert method.lower() == "post"
    assert str(url) == MEASUREMENTS_URL
    assert sent == {
        "aggregation": "FIFTEEN_MINUTES",
        "startDate": "2026-11-15",
        "endDate": "2026-11-21",
        "locationId": LOCATION_ID,
        "activeMeterGroupType": "BASIC",
    }
    assert headers["x-ckw-gpnr"] == GPNR
    assert headers["authorization"] == f"Bearer {ACCESS_TOKEN}"


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, CkwApiError),
        (401, CkwUnauthorizedError),
        (403, CkwForbiddenError),
        (404, CkwApiError),
        (408, CkwTransientError),
        (429, CkwRateLimitedError),
        (500, CkwTransientError),
        (503, CkwTransientError),
    ],
)
async def test_error_statuses(
    client: PortalClient,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[CkwError],
) -> None:
    aioclient_mock.get(ACCOUNT_URL, status=status, text='{"detail": "0000001"}')
    with pytest.raises(error) as caught:
        await client.async_get_accounts(ACCESS_TOKEN)
    assert type(caught.value) is error
    assert GPNR not in str(caught.value)


async def test_429_carries_the_delay_ckw_asks_for(
    client: PortalClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(ACCOUNT_URL, status=429, headers={"Retry-After": "90"})
    with pytest.raises(CkwRateLimitedError) as caught:
        await client.async_get_accounts(ACCESS_TOKEN)
    assert caught.value.retry_after == 90.0


async def test_connection_that_could_not_be_made_is_reported_as_not_sent(
    client: PortalClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """DNS failure, refused connection: the limiter must not count a request."""
    key = ConnectionKey("ckw.invalid", 443, True, True, None, None, None)
    aioclient_mock.get(
        ACCOUNT_URL, exc=aiohttp.ClientConnectorError(key, OSError("refused"))
    )
    with pytest.raises(CkwNotSentError):
        await client.async_get_accounts(ACCESS_TOKEN)


@pytest.mark.parametrize(
    "exc", [TimeoutError(), aiohttp.ServerDisconnectedError("gone")]
)
async def test_request_that_may_have_reached_ckw_is_not_reported_as_not_sent(
    client: PortalClient, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.get(ACCOUNT_URL, exc=exc)
    with pytest.raises(CkwTransientError) as caught:
        await client.async_get_accounts(ACCESS_TOKEN)
    assert not isinstance(caught.value, CkwNotSentError)


@pytest.mark.parametrize("exc", [TimeoutError(), aiohttp.ClientConnectionError("x")])
async def test_timeouts_and_connection_problems_are_transient(
    client: PortalClient, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.get(ACCOUNT_URL, exc=exc)
    with pytest.raises(CkwTransientError):
        await client.async_get_accounts(ACCESS_TOKEN)


@pytest.mark.parametrize(
    "text",
    [
        "<html>not json</html>",
        "[]",
        '{"status": {"type": "ERROR", "message": "0000001"}, "body": null}',
    ],
)
async def test_answers_that_are_not_a_successful_envelope(
    client: PortalClient, aioclient_mock: AiohttpClientMocker, text: str
) -> None:
    aioclient_mock.get(ACCOUNT_URL, text=text)
    with pytest.raises(CkwApiError) as caught:
        await client.async_get_accounts(ACCESS_TOKEN)
    assert GPNR not in str(caught.value)


# --- backend ------------------------------------------------------------------


class Session:
    """A backend wired to a fake clock and a fake token endpoint."""

    def __init__(self, client: PortalClient) -> None:
        self.clock = FakeClock()
        self.refreshes = 0
        self.reject_refresh = False
        self.limiter = RequestLimiter(
            LimiterSettings(),
            clock=self.clock,
            sleep=self.clock.sleep,
            rng=random.Random(99),
        )
        self.stored: list[dict[str, Any]] = []
        self.tokens = TokenManager(
            {
                "access_token": ACCESS_TOKEN,
                "refresh_token": "refresh-0",
                "expires_at": START + 300,
                "refresh_expires_at": START + 1800,
            },
            refresh=self._refresh,
            persist=self.stored.append,
            limiter=self.limiter,
            clock=self.clock,
        )
        self.backend = PortalBackend(client, self.tokens, self.limiter, ZURICH)

    async def _refresh(self, token: dict[str, Any]) -> dict[str, Any]:
        self.refreshes += 1
        if self.reject_refresh:
            raise CkwAuthError("rejected")
        return {
            **token,
            "access_token": f"access-{self.refreshes}",
            "refresh_token": f"refresh-{self.refreshes}",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        }


@pytest.fixture
def session(client: PortalClient) -> Session:
    return Session(client)


def calls(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, str]]:
    """Return (path tail, x-ckw-gpnr) of every request."""
    return [
        (str(call[1]).rsplit("/", 1)[1], call[3].get("x-ckw-gpnr", ""))
        for call in aioclient_mock.mock_calls
    ]


async def test_discover_one_account(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    aioclient_mock.get(
        CONTRACTS_URL,
        json=contracts_payload(contract(), contract(POINT_RETURN, isFeedIn=True)),
    )
    account = await session.backend.async_discover()

    assert account.id == GPNR
    assert [(meter.id, meter.kind) for meter in account.meters] == [
        (POINT_CONSUMPTION, MeterKind.CONSUMPTION),
        (POINT_RETURN, MeterKind.RETURN),
    ]
    assert account.meters[0].extra["location_id"] == LOCATION_ID
    assert calls(aioclient_mock) == [
        ("account", ""),
        ("contracts?market=regulated", GPNR),
    ]
    # Two requests, a random pause between them, both counted.
    assert len(session.clock.sleeps) == 1
    assert 5.0 <= session.clock.sleeps[0] <= 20.0
    assert session.limiter.data_requests_last_day() == 2


async def test_discover_asks_for_the_contracts_of_every_account(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    other = "0000002"
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload(GPNR, other))

    async def answer(method: str, url: Any, data: Any) -> Any:
        gpnr = aioclient_mock.mock_calls[-1][3]["x-ckw-gpnr"]
        point = POINT_CONSUMPTION if gpnr == GPNR else POINT_RETURN
        return AiohttpClientMockResponse(
            method, url, json=contracts_payload(contract(point, f"90000{gpnr[-1]}"))
        )

    aioclient_mock.get(CONTRACTS_URL, side_effect=answer)
    account = await session.backend.async_discover()

    assert account.id == GPNR
    assert [(meter.id, meter.extra["gpnr"]) for meter in account.meters] == [
        (POINT_CONSUMPTION, GPNR),
        (POINT_RETURN, other),
    ]
    assert [gpnr for _, gpnr in calls(aioclient_mock)] == ["", GPNR, other]
    assert len(session.clock.sleeps) == 2


async def test_fetch_converts_local_rows_and_names_the_delivery_point(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(DAY, DAY))
    )
    series = await session.backend.async_fetch([portal_point()], DAY, DAY)

    assert [item.delivery_point_id for item in series] == [POINT_CONSUMPTION]
    assert series[0].interval_minutes == 15
    assert len(series[0].rows) == 96
    assert series[0].rows[0].start_utc == datetime(2026, 11, 20, 23, 0, tzinfo=UTC)
    assert series[0].rows[0].energy_kwh == 0.25
    assert series[0].rows[0].cost_chf == 0.05
    assert aioclient_mock.mock_calls[0][2]["startDate"] == "2026-11-21"
    assert aioclient_mock.mock_calls[0][2]["endDate"] == "2026-11-21"
    assert session.backend.end_date_inclusive is True


async def test_fetch_sends_one_paced_request_per_location(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(DAY, DAY))
    )
    points = [
        portal_point(),
        portal_point(POINT_RETURN, MeterKind.RETURN),
        portal_point(
            "CH1003600000000000000000000000003", location_id="900002", gpnr="0000002"
        ),
    ]
    assert session.backend.requests_per_fetch(points) == 2
    assert list(group_by_location(points)) == [LOCATION, ("0000002", "900002", "BASIC")]

    series = await session.backend.async_fetch(points, DAY, DAY)

    sent = [
        (call[2]["locationId"], call[3]["x-ckw-gpnr"])
        for call in aioclient_mock.mock_calls
    ]
    assert sent == [(LOCATION_ID, GPNR), ("900002", "0000002")]
    assert len(session.clock.sleeps) == 1
    assert 5.0 <= session.clock.sleeps[0] <= 20.0
    assert session.limiter.data_requests_last_day() == 2
    # The answers say "consumption": the feed-in point of the first location
    # gets nothing.
    assert [item.delivery_point_id for item in series] == [
        POINT_CONSUMPTION,
        "CH1003600000000000000000000000003",
    ]


async def test_fetch_gives_an_answer_to_the_point_of_its_kind(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(DAY, DAY), "feedIn")
    )
    both = [portal_point(), portal_point(POINT_RETURN, MeterKind.RETURN)]
    series = await session.backend.async_fetch(both, DAY, DAY)
    assert [item.delivery_point_id for item in series] == [POINT_RETURN]


async def test_fetch_with_an_answer_of_unknown_kind(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(DAY, DAY), None)
    )
    # A single point at the location: it can only be that one.
    series = await session.backend.async_fetch([portal_point()], DAY, DAY)
    assert [item.delivery_point_id for item in series] == [POINT_CONSUMPTION]
    # Two points: nobody knows whose values these are, so nobody gets them.
    both = [portal_point(), portal_point(POINT_RETURN, MeterKind.RETURN)]
    assert await session.backend.async_fetch(both, DAY, DAY) == []


async def test_points_without_portal_ids_are_not_requested(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    from .conftest import delivery_point

    assert await session.backend.async_fetch([delivery_point()], DAY, DAY) == []
    assert aioclient_mock.call_count == 0
    assert session.backend.requests_per_fetch([delivery_point()]) == 1


async def test_401_refreshes_once_and_retries_with_the_new_token(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    answers = iter([401, 200])

    async def answer(method: str, url: Any, data: Any) -> Any:
        return AiohttpClientMockResponse(
            method, url, status=next(answers), json=accounts_payload()
        )

    aioclient_mock.get(ACCOUNT_URL, side_effect=answer)
    aioclient_mock.get(CONTRACTS_URL, json=contracts_payload())
    account = await session.backend.async_discover()

    assert account.id == GPNR
    assert session.refreshes == 1
    assert [call[3]["authorization"] for call in aioclient_mock.mock_calls] == [
        f"Bearer {ACCESS_TOKEN}",
        "Bearer access-1",
        "Bearer access-1",
    ]
    assert session.stored[-1]["refresh_token"] == "refresh-1"


async def test_401_after_a_fresh_token_is_an_auth_error(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(MEASUREMENTS_URL, status=401)
    with pytest.raises(CkwAuthError):
        await session.backend.async_fetch([portal_point()], DAY, DAY)
    assert session.refreshes == 1
    assert aioclient_mock.call_count == 2


async def test_expired_access_token_is_refreshed_before_the_request(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(MEASUREMENTS_URL, json=measurements_payload([]))
    session.clock.now += 400  # the portal's access tokens live 300 s
    await session.backend.async_fetch([portal_point()], DAY, DAY)
    assert session.refreshes == 1
    assert aioclient_mock.mock_calls[0][3]["authorization"] == "Bearer access-1"


async def test_403_opens_the_breaker_and_nothing_more_is_sent(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(MEASUREMENTS_URL, status=403)
    with pytest.raises(CkwForbiddenError):
        await session.backend.async_fetch([portal_point()], DAY, DAY)
    with pytest.raises(CircuitOpenError):
        await session.backend.async_fetch([portal_point()], DAY, DAY)
    assert aioclient_mock.call_count == 1
    assert session.limiter.blocked_reason == "forbidden"


async def test_server_error_for_one_location_is_retried_with_backoff(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    answers = iter([500, 200])

    async def answer(method: str, url: Any, data: Any) -> Any:
        return AiohttpClientMockResponse(
            method, url, status=next(answers), json=measurements_payload([])
        )

    aioclient_mock.post(MEASUREMENTS_URL, side_effect=answer)
    await session.backend.async_fetch([portal_point()], DAY, DAY)
    assert aioclient_mock.call_count == 2
    assert max(session.clock.sleeps) >= 60.0


async def test_discover_merges_same_kind_contracts_of_a_location(
    session: Session,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    second = "CH1003600000000000000000000000005"
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    aioclient_mock.get(
        CONTRACTS_URL, json=contracts_payload(contract(), contract(second))
    )
    account = await session.backend.async_discover()
    assert [meter.id for meter in account.meters] == [POINT_CONSUMPTION]
    assert "share a location" in caplog.text
    assert POINT_CONSUMPTION not in caplog.text
    assert second not in caplog.text


async def test_fetch_never_drops_an_answer_because_two_points_match(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    """An entry that still holds two same-kind points of one location."""
    aioclient_mock.post(
        MEASUREMENTS_URL, json=measurements_payload(local_rows(DAY, DAY))
    )
    both = [portal_point(), portal_point("CH1003600000000000000000000000005")]
    series = await session.backend.async_fetch(both, DAY, DAY)
    assert [item.delivery_point_id for item in series] == [POINT_CONSUMPTION]
    assert len(series[0].rows) == 96
