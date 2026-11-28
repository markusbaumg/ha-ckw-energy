"""CKW Energy: electricity consumption and cost from CKW as long-term statistics."""

import asyncio
from collections.abc import Coroutine
import contextlib
from dataclasses import dataclass
from datetime import tzinfo
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .auth import TokenManager
from .backend import CkwBackend
from .const import (
    CKW_TIME_ZONE,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_METHOD,
    CONF_TOKEN,
    DOMAIN,
    METHOD_OPENENERGY,
    METHOD_PORTAL,
    STORAGE_KEY_ENTRY,
    STORAGE_VERSION,
)
from .coordinator import CkwCoordinator
from .limiter import RequestLimiter
from .oauth import OpenEnergyOAuth2Implementation, make_refresh
from .openenergy import OpenEnergyBackend, OpenEnergyClient
from .portal import PortalBackend, PortalClient
from .portal_login import make_portal_refresh
from .throttle import async_apply_limiter_settings, async_get_limiter

PLATFORMS: list[Platform] = [Platform.SENSOR]


@dataclass(slots=True)
class CkwRuntimeData:
    """What a loaded config entry keeps in memory."""

    coordinator: CkwCoordinator
    backend: CkwBackend
    limiter: RequestLimiter


type CkwConfigEntry = ConfigEntry[CkwRuntimeData]

# How long an unload waits for the answer to a token refresh that is already
# on the wire (the new refresh token must be stored before a reload reads it).
UNLOAD_REFRESH_WAIT_SECONDS = 30.0


@callback
def async_create_backend(
    hass: HomeAssistant, entry: ConfigEntry, limiter: RequestLimiter, ckw_tz: tzinfo
) -> CkwBackend:
    """Build the backend for the entry's sign-in method.

    This is the only place that knows which backends exist. `ckw_tz` is the
    time zone CKW's local timestamps are in.
    """

    @callback
    def _persist(token: dict[str, Any]) -> None:
        # Called by TokenManager right after every refresh, before the new
        # token is used: a rotated refresh token must never be lost.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKEN: token}
        )

    def _spawn(coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        # A task Home Assistant knows about: it is not cancelled with the
        # entry's background work and is waited for at shutdown.
        return hass.async_create_task(coro, f"{DOMAIN} token refresh")

    method = entry.data.get(CONF_METHOD)
    if method == METHOD_OPENENERGY:
        implementation = OpenEnergyOAuth2Implementation(
            hass, entry.data[CONF_CLIENT_ID], entry.data.get(CONF_CLIENT_SECRET) or ""
        )
        tokens = TokenManager(
            entry.data[CONF_TOKEN],
            refresh=make_refresh(implementation),
            persist=_persist,
            limiter=limiter,
            spawn=_spawn,
        )
        client = OpenEnergyClient(async_get_clientsession(hass))
        return OpenEnergyBackend(client, tokens, limiter)
    if method == METHOD_PORTAL:
        session = async_get_clientsession(hass)
        tokens = TokenManager(
            entry.data[CONF_TOKEN],
            refresh=make_portal_refresh(session),
            persist=_persist,
            limiter=limiter,
            spawn=_spawn,
        )
        return PortalBackend(PortalClient(session), tokens, limiter, ckw_tz)
    raise ConfigEntryError(f"Unknown sign-in method: {method}")


async def async_setup_entry(hass: HomeAssistant, entry: CkwConfigEntry) -> bool:
    """Set up from a config entry. Does not contact CKW."""
    limiter = await async_get_limiter(hass)
    ckw_tz = await dt_util.async_get_time_zone(CKW_TIME_ZONE)
    if ckw_tz is None:
        raise ConfigEntryError(f"Time zone {CKW_TIME_ZONE} is not available")
    backend = async_create_backend(hass, entry, limiter, ckw_tz)
    async_apply_limiter_settings(hass, limiter, including=entry.entry_id)

    coordinator = CkwCoordinator(hass, entry, backend, limiter, ckw_tz)
    await coordinator.async_initialize()
    entry.async_on_unload(coordinator.async_shutdown_timers)

    entry.runtime_data = CkwRuntimeData(
        coordinator=coordinator,
        backend=backend,
        limiter=limiter,
    )
    # No update listener: token refreshes update the entry's data all the
    # time and must not reload it. A change of options reloads through
    # OptionsFlowWithReload, a new sign-in through the reauth flow.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CkwConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Stop the work in progress now instead of leaving it to Home
        # Assistant, then let a token refresh that CKW is already answering
        # store its (rotated) refresh token before anything reads the entry
        # again.
        entry.runtime_data.coordinator.async_shutdown_timers()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(UNLOAD_REFRESH_WAIT_SECONDS):
                await entry.runtime_data.backend.tokens.async_wait_idle()
        async_apply_limiter_settings(
            hass, entry.runtime_data.limiter, excluding=entry.entry_id
        )
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the entry's stored progress. Imported statistics are kept."""
    store: Store[dict[str, Any]] = Store(
        hass, STORAGE_VERSION, STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
    )
    await store.async_remove()
