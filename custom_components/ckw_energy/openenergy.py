"""Sign-in method A: CKW's official OpenEnergy API.

No Home Assistant imports. `OpenEnergyClient` sends single HTTP requests and
maps status codes to errors; `OpenEnergyBackend` adds tokens and the limiter.
The API is described in CKW's official OpenEnergy specification (RAML, not
included in this repository).
"""

from collections.abc import Sequence
from datetime import date
import logging
from typing import Any

import aiohttp

from .auth import TokenManager
from .backend import CkwBackend, connection_error, status_error
from .const import METHOD_OPENENERGY, OPENENERGY_BASE_URL
from .errors import CkwApiError, CkwTransientError
from .limiter import QuotaInfo, RequestLimiter, parse_quota
from .model import Account, DeliveryPoint, MeterSeries
from .openenergy_parse import parse_customer, parse_measurements

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 90
AGGREGATION_15_MINUTES = "minutes"


class OpenEnergyClient:
    """Send one request at a time to the OpenEnergy API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = OPENENERGY_BASE_URL,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Use the given aiohttp session."""
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def async_get_customer(
        self, access_token: str
    ) -> tuple[Any, QuotaInfo | None]:
        """GET /v1/smartmeter/customer."""
        return await self._get("/v1/smartmeter/customer", access_token)

    async def async_get_measurements(
        self,
        access_token: str,
        start: date,
        end: date,
        aggregation: str = AGGREGATION_15_MINUTES,
    ) -> tuple[Any, QuotaInfo | None]:
        """GET /v1/smartmeter/measurement/{from}/{to}/{aggregation}."""
        path = f"/v1/smartmeter/measurement/{start:%Y%m%d}/{end:%Y%m%d}/{aggregation}"
        return await self._get(path, access_token)

    async def _get(self, path: str, access_token: str) -> tuple[Any, QuotaInfo | None]:
        try:
            async with self._session.get(
                f"{self._base_url}{path}",
                headers={
                    "authorization": f"Bearer {access_token}",
                    "accept": "application/json",
                },
                timeout=self._timeout,
            ) as response:
                status = response.status
                headers = dict(response.headers)
                if status == 200:
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError as err:
                        raise CkwApiError("answer is not JSON") from err
                    return payload, parse_quota(headers)
                body = await response.text()
        except TimeoutError as err:
            raise CkwTransientError("request timed out") from err
        except aiohttp.ClientError as err:
            raise connection_error(err) from err
        # A 400 whose text says "too big" means the date range is too large.
        raise status_error(status, headers, "OpenEnergy", body)


class OpenEnergyBackend(CkwBackend):
    """The OpenEnergy API behind the shared backend interface."""

    method = METHOD_OPENENERGY
    # The specification does not say whether the end date is included.
    end_date_inclusive = None

    def __init__(
        self, client: OpenEnergyClient, tokens: TokenManager, limiter: RequestLimiter
    ) -> None:
        """Combine the HTTP client with token handling and the limiter."""
        super().__init__(tokens, limiter)
        self._client = client

    async def async_discover(self, *, interactive: bool = False) -> Account:
        """Fetch the customer record and list its electricity meters."""
        payload = await self._request(
            lambda token: self._client.async_get_customer(token),
            interactive=interactive,
        )
        return parse_customer(payload)

    async def async_fetch(
        self, delivery_points: Sequence[DeliveryPoint], start: date, end: date
    ) -> list[MeterSeries]:
        """Fetch 15-minute rows; one request covers all delivery points."""
        payload = await self._request(
            lambda token: self._client.async_get_measurements(token, start, end)
        )
        parsed = parse_measurements(payload)
        wanted = {point.id for point in delivery_points}
        series = [item for item in parsed.series if item.delivery_point_id in wanted]
        _LOGGER.debug(
            "Measurements: %d delivery points with data, %d unknown, %d rows skipped",
            len(series),
            len(parsed.series) - len(series),
            parsed.skipped_rows,
        )
        return series
