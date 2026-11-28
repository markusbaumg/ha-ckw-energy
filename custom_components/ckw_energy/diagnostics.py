"""Diagnostics download, with everything personal or secret removed."""

from datetime import UTC, datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import CkwConfigEntry
from .const import CONF_DELIVERY_POINTS

REDACTED = "**REDACTED**"

# Keys whose values never leave the system, wherever they appear.
TO_REDACT = {
    # secrets
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
    "password",
    "code",
    "code_verifier",
    "session_state",
    # identifiers and personal data
    "client_id",
    "account_id",
    "unique_id",
    "title",
    "id",
    "gpnr",
    "deliverypointnumber",
    "meterId",
    "locationId",
    "location_id",
    "extra",
    "email",
    "username",
    "name",
    "phone",
    "address",
}


def _iso(timestamp: float | None) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CkwConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry.

    Delivery points appear by slug (the last six characters) only. Tokens,
    client id, customer and metering point numbers are redacted; of the token
    only its expiry times are reported.
    """
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    limiter = runtime.limiter
    slug_by_id = {point.id: point.slug for point in coordinator.delivery_points}
    token = runtime.backend.tokens.token
    quota = limiter.last_quota

    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "delivery_points": [
            {
                "slug": item.get("slug"),
                "kind": item.get("kind"),
                "supply_start": item.get("supply_start"),
                "supply_end": item.get("supply_end"),
            }
            for item in entry.data.get(CONF_DELIVERY_POINTS, [])
        ],
        "session": {
            "access_token_expires_at": _iso(token.get("expires_at")),
            "session_expires_at": _iso(token.get("refresh_expires_at")),
            "last_refresh": _iso(token.get("refreshed_at")),
            "has_refresh_token": bool(token.get("refresh_token")),
        },
        "limiter": {
            "pause_seconds": [limiter.settings.pause_min, limiter.settings.pause_max],
            "daily_cap": limiter.settings.daily_cap,
            "data_requests_last_24h": limiter.data_requests_last_day(),
            "paused_until": _iso(limiter.blocked_until),
            "paused_reason": limiter.blocked_reason,
            "ckw_quota": {
                "limit": quota.limit,
                "remaining": quota.remaining,
                "reset_seconds": quota.reset_seconds,
            }
            if quota
            else None,
        },
        "progress": async_redact_data(coordinator.state, TO_REDACT),
        "last_update_success": coordinator.last_update_success,
        "summaries": {
            slug_by_id.get(point_id, REDACTED): {
                "last_measurement": summary.last_measurement.isoformat()
                if summary.last_measurement
                else None,
                "last_day": summary.last_day.isoformat() if summary.last_day else None,
                "last_day_energy": summary.last_day_energy,
            }
            for point_id, summary in (coordinator.data or {}).items()
        },
    }
