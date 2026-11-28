"""Sign-in method B: the data API behind the myCKW portal (unofficial).

No Home Assistant imports. `PortalClient` sends single HTTP requests and maps
status codes to errors; `PortalBackend` adds tokens and the limiter. The
interactive login is in `portal_login.py`, all parsing in `portal_parse.py`,
everything known about the API in docs/portal-api.md.
"""

from collections.abc import Mapping, Sequence
from datetime import date, tzinfo
import logging
from typing import Any

import aiohttp

from .auth import TokenManager
from .backend import CkwBackend, connection_error, status_error
from .const import METHOD_PORTAL, PORTAL_API_BASE_URL, PORTAL_MARKET
from .errors import CkwApiError, CkwTransientError
from .limiter import QuotaInfo, RequestLimiter, parse_quota
from .model import Account, DeliveryPoint, DiscoveredMeter, MeterSeries
from .portal_parse import (
    EXTRA_GPNR,
    EXTRA_LOCATION_ID,
    EXTRA_METER_GROUP,
    build_account,
    collapse_locations,
    parse_accounts,
    parse_contracts,
    parse_measurements,
    series_for,
    unwrap,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 90
AGGREGATION_15_MINUTES = "FIFTEEN_MINUTES"

ACCOUNT_PATH = "/account-api/api/v1/account"
CONTRACTS_PATH = "/account-api/api/v2/account/contracts"
MEASUREMENTS_PATH = (
    "/measurement-api/api/v1/electricityconsumption/measurements/location"
)

# (gpnr, location id, meter group type): what one measurement request names.
type LocationKey = tuple[str, str, str]


class PortalClient:
    """Send one request at a time to the portal's data API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = PORTAL_API_BASE_URL,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Use the given aiohttp session."""
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def async_get_accounts(
        self, access_token: str
    ) -> tuple[Any, QuotaInfo | None]:
        """GET the customer accounts of the login."""
        return await self._send("GET", ACCOUNT_PATH, access_token)

    async def async_get_contracts(
        self, access_token: str, gpnr: str
    ) -> tuple[Any, QuotaInfo | None]:
        """GET the contracts of one customer account."""
        return await self._send(
            "GET",
            CONTRACTS_PATH,
            access_token,
            gpnr=gpnr,
            params={"market": PORTAL_MARKET},
        )

    async def async_post_measurements(
        self,
        access_token: str,
        location: LocationKey,
        start: date,
        end: date,
        aggregation: str = AGGREGATION_15_MINUTES,
    ) -> tuple[Any, QuotaInfo | None]:
        """POST a measurement query for one location; both days are included."""
        gpnr, location_id, group_type = location
        return await self._send(
            "POST",
            MEASUREMENTS_PATH,
            access_token,
            gpnr=gpnr,
            json={
                "aggregation": aggregation,
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "locationId": location_id,
                "activeMeterGroupType": group_type,
            },
        )

    async def _send(
        self,
        method: str,
        path: str,
        access_token: str,
        *,
        gpnr: str | None = None,
        params: Mapping[str, str] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> tuple[Any, QuotaInfo | None]:
        """Send one request and return the unwrapped `body` of the answer."""
        headers = {
            "authorization": f"Bearer {access_token}",
            "accept": "application/json",
        }
        if gpnr is not None:
            headers["x-ckw-gpnr"] = gpnr
        try:
            async with self._session.request(
                method,
                f"{self._base_url}{path}",
                headers=headers,
                params=dict(params) if params else None,
                json=dict(json) if json is not None else None,
                timeout=self._timeout,
            ) as response:
                status = response.status
                answer_headers = dict(response.headers)
                if status == 200:
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError as err:
                        raise CkwApiError("answer is not JSON") from err
                    return unwrap(payload), parse_quota(answer_headers)
        except TimeoutError as err:
            raise CkwTransientError("request timed out") from err
        except aiohttp.ClientError as err:
            raise connection_error(err) from err
        # The body of an error answer is not read.
        raise status_error(status, answer_headers, "the portal")


def group_by_location(
    delivery_points: Sequence[DeliveryPoint],
) -> dict[LocationKey, list[DeliveryPoint]]:
    """Group delivery points by what one measurement request can name."""
    groups: dict[LocationKey, list[DeliveryPoint]] = {}
    for point in delivery_points:
        gpnr = point.extra.get(EXTRA_GPNR)
        location_id = point.extra.get(EXTRA_LOCATION_ID)
        if not gpnr or not location_id:
            continue
        key = (gpnr, location_id, point.extra.get(EXTRA_METER_GROUP) or "BASIC")
        groups.setdefault(key, []).append(point)
    return groups


class PortalBackend(CkwBackend):
    """The myCKW portal behind the shared backend interface."""

    method = METHOD_PORTAL
    # docs/portal-api.md: startDate and endDate are both inclusive.
    end_date_inclusive = True

    def __init__(
        self,
        client: PortalClient,
        tokens: TokenManager,
        limiter: RequestLimiter,
        tz: tzinfo,
    ) -> None:
        """Combine the HTTP client with token handling and the limiter.

        `tz` is the zone CKW's naive timestamps are in (Europe/Zurich).
        """
        super().__init__(tokens, limiter)
        self._client = client
        self._tz = tz

    async def async_discover(self, *, interactive: bool = False) -> Account:
        """List the customer accounts of the login and their active contracts.

        One request for the accounts, then one per account.
        """
        accounts = parse_accounts(
            await self._request(
                lambda token: self._client.async_get_accounts(token),
                interactive=interactive,
            )
        )
        meters: list[DiscoveredMeter] = []
        for account in accounts:
            body = await self._request(
                lambda token, gpnr=account.gpnr: self._client.async_get_contracts(
                    token, gpnr
                ),
                interactive=interactive,
            )
            meters.extend(parse_contracts(body, account.gpnr))
        meters, merged = collapse_locations(meters)
        if merged:
            _LOGGER.warning(
                "%d contract(s) share a location with another contract of the "
                "same kind; the portal reports such a location as one series, "
                "so they are imported as one delivery point",
                merged,
            )
        _LOGGER.debug(
            "Discovery: %d account(s), %d active contract(s)",
            len(accounts),
            len(meters),
        )
        return build_account(accounts, meters)

    def requests_per_fetch(self, delivery_points: Sequence[DeliveryPoint]) -> int:
        """One request per location."""
        return max(1, len(group_by_location(delivery_points)))

    async def async_fetch(
        self, delivery_points: Sequence[DeliveryPoint], start: date, end: date
    ) -> list[MeterSeries]:
        """Fetch 15-minute rows, one request per location.

        The answer for a location is one series and says what it measures
        (`type`; only "consumption" was ever observed). It goes to the
        delivery point of that location with the same kind. How the portal
        delivers feed-in or production values is not known, so such delivery
        points stay without data unless an answer names their kind. Discovery
        keeps one delivery point per location and kind (`collapse_locations`);
        should an entry still hold several, the first one gets the series.
        """
        result: list[MeterSeries] = []
        for location, points in group_by_location(delivery_points).items():
            body = await self._request(
                lambda token, location=location: self._client.async_post_measurements(
                    token, location, start, end
                )
            )
            parsed = parse_measurements(body, self._tz)
            matching = [point for point in points if point.kind == parsed.kind]
            if parsed.kind is None and len(points) == 1:
                matching = list(points)
            _LOGGER.debug(
                "Measurements: %d rows, %d skipped, kind %s, %d matching point(s)",
                len(parsed.rows),
                parsed.skipped_rows,
                parsed.kind.value if parsed.kind else "unknown",
                len(matching),
            )
            if matching:
                result.append(series_for(matching[0].id, parsed))
        return result
