"""The interface between a sign-in method and the shared pipeline.

No Home Assistant imports. A backend knows how to talk to one of CKW's APIs
and turns its answers into the types in `model.py`. Everything else (hourly
aggregation, statistics, scheduling, sensors) is shared and never looks at
which backend is in use.

To add a sign-in method: subclass CkwBackend, implement `async_discover` and
`async_fetch`, give it a TokenManager whose refresh function speaks to the
right token endpoint, and register it in `async_create_backend`
(`__init__.py`) and in the config flow menu.
"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
import time
from typing import Any, ClassVar

import aiohttp

from .auth import TokenManager
from .errors import (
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
from .limiter import QuotaInfo, RequestLimiter, parse_retry_after
from .model import Account, DeliveryPoint, MeterSeries

# How often one request starts over with a new access token because the
# limiter's backoff outlasted the old one.
MAX_TOKEN_ROUNDS = 4


def status_error(
    status: int, headers: Mapping[str, str], source: str, body: str | None = None
) -> CkwError:
    """Return the exception that matches an error answer of a data API.

    `source` names the API in the message. `body` is given by an API that
    reports a date range it finds too large in the text of a 400. It is only
    inspected, never put into the message: an error body could echo request
    details.
    """
    retry_after = parse_retry_after(headers, time.time())
    if status == 401:
        return CkwUnauthorizedError(f"401 from {source}")
    if status == 403:
        return CkwForbiddenError(f"403 from {source}")
    if status == 429:
        return CkwRateLimitedError(f"429 from {source}", retry_after=retry_after)
    if status == 408 or status >= 500:
        return CkwTransientError(f"{status} from {source}", retry_after=retry_after)
    if status == 400 and body is not None and "too big" in body.lower():
        return CkwResponseTooBigError(f"{source}: date range too large")
    return CkwApiError(f"unexpected status {status} from {source}")


def connection_error(err: aiohttp.ClientError) -> CkwTransientError:
    """Return the error for a request that failed below HTTP.

    The message names the kind of failure only: the exception text can
    contain the URL. `CkwNotSentError` when no connection could be made at
    all, so that the limiter does not count a request CKW never saw.
    """
    kind = (
        CkwNotSentError
        if isinstance(err, aiohttp.ClientConnectorError)
        else CkwTransientError
    )
    return kind(f"connection problem: {type(err).__name__}")


class _StaleTokenError(Exception):
    """The access token expired while the limiter waited; nothing was sent."""


class CkwBackend(ABC):
    """One way of getting CKW data."""

    # Value of CONF_METHOD this backend serves.
    method: ClassVar[str]
    # How the API treats the end date of a measurement request: True if the
    # end day is included, False if it is excluded, None if nobody knows yet.
    # With None the coordinator finds out from the first answers.
    end_date_inclusive: ClassVar[bool | None] = None

    def __init__(self, tokens: TokenManager, limiter: RequestLimiter) -> None:
        """Keep the pieces every backend needs."""
        self.tokens = tokens
        self.limiter = limiter

    @abstractmethod
    async def async_discover(self, *, interactive: bool = False) -> Account:
        """Return the account and its delivery points.

        `interactive` is True while the user waits in a config flow.
        """

    @abstractmethod
    async def async_fetch(
        self, delivery_points: Sequence[DeliveryPoint], start: date, end: date
    ) -> list[MeterSeries]:
        """Return the interval rows of the given delivery points.

        `start` and `end` are local calendar days (Europe/Zurich) and are sent
        to CKW as given. Row timestamps in the result are timezone-aware UTC.
        A delivery point without data may be missing from the result or have
        no rows.

        Raises the errors in `errors.py`; CkwAuthError means the user has to
        sign in again.
        """

    def requests_per_fetch(self, delivery_points: Sequence[DeliveryPoint]) -> int:
        """Return how many data requests one `async_fetch` call sends.

        The history backfill uses it to leave enough of the daily budget
        untouched.
        """
        return 1

    async def _request(
        self,
        send: Callable[[str], Awaitable[tuple[Any, QuotaInfo | None]]],
        *,
        interactive: bool = False,
    ) -> Any:
        """Send one data request through the limiter and return its payload.

        `send` gets a valid access token and performs exactly one HTTP
        request. On 401 the token is refreshed once and the request repeated.

        The limiter may repeat `send` after a backoff that outlasts the access
        token. Such a repeat is not sent with the old token (its 401 would be
        taken for a dead session): the call leaves the limiter, gets a new
        token and starts again, `MAX_TOKEN_ROUNDS` times at most.
        """
        unauthorized = 0
        for _ in range(MAX_TOKEN_ROUNDS):
            token = await self.tokens.async_get_access_token(interactive=interactive)

            async def _send(
                token: str = token,
            ) -> tuple[Any, QuotaInfo | None]:
                if not self.tokens.access_token_usable():
                    raise _StaleTokenError
                return await send(token)

            try:
                payload, quota = await self.limiter.call(_send, interactive=interactive)
            except _StaleTokenError:
                continue
            except CkwUnauthorizedError:
                unauthorized += 1
                if unauthorized >= 2:
                    # A token CKW issued a moment ago is not accepted: nothing
                    # more is sent for this session until the user has signed
                    # in again (or the entry is loaded again).
                    self.tokens.mark_rejected()
                    raise CkwAuthError(
                        "CKW rejected a freshly refreshed token"
                    ) from None
                await self.tokens.async_refresh(interactive=interactive)
                continue
            self.limiter.note_quota(quota)
            return payload
        raise CkwTransientError("the access token expired during every attempt")

    async def async_keep_alive(self) -> None:
        """Refresh the login session so it does not time out."""
        await self.tokens.async_refresh()

    @property
    def session_expires_at(self) -> float | None:
        """Return when the login session ends (epoch seconds), if known."""
        return self.tokens.session_expires_at
