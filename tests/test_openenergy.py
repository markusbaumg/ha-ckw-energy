"""The OpenEnergy client and backend against mocked HTTP."""

from datetime import UTC, date, datetime
import random
from typing import Any

import aiohttp
from aiohttp.client_reqrep import ConnectionKey
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.ckw_energy.auth import TokenManager
from custom_components.ckw_energy.errors import (
    CircuitOpenError,
    CkwApiError,
    CkwAuthError,
    CkwError,
    CkwForbiddenError,
    CkwNotSentError,
    CkwRateLimitedError,
    CkwResponseTooBigError,
    CkwTransientError,
    CkwUnauthorizedError,
)
from custom_components.ckw_energy.limiter import (
    LimiterSettings,
    QuotaInfo,
    RequestLimiter,
)
from custom_components.ckw_energy.model import MeterKind
from custom_components.ckw_energy.openenergy import OpenEnergyBackend, OpenEnergyClient

from .conftest import (
    ACCESS_TOKEN,
    CUSTOMER_URL,
    POINT_CONSUMPTION,
    POINT_RETURN,
    customer_payload,
    delivery_point,
    measurement_payload,
    measurement_url,
)

START = 1_800_000_000.0
MEASUREMENT_URL = measurement_url("20261101", "20261107")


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
def client(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> OpenEnergyClient:
    return OpenEnergyClient(async_get_clientsession(hass))


# --- client -------------------------------------------------------------------


async def test_customer_request_sends_the_bearer_token(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    payload, quota = await client.async_get_customer(ACCESS_TOKEN)
    assert payload == customer_payload()
    assert quota is None
    method, url, _, headers = aioclient_mock.mock_calls[0]
    assert method.lower() == "get"
    assert str(url) == CUSTOMER_URL
    assert headers["authorization"] == f"Bearer {ACCESS_TOKEN}"


async def test_measurement_url_and_quota_headers(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(
        MEASUREMENT_URL,
        json=[],
        headers={
            "x-ratelimit-limit": "100",
            "x-ratelimit-remaining": "97",
            "x-ratelimit-reset": "60000",
        },
    )
    payload, quota = await client.async_get_measurements(
        ACCESS_TOKEN, date(2026, 11, 1), date(2026, 11, 7)
    )
    assert payload == []
    assert quota == QuotaInfo(limit=100, remaining=97, reset_seconds=60.0)
    assert str(aioclient_mock.mock_calls[0][1]) == MEASUREMENT_URL


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (400, '{"message": "bad request"}', CkwApiError),
        (
            400,
            '{"message": "response too big, please adjust aggregation or duration'
            ' accordingly"}',
            CkwResponseTooBigError,
        ),
        (401, "", CkwUnauthorizedError),
        (403, "", CkwForbiddenError),
        (404, "", CkwApiError),
        (408, "", CkwTransientError),
        (429, "", CkwRateLimitedError),
        (500, "", CkwTransientError),
        (503, "", CkwTransientError),
    ],
)
async def test_error_statuses(
    client: OpenEnergyClient,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    body: str,
    error: type[CkwError],
) -> None:
    aioclient_mock.get(CUSTOMER_URL, status=status, text=body)
    with pytest.raises(error) as caught:
        await client.async_get_customer(ACCESS_TOKEN)
    assert type(caught.value) is error
    # Neither the token nor the answer's text ends up in the message.
    assert ACCESS_TOKEN not in str(caught.value)
    assert "bad request" not in str(caught.value)


async def test_429_carries_the_delay_ckw_asks_for(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(
        CUSTOMER_URL, status=429, headers={"x-ratelimit-reset": "120000"}
    )
    with pytest.raises(CkwRateLimitedError) as caught:
        await client.async_get_customer(ACCESS_TOKEN)
    assert caught.value.retry_after == 120.0


async def test_503_with_retry_after(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, status=503, headers={"Retry-After": "45"})
    with pytest.raises(CkwTransientError) as caught:
        await client.async_get_customer(ACCESS_TOKEN)
    assert caught.value.retry_after == 45.0


async def test_connection_that_could_not_be_made_is_reported_as_not_sent(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    """DNS failure, refused connection: the limiter must not count a request."""
    key = ConnectionKey("ckw.invalid", 443, True, True, None, None, None)
    aioclient_mock.get(
        CUSTOMER_URL, exc=aiohttp.ClientConnectorError(key, OSError("refused"))
    )
    with pytest.raises(CkwNotSentError):
        await client.async_get_customer(ACCESS_TOKEN)


@pytest.mark.parametrize(
    "exc", [TimeoutError(), aiohttp.ServerDisconnectedError("gone")]
)
async def test_request_that_may_have_reached_ckw_is_not_reported_as_not_sent(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.get(CUSTOMER_URL, exc=exc)
    with pytest.raises(CkwTransientError) as caught:
        await client.async_get_customer(ACCESS_TOKEN)
    assert not isinstance(caught.value, CkwNotSentError)


@pytest.mark.parametrize("exc", [TimeoutError(), aiohttp.ClientConnectionError("boom")])
async def test_timeouts_and_connection_problems_are_transient(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.get(CUSTOMER_URL, exc=exc)
    with pytest.raises(CkwTransientError) as caught:
        await client.async_get_customer(ACCESS_TOKEN)
    assert "boom" not in str(caught.value)


async def test_answer_that_is_not_json(
    client: OpenEnergyClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, text="<html>maintenance</html>")
    with pytest.raises(CkwApiError):
        await client.async_get_customer(ACCESS_TOKEN)


# --- backend ------------------------------------------------------------------


class Session:
    """A backend wired to a fake clock and a fake token endpoint."""

    def __init__(self, client: OpenEnergyClient) -> None:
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
        self.backend = OpenEnergyBackend(client, self.tokens, self.limiter)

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
def session(client: OpenEnergyClient) -> Session:
    return Session(client)


def bearer_tokens(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [call[3]["authorization"] for call in aioclient_mock.mock_calls]


async def test_discover(session: Session, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    account = await session.backend.async_discover()
    assert account.id == "user-0001"
    assert [(meter.id, meter.kind) for meter in account.meters] == [
        (POINT_CONSUMPTION, MeterKind.CONSUMPTION),
        (POINT_RETURN, MeterKind.RETURN),
    ]
    assert session.limiter.data_requests_last_day() == 1


async def test_fetch_returns_only_the_wanted_delivery_points(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    first = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    aioclient_mock.get(
        MEASUREMENT_URL,
        json=[
            *measurement_payload(first, 8),
            *measurement_payload(first, 4, point="CH1003600000000000000000000000009"),
        ],
    )
    series = await session.backend.async_fetch(
        [delivery_point()], date(2026, 11, 1), date(2026, 11, 7)
    )
    assert [item.delivery_point_id for item in series] == [POINT_CONSUMPTION]
    assert len(series[0].rows) == 8
    assert series[0].rows[0].start_utc == first
    assert series[0].rows[0].energy_kwh == 0.25
    assert series[0].rows[0].cost_chf == 0.05


async def test_consecutive_requests_keep_their_random_distance(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    for _ in range(3):
        await session.backend.async_discover()
    assert len(session.clock.sleeps) == 2
    assert all(5.0 <= pause <= 20.0 for pause in session.clock.sleeps)
    assert session.clock.sleeps[0] != session.clock.sleeps[1]


async def test_401_refreshes_once_and_retries_with_the_new_token(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    answers = iter([401, 200])

    async def answer(method: str, url: Any, data: Any) -> Any:
        status = next(answers)
        return _response(aioclient_mock, status, customer_payload())

    aioclient_mock.get(CUSTOMER_URL, side_effect=answer)
    account = await session.backend.async_discover()

    assert account.id == "user-0001"
    assert session.refreshes == 1
    assert bearer_tokens(aioclient_mock) == [
        f"Bearer {ACCESS_TOKEN}",
        "Bearer access-1",
    ]
    assert session.stored[-1]["refresh_token"] == "refresh-1"


async def test_401_after_a_fresh_token_is_an_auth_error(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, status=401)
    with pytest.raises(CkwAuthError):
        await session.backend.async_discover()
    assert session.refreshes == 1
    assert aioclient_mock.call_count == 2


async def test_401_and_a_rejected_refresh_is_an_auth_error(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    session.reject_refresh = True
    aioclient_mock.get(CUSTOMER_URL, status=401)
    with pytest.raises(CkwAuthError):
        await session.backend.async_discover()
    assert aioclient_mock.call_count == 1


async def test_403_opens_the_breaker_and_nothing_more_is_sent(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CUSTOMER_URL, status=403)
    with pytest.raises(CkwForbiddenError):
        await session.backend.async_discover()
    with pytest.raises(CircuitOpenError):
        await session.backend.async_discover()
    with pytest.raises(CircuitOpenError):
        await session.backend.async_keep_alive()
    assert aioclient_mock.call_count == 1
    assert session.refreshes == 0


async def test_exhausted_quota_header_pauses_until_the_reset(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(
        CUSTOMER_URL,
        json=customer_payload(),
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "3600000"},
    )
    await session.backend.async_discover()
    assert session.limiter.blocked_until == pytest.approx(session.clock.now + 3600)
    with pytest.raises(CircuitOpenError):
        await session.backend.async_discover()
    assert aioclient_mock.call_count == 1


async def test_expired_access_token_is_refreshed_before_the_request(
    session: Session, aioclient_mock: AiohttpClientMocker
) -> None:
    session.clock.now = START + 290
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    await session.backend.async_discover()
    assert session.refreshes == 1
    assert bearer_tokens(aioclient_mock) == ["Bearer access-1"]


async def test_session_expiry_is_exposed(session: Session) -> None:
    assert session.backend.session_expires_at == START + 1800


def _response(mocker: AiohttpClientMocker, status: int, payload: Any) -> Any:
    return AiohttpClientMockResponse(
        "get", URL(CUSTOMER_URL), status=status, json=payload
    )
