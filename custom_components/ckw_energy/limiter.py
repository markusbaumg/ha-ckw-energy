"""One shared limiter for every request this integration sends to CKW.

No Home Assistant imports. Clock, sleep and randomness are injected so tests
are deterministic.

What it enforces:

* a random pause between consecutive requests (never two in a burst);
* a hard cap on data requests per rolling 24 hours. Every attempt counts,
  answered or not; only one for which no connection could be made (nothing
  reached CKW) is taken off the count again;
* exponential backoff with jitter on 429, 5xx and timeouts, honouring the
  delay CKW asks for in `x-ratelimit-reset` or `Retry-After`;
* a circuit breaker that stops all background requests for hours after any
  403, an exhausted quota or repeated failures. Failures are counted twice:
  consecutive failures of any request, and consecutive failures of data
  requests alone, which a successful token refresh in between does not
  reset.

Requests are serialised: only one is on the wire at a time. The lock is held
while a request is being sent, not while one waits for its pause or sits out
a backoff. Background requests that arrive during a backoff wait until it is
over; a request from a setup or sign-in dialog only keeps its short distance
to the last request that was sent, so the user is not left waiting for
minutes behind a background retry.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import logging
import random
import time
from typing import Any

from .const import (
    DEFAULT_DAILY_CAP,
    DEFAULT_PAUSE_MAX,
    DEFAULT_PAUSE_MIN,
    INTERACTIVE_PAUSE_SECONDS,
)
from .errors import (
    CircuitOpenError,
    CkwApiError,
    CkwForbiddenError,
    CkwNotSentError,
    CkwRateLimitedError,
    CkwRetryableError,
    DailyCapReachedError,
)

_LOGGER = logging.getLogger(__name__)

DAY_SECONDS = 86400.0

REASON_FORBIDDEN = "forbidden"
REASON_FAILURES = "failures"
REASON_QUOTA = "quota"
REASON_BACKOFF = "backoff"


@dataclass(frozen=True, slots=True)
class LimiterSettings:
    """Tunable behaviour of the limiter."""

    pause_min: float = float(DEFAULT_PAUSE_MIN)
    pause_max: float = float(DEFAULT_PAUSE_MAX)
    daily_cap: int = DEFAULT_DAILY_CAP
    # Attempts per call, including the first one.
    max_attempts: int = 3
    backoff_base: float = 60.0
    backoff_cap: float = 1800.0
    # A wait longer than this is not slept through; the limiter blocks itself
    # until then and the caller gets the error.
    max_inline_wait: float = 900.0
    # Consecutive failed attempts that open the circuit breaker: of requests
    # of any kind, or of data requests with other requests in between.
    breaker_threshold: int = 4
    breaker_seconds: float = 6 * 3600.0

    def strictest(self, other: LimiterSettings) -> LimiterSettings:
        """Combine two settings so that neither is violated."""
        return LimiterSettings(
            pause_min=max(self.pause_min, other.pause_min),
            pause_max=max(self.pause_max, other.pause_max),
            daily_cap=min(self.daily_cap, other.daily_cap),
        )


@dataclass(frozen=True, slots=True)
class QuotaInfo:
    """Rate-limit headers of an answer."""

    limit: int | None
    remaining: int | None
    reset_seconds: float | None


# --- Pure helpers ------------------------------------------------------------


def prune_window(
    timestamps: list[float], now: float, window: float = DAY_SECONDS
) -> list[float]:
    """Return the timestamps that still lie inside the rolling window."""
    return [stamp for stamp in timestamps if now - window < stamp <= now]


def backoff_delay(attempt: int, base: float, cap: float, rng: random.Random) -> float:
    """Return the delay before retry number `attempt` (0 for the first retry).

    Doubles each time, with 0-50 % random extra, and never exceeds `cap`.
    """
    return min(cap, base * (2**attempt) * rng.uniform(1.0, 1.5))


def _lower(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _to_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None


def parse_retry_after(headers: Mapping[str, str], now: float) -> float | None:
    """Return the seconds CKW asks us to wait, or None when it does not say.

    `x-ratelimit-reset` is in milliseconds. `Retry-After` is either seconds or
    an HTTP date. When both are present the longer wait counts.
    """
    lowered = _lower(headers)
    waits: list[float] = []

    reset_ms = _to_float(lowered.get("x-ratelimit-reset"))
    if reset_ms is not None and reset_ms >= 0:
        waits.append(reset_ms / 1000.0)

    retry_after = lowered.get("retry-after")
    if retry_after is not None:
        seconds = _to_float(retry_after)
        if seconds is None:
            try:
                when = parsedate_to_datetime(retry_after)
            except TypeError, ValueError:
                when = None
            if when is not None:
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                seconds = when.timestamp() - now
        if seconds is not None:
            waits.append(max(0.0, seconds))

    return max(waits) if waits else None


def parse_quota(headers: Mapping[str, str]) -> QuotaInfo | None:
    """Read the x-ratelimit-* headers; None when the answer has none."""
    lowered = _lower(headers)
    limit = _to_float(lowered.get("x-ratelimit-limit"))
    remaining = _to_float(lowered.get("x-ratelimit-remaining"))
    reset_ms = _to_float(lowered.get("x-ratelimit-reset"))
    if limit is None and remaining is None and reset_ms is None:
        return None
    return QuotaInfo(
        limit=int(limit) if limit is not None else None,
        remaining=int(remaining) if remaining is not None else None,
        reset_seconds=reset_ms / 1000.0 if reset_ms is not None else None,
    )


# --- The limiter -------------------------------------------------------------


def wall_clock() -> float:
    """Return the current time; looked up on every call so tests can freeze it."""
    return time.time()


async def _default_sleep(seconds: float) -> None:
    """Sleep; a module-level function so tests can replace it."""
    await asyncio.sleep(seconds)


class RequestLimiter:
    """Serialise, pace, count and guard requests to CKW."""

    def __init__(
        self,
        settings: LimiterSettings | None = None,
        *,
        clock: Callable[[], float] = wall_clock,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
        rng: random.Random | None = None,
        on_change: Callable[[], None] | None = None,
        on_block: Callable[[], None] | None = None,
    ) -> None:
        """Create a limiter.

        `on_change` is called when persistent state changes, `on_block` when
        the circuit breaker opens or its end moves.
        """
        self.settings = settings or LimiterSettings()
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._on_change = on_change
        self._on_block = on_block
        self._lock = asyncio.Lock()
        self._data_requests: list[float] = []
        self._last_request_end: float | None = None
        # Failed attempts in a row: of any request, and of data requests alone
        # (a data request is always preceded by a token refresh that may work
        # while the data endpoint does not).
        self._failures = 0
        self._data_failures = 0
        self._blocked_until = 0.0
        self._blocked_reason: str | None = None
        # End of the backoff a background request is sitting out right now.
        self._not_before = 0.0
        self._last_quota: QuotaInfo | None = None

    # -- state ---------------------------------------------------------------

    @property
    def blocked_until(self) -> float | None:
        """Return when the circuit breaker closes again, or None if it is closed."""
        return self._blocked_until if self._blocked_until > self._clock() else None

    @property
    def blocked_reason(self) -> str | None:
        """Return why the circuit breaker is open, or None if it is closed."""
        return self._blocked_reason if self.blocked_until is not None else None

    @property
    def last_quota(self) -> QuotaInfo | None:
        """Return the rate-limit headers of the most recent answer that had any."""
        return self._last_quota

    def data_requests_last_day(self) -> int:
        """Return how many data requests were sent in the last 24 hours."""
        self._data_requests = prune_window(self._data_requests, self._clock())
        return len(self._data_requests)

    def remaining_budget(self) -> int:
        """Return how many data requests the rolling 24 h cap still allows."""
        return max(0, self.settings.daily_cap - self.data_requests_last_day())

    def next_budget_time(self, needed: int = 1) -> float:
        """Return when at least `needed` data requests will be available."""
        missing = needed - self.remaining_budget()
        if missing <= 0 or not self._data_requests:
            return self._clock()
        index = min(missing, len(self._data_requests)) - 1
        return sorted(self._data_requests)[index] + DAY_SECONDS

    def as_dict(self) -> dict[str, Any]:
        """Return the state worth keeping across restarts."""
        return {
            "data_requests": prune_window(self._data_requests, self._clock()),
            "blocked_until": self._blocked_until,
            "blocked_reason": self._blocked_reason,
            "failures": self._failures,
            "data_failures": self._data_failures,
        }

    def restore(self, state: Mapping[str, Any] | None) -> None:
        """Load state saved by `as_dict`. Unknown or broken content is ignored."""
        if not isinstance(state, Mapping):
            return
        now = self._clock()
        try:
            self._data_requests = prune_window(
                [float(stamp) for stamp in state.get("data_requests", [])], now
            )
            self._blocked_until = float(state.get("blocked_until") or 0.0)
            self._failures = int(state.get("failures") or 0)
            self._data_failures = int(state.get("data_failures") or 0)
        except TypeError, ValueError:
            return
        reason = state.get("blocked_reason")
        self._blocked_reason = str(reason) if reason else None

    def note_quota(self, quota: QuotaInfo | None) -> None:
        """Remember CKW's quota headers; block until the reset when none is left."""
        if quota is None:
            return
        self._last_quota = quota
        if (
            quota.remaining is not None
            and quota.remaining <= 0
            and quota.reset_seconds is not None
            and quota.reset_seconds > 0
        ):
            self._block(quota.reset_seconds, REASON_QUOTA)

    # -- sending -------------------------------------------------------------

    async def call[T](
        self,
        func: Callable[[], Awaitable[T]],
        *,
        counts_toward_cap: bool = True,
        interactive: bool = False,
    ) -> T:
        """Send one request through the limiter and return its result.

        `func` performs exactly one HTTP request and raises the errors from
        `errors.py`. It may be called again for a retry.

        `counts_toward_cap` is False for logins and token refreshes: they are
        paced like everything else but do not use up the data budget.

        `interactive` is for requests made while the user waits in a config
        flow: a shorter pause, a single attempt, and neither the circuit
        breaker, the daily cap nor the backoff of a background request stops
        it (the user explicitly asked for it; it is still counted).
        """
        attempts = 1 if interactive else max(1, self.settings.max_attempts)
        for attempt in range(attempts):
            pause: float | None = None
            slept_until: float | None = None
            while True:
                async with self._lock:
                    self._check_allowed(counts_toward_cap, interactive)
                    now = self._clock()
                    ready_at = now
                    if self._last_request_end is not None:
                        if pause is None:
                            pause = self._rng.uniform(*self._pause_range(interactive))
                        ready_at = self._last_request_end + pause
                    if not interactive:
                        ready_at = max(ready_at, self._not_before)
                    wait = ready_at - now
                    # `slept_until`: the wait was already sat out, whatever a
                    # coarse or frozen clock says.
                    if wait <= 0 or (
                        slept_until is not None and ready_at <= slept_until
                    ):
                        done, value = await self._attempt(
                            func, counts_toward_cap, attempt, attempt + 1 >= attempts
                        )
                        break
                # Wait without the lock, then look again: another request may
                # have been sent in the meantime.
                slept_until = ready_at
                await self._wait(wait)
            if done:
                return value
            _LOGGER.debug("Retrying in %.0f s", value)
            await self._wait(value)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _attempt[T](
        self,
        func: Callable[[], Awaitable[T]],
        counts_toward_cap: bool,
        attempt: int,
        last: bool,
    ) -> tuple[bool, Any]:
        """Send once, with the lock held.

        Returns (True, result), or (False, seconds to wait before the next
        attempt). Raises when the call is over without a result.
        """
        settings = self.settings
        stamp = self._clock()
        if counts_toward_cap:
            # Before sending: a crash or a restart in the middle of a request
            # must not make it free.
            self._data_requests.append(stamp)
            self._changed()
        try:
            result = await self._send(func)
        except CkwForbiddenError:
            self._count_failure(counts_toward_cap)
            self._block(
                2 * settings.breaker_seconds * self._rng.uniform(1.0, 1.5),
                REASON_FORBIDDEN,
            )
            raise
        except CkwRetryableError as err:
            if (
                isinstance(err, CkwNotSentError)
                and counts_toward_cap
                and stamp in self._data_requests
            ):
                # Nothing reached CKW: the budget is for requests that did.
                self._data_requests.remove(stamp)
                self._changed()
            if self._count_failure(counts_toward_cap):
                self._block(
                    settings.breaker_seconds * self._rng.uniform(1.0, 1.5),
                    REASON_FAILURES,
                )
                raise
            delay = max(
                backoff_delay(
                    attempt, settings.backoff_base, settings.backoff_cap, self._rng
                ),
                err.retry_after or 0.0,
            )
            if last or delay > settings.max_inline_wait:
                # Not retried here. Make sure nothing else is sent before the
                # time CKW (or the backoff) asks for.
                self._block(
                    delay,
                    REASON_QUOTA
                    if isinstance(err, CkwRateLimitedError)
                    else REASON_BACKOFF,
                )
                raise
            _LOGGER.debug("Request failed (%s)", type(err).__name__)
            # Other background requests keep out until the retry is due.
            self._not_before = max(self._not_before, self._clock() + delay)
            return False, delay
        except CkwApiError:
            if self._count_failure(counts_toward_cap):
                self._block(
                    settings.breaker_seconds * self._rng.uniform(1.0, 1.5),
                    REASON_FAILURES,
                )
            else:
                self._changed()
            raise
        if self._failures or (counts_toward_cap and self._data_failures):
            self._failures = 0
            if counts_toward_cap:
                self._data_failures = 0
            self._changed()
        return True, result

    def _count_failure(self, is_data_request: bool) -> bool:
        """Count a failed attempt; return True when the breaker has to open."""
        self._failures += 1
        if is_data_request:
            self._data_failures += 1
        threshold = self.settings.breaker_threshold
        return self._failures >= threshold or self._data_failures >= threshold

    async def _send[T](self, func: Callable[[], Awaitable[T]]) -> T:
        try:
            return await func()
        finally:
            # The pause before the next request counts from here, whatever
            # the outcome was.
            self._last_request_end = self._clock()

    def _check_allowed(self, counts_toward_cap: bool, interactive: bool) -> None:
        now = self._clock()
        if not interactive and self._blocked_until > now:
            raise CircuitOpenError(
                f"requests paused ({self._blocked_reason})",
                retry_at=self._blocked_until,
            )
        if counts_toward_cap and not interactive:
            self._data_requests = prune_window(self._data_requests, now)
            if len(self._data_requests) >= self.settings.daily_cap:
                raise DailyCapReachedError(
                    "daily request cap reached",
                    retry_at=min(self._data_requests) + DAY_SECONDS,
                )

    def _pause_range(self, interactive: bool) -> tuple[float, float]:
        if interactive:
            return INTERACTIVE_PAUSE_SECONDS
        return self.settings.pause_min, self.settings.pause_max

    async def _wait(self, seconds: float) -> None:
        if self._sleep is not None:
            await self._sleep(seconds)
        else:
            await _default_sleep(seconds)

    def _block(self, seconds: float, reason: str) -> None:
        until = self._clock() + seconds
        if until > self._blocked_until:
            self._blocked_until = until
            self._blocked_reason = reason
            _LOGGER.warning(
                "Pausing all requests to CKW until %s (%s)",
                datetime.fromtimestamp(until, tz=UTC).isoformat(timespec="minutes"),
                reason,
            )
            if self._on_block is not None:
                self._on_block()
        self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()
