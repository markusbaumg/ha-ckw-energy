"""Token handling shared by both sign-in methods.

No Home Assistant imports. A backend supplies the function that performs the
refresh request; this class decides when to call it, serialises the calls,
sends them through the shared limiter and hands every new token to the
`persist` callback before anything else can use it.

Refresh tokens rotate: once CKW has answered a refresh request, the old token
is dead. The request and the storing of its answer therefore run in a task of
their own that a cancelled caller (entry reload, Home Assistant stopping) does
not take down with it.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
import logging
from typing import Any

from .errors import CkwAuthError
from .limiter import RequestLimiter, wall_clock

_LOGGER = logging.getLogger(__name__)

# An access token is replaced when it has less than this many seconds left.
# The limiter may pause up to its maximum before the request leaves, so the
# effective margin is this plus the limiter's longest pause.
ACCESS_TOKEN_MARGIN_SECONDS = 30.0

# Two refreshes closer together than this say nothing about whether a refresh
# moves the end of the session.
SESSION_END_MIN_ELAPSED_SECONDS = 60.0

# Parts of a token answer that are not needed: the id_token carries name and
# e-mail address, session_state is Keycloak's id of the login session.
_DROPPED_TOKEN_KEYS = ("id_token", "session_state")
# Marks a stored token whose refresh token CKW has rejected. It is written to
# the config entry, so a restart or reload does not send the dead token again.
# A new sign-in replaces the whole token and with it this mark.
TOKEN_REJECTED = "rejected"  # noqa: S105 (a key, not a secret)

type RefreshFunc = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
type SpawnFunc = Callable[[Coroutine[Any, Any, Any]], asyncio.Future[Any]]


def clean_token(token: Mapping[str, Any]) -> dict[str, Any]:
    """Return a token answer without the parts that must not be stored."""
    return {
        key: value for key, value in token.items() if key not in _DROPPED_TOKEN_KEYS
    }


def _session_end_fixed(
    previous: Mapping[str, Any] | None, new_end: float | None, now: float
) -> bool | None:
    """Tell whether refreshing moves the end of the login session.

    True: the end stayed where it was although time has passed, so it is an
    absolute end and refreshing does not keep the session alive any longer.
    False: the end moved along. None: not known (yet).
    """
    if previous is None:
        return None
    known = previous.get("session_end_fixed")
    known = known if isinstance(known, bool) else None
    old_end = previous.get("refresh_expires_at")
    refreshed_at = previous.get("refreshed_at")
    if (
        new_end is None
        or isinstance(old_end, bool)
        or not isinstance(old_end, (int, float))
        or isinstance(refreshed_at, bool)
        or not isinstance(refreshed_at, (int, float))
    ):
        return known
    elapsed = now - refreshed_at
    if elapsed < SESSION_END_MIN_ELAPSED_SECONDS:
        return known
    return (new_end - old_end) < elapsed / 2


def stamp_token(
    token: Mapping[str, Any], now: float, previous: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Return a token response with absolute expiry times added.

    `expires_at` is when the access token ends, `refresh_expires_at` when the
    refresh token (the login session) ends. Keycloak reports the latter as
    `refresh_expires_in`; 0 or a missing value means it is not known.

    `previous` is the stamped token this one replaces, if it comes from a
    refresh. Comparing the two session ends shows whether a refresh extends
    the session; the verdict is kept as `session_end_fixed`.

    The `id_token` and `session_state` are left out: they are not needed, and
    the `id_token` holds personal data.
    """
    stamped = clean_token(token)
    try:
        expires_in = float(stamped.get("expires_in", 0))
    except TypeError, ValueError:
        expires_in = 0.0
    stamped["expires_at"] = now + expires_in
    try:
        refresh_expires_in = float(stamped.get("refresh_expires_in") or 0)
    except TypeError, ValueError:
        refresh_expires_in = 0.0
    stamped["refresh_expires_at"] = (
        now + refresh_expires_in if refresh_expires_in > 0 else None
    )
    stamped["refreshed_at"] = now
    stamped["session_end_fixed"] = _session_end_fixed(
        previous, stamped["refresh_expires_at"], now
    )
    return stamped


class TokenManager:
    """Keep one login session's tokens valid."""

    def __init__(
        self,
        token: Mapping[str, Any],
        *,
        refresh: RefreshFunc,
        persist: Callable[[dict[str, Any]], None],
        limiter: RequestLimiter,
        clock: Callable[[], float] = wall_clock,
        spawn: SpawnFunc = asyncio.ensure_future,
    ) -> None:
        """Start from the stored token.

        `refresh` sends one refresh request for the given token and returns
        the token endpoint's answer merged over the old token. It raises
        CkwAuthError when the session is rejected.

        `spawn` starts the task that sends a refresh request and stores its
        answer. Home Assistant passes its own task factory, so that it waits
        for such a task when it stops.
        """
        self._token = dict(token)
        self._refresh = refresh
        self._persist = persist
        self._limiter = limiter
        self._clock = clock
        self._spawn = spawn
        self._lock = asyncio.Lock()
        # The refresh request whose answer is still on its way.
        self._pending: asyncio.Future[Any] | None = None
        # CKW rejected the refresh token (stored with the token, so it is
        # known after a restart too), or rejected a freshly refreshed access
        # token (known until the entry is loaded again): nothing is sent for
        # this session any more.
        self._rejected = self._token.get(TOKEN_REJECTED) is True
        self._listeners: list[Callable[[], None]] = []

    @property
    def token(self) -> dict[str, Any]:
        """Return the current token data."""
        return self._token

    @property
    def session_expires_at(self) -> float | None:
        """Return when the login session ends (epoch seconds), if known."""
        value = self._token.get("refresh_expires_at")
        return float(value) if isinstance(value, (int, float)) else None

    @property
    def session_remaining(self) -> float | None:
        """Return the seconds left in the login session, if known."""
        expires_at = self.session_expires_at
        return None if expires_at is None else expires_at - self._clock()

    @property
    def session_end_fixed(self) -> bool:
        """Return True once a refresh has shown that it does not move the end."""
        return self._token.get("session_end_fixed") is True

    @property
    def rejected(self) -> bool:
        """Return True when CKW has ended this session; only a sign-in helps."""
        return self._rejected

    def mark_rejected(self) -> None:
        """Stop using this session until the entry is loaded again.

        For a session whose refresh still works but whose access tokens the
        data API does not accept. Not stored: a restart tries once more.
        """
        self._rejected = True

    def access_token_usable(self) -> bool:
        """Return True while the access token has not reached its expiry."""
        try:
            expires_at = float(self._token.get("expires_at") or 0)
        except TypeError, ValueError:
            return False
        return expires_at > self._clock()

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Call `listener` after every successful refresh."""
        self._listeners.append(listener)

    def _access_token_valid(self) -> bool:
        margin = ACCESS_TOKEN_MARGIN_SECONDS + self._limiter.settings.pause_max
        try:
            expires_at = float(self._token.get("expires_at") or 0)
        except TypeError, ValueError:
            expires_at = 0.0
        return bool(self._token.get("access_token")) and (
            expires_at > self._clock() + margin
        )

    async def async_get_access_token(self, *, interactive: bool = False) -> str:
        """Return an access token that is valid long enough for one request."""
        async with self._lock:
            await self.async_wait_idle()
            if self._rejected:
                raise CkwAuthError("login session ended")
            if not self._access_token_valid():
                await self._async_refresh_locked(interactive)
            return str(self._token["access_token"])

    async def async_refresh(self, *, interactive: bool = False) -> None:
        """Refresh now, whatever the access token's age."""
        async with self._lock:
            await self._async_refresh_locked(interactive)

    async def async_wait_idle(self) -> None:
        """Wait until no refresh answer is on its way any more.

        After a caller was cancelled in the middle of a refresh, the request
        goes on by itself. Whoever needs the token next (or unloads the
        entry) waits here until its answer is stored.
        """
        pending = self._pending
        if pending is not None and not pending.done():
            await asyncio.shield(pending)

    async def _async_refresh_locked(self, interactive: bool) -> None:
        await self.async_wait_idle()
        if self._rejected:
            raise CkwAuthError("login session ended")
        if not self._token.get("refresh_token"):
            raise CkwAuthError("no refresh token stored")
        remaining = self.session_remaining
        if remaining is not None and remaining <= 0:
            raise CkwAuthError("login session expired")

        await self._limiter.call(
            self._async_send_refresh,
            counts_toward_cap=False,
            interactive=interactive,
        )
        _LOGGER.debug("Login session refreshed")
        for listener in list(self._listeners):
            listener()

    async def _async_send_refresh(self) -> None:
        """Send one refresh request; its answer is stored even if we are cancelled."""
        task = self._spawn(self._async_refresh_and_store(dict(self._token)))
        self._pending = task
        error = await asyncio.shield(task)
        if error is not None:
            raise error

    async def _async_refresh_and_store(self, old: dict[str, Any]) -> Exception | None:
        """Refresh and store. Errors are returned: the caller may be gone."""
        try:
            new = await self._refresh(old)
            if not new.get("access_token"):
                raise CkwAuthError("refresh returned no access token")
        except CkwAuthError as err:
            self._rejected = True
            # Remember it with the token: after a restart or a reload the
            # dead refresh token must not go to CKW again.
            self._token = {**self._token, TOKEN_REJECTED: True}
            self._persist(dict(self._token))
            return err
        except Exception as err:  # handed to the caller, who may be gone
            return err
        # Refresh tokens rotate: the old one may already be dead. Store the new
        # one before anything else happens.
        self._token = stamp_token(new, self._clock(), previous=old)
        self._persist(dict(self._token))
        return None
