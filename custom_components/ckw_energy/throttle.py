"""Home Assistant glue for the one request limiter all entries share.

CKW sees one household, however many config entries or config flows exist,
so there is a single limiter per Home Assistant instance. Its request history
and circuit breaker survive restarts.
"""

import asyncio
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, STORAGE_KEY_LIMITER, STORAGE_VERSION
from .limiter import LimiterSettings, RequestLimiter
from .settings import EntrySettings

SAVE_DELAY_SECONDS = 10

_ACTIVE_STATES = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)

DATA_LIMITER: HassKey[asyncio.Future[RequestLimiter]] = HassKey(f"{DOMAIN}_limiter")


async def async_get_limiter(hass: HomeAssistant) -> RequestLimiter:
    """Return the shared limiter, creating and restoring it on first use."""
    if (future := hass.data.get(DATA_LIMITER)) is not None:
        return await future

    future = hass.data[DATA_LIMITER] = hass.loop.create_future()
    try:
        store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY_LIMITER)
        limiter: RequestLimiter

        @callback
        def _save() -> None:
            store.async_delay_save(limiter.as_dict, SAVE_DELAY_SECONDS)

        @callback
        def _notify() -> None:
            # A pause concerns every entry, whichever request caused it.
            for entry in hass.config_entries.async_entries(DOMAIN):
                runtime = getattr(entry, "runtime_data", None)
                if entry.state is ConfigEntryState.LOADED and runtime is not None:
                    runtime.coordinator.async_update_listeners()

        limiter = RequestLimiter(on_change=_save, on_block=_notify)
        limiter.restore(await store.async_load())
    except BaseException as err:
        hass.data.pop(DATA_LIMITER, None)
        future.set_exception(err)
        raise
    future.set_result(limiter)
    return limiter


@callback
def async_apply_limiter_settings(
    hass: HomeAssistant,
    limiter: RequestLimiter,
    *,
    including: str | None = None,
    excluding: str | None = None,
) -> None:
    """Set the limiter to the strictest options of all active entries.

    `including` names an entry that is being set up right now (not yet in the
    loaded state), `excluding` one that is being unloaded (still loaded).
    Entries whose setup is still running count as well: at start-up Home
    Assistant sets up all entries of an integration side by side.
    """
    settings: LimiterSettings | None = None
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == excluding or (
            entry.state not in _ACTIVE_STATES and entry.entry_id != including
        ):
            continue
        current = EntrySettings.from_options(entry.options).limiter_settings()
        settings = current if settings is None else settings.strictest(current)
    limiter.settings = settings or LimiterSettings()
