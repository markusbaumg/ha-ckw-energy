"""Constants for the CKW Energy integration.

This module has no Home Assistant imports so the pure-logic modules can use it.
"""

from typing import Final

DOMAIN: Final = "ckw_energy"

# --- Config entry data -------------------------------------------------------
CONF_METHOD: Final = "method"
METHOD_OPENENERGY: Final = "openenergy"
METHOD_PORTAL: Final = "portal"

CONF_CLIENT_ID: Final = "client_id"
CONF_CLIENT_SECRET: Final = "client_secret"
CONF_TOKEN: Final = "token"
# Method B keeps the e-mail address (to show it at the next sign-in) and the
# tokens. The password and the SMS code are never stored.
CONF_EMAIL: Final = "email"
# Form fields of method B's sign-in. They exist in the flow only.
FIELD_PASSWORD: Final = "password"
FIELD_CODE: Final = "code"
CONF_ACCOUNT_ID: Final = "account_id"
CONF_DELIVERY_POINTS: Final = "delivery_points"

# --- CKW endpoints -----------------------------------------------------------
KEYCLOAK_REALM_URL: Final = "https://id.ckw.ch/realms/CKW-prod"
OAUTH_AUTHORIZE_URL: Final = f"{KEYCLOAK_REALM_URL}/protocol/openid-connect/auth"
OAUTH_TOKEN_URL: Final = f"{KEYCLOAK_REALM_URL}/protocol/openid-connect/token"
OPENENERGY_BASE_URL: Final = "https://e-customer-smartmeter.de-c1.eu1.cloudhub.io/api"
OPENENERGY_SCOPE: Final = "openid"

# Method B: the myCKW portal (docs/portal-api.md).
PORTAL_CLIENT_ID: Final = "dtp-web"
PORTAL_REDIRECT_URI: Final = "https://my.ckw.ch/"
PORTAL_SCOPE: Final = "openid email profile"
PORTAL_API_BASE_URL: Final = "https://dtp-apim.azure-api.net"
PORTAL_MARKET: Final = "regulated"

# CKW reports calendar days in Swiss local time.
CKW_TIME_ZONE: Final = "Europe/Zurich"

# --- Options: key, default, lowest and highest value the user may choose ------
CONF_PAUSE_MIN: Final = "pause_min_seconds"
DEFAULT_PAUSE_MIN: Final = 5
MIN_PAUSE_MIN: Final = 3
MAX_PAUSE_MIN: Final = 60

CONF_PAUSE_MAX: Final = "pause_max_seconds"
DEFAULT_PAUSE_MAX: Final = 20
MIN_PAUSE_MAX: Final = 6
# Kept well below the access token lifetime (300 s at CKW), so a token fetched
# before the pause is still valid when the request leaves.
MAX_PAUSE_MAX: Final = 120
# The upper bound must exceed the lower one by at least this much, otherwise the
# pause would not be random any more.
MIN_PAUSE_SPREAD: Final = 3

CONF_DAILY_CAP: Final = "daily_request_cap"
DEFAULT_DAILY_CAP: Final = 40
MIN_DAILY_CAP: Final = 4
MAX_DAILY_CAP: Final = 100

CONF_WINDOW_START: Final = "window_start"
DEFAULT_WINDOW_START: Final = "05:00:00"
CONF_WINDOW_END: Final = "window_end"
DEFAULT_WINDOW_END: Final = "09:00:00"
# Shortest allowed update window, so the daily request time stays unpredictable.
MIN_WINDOW_MINUTES: Final = 60

CONF_HISTORY_DAYS: Final = "history_days"
DEFAULT_HISTORY_DAYS: Final = 730
MIN_HISTORY_DAYS: Final = 0
MAX_HISTORY_DAYS: Final = 1830

CONF_BACKFILL_GAP_MIN: Final = "backfill_gap_min_minutes"
DEFAULT_BACKFILL_GAP_MIN: Final = 4
MIN_BACKFILL_GAP_MIN: Final = 2
MAX_BACKFILL_GAP_MIN: Final = 240

CONF_BACKFILL_GAP_MAX: Final = "backfill_gap_max_minutes"
DEFAULT_BACKFILL_GAP_MAX: Final = 12
MIN_BACKFILL_GAP_MAX: Final = 4
MAX_BACKFILL_GAP_MAX: Final = 480
MIN_BACKFILL_GAP_SPREAD: Final = 2

CONF_OVERLAP_DAYS: Final = "overlap_days"
DEFAULT_OVERLAP_DAYS: Final = 7
MIN_OVERLAP_DAYS: Final = 1
MAX_OVERLAP_DAYS: Final = 30

CONF_CHUNK_DAYS: Final = "chunk_days"
DEFAULT_CHUNK_DAYS: Final = 7
MIN_CHUNK_DAYS: Final = 1
MAX_CHUNK_DAYS: Final = 31

# --- Fixed pacing ------------------------------------------------------------
# Pause before a request made while the user waits in a config flow.
INTERACTIVE_PAUSE_SECONDS: Final = (2.0, 6.0)
# After an interruption longer than the re-import window, the missed days are
# fetched this far back at least (further if the history depth is larger).
CATCH_UP_MAX_DAYS: Final = 90
# Consecutive days without any data after which the backfill stops. Counted
# in days, not in requests: with one day per request a short hole in CKW's
# data must not end the history.
BACKFILL_EMPTY_DAYS_STOP: Final = 21

# --- Storage -----------------------------------------------------------------
STORAGE_VERSION: Final = 1
STORAGE_KEY_LIMITER: Final = f"{DOMAIN}.limiter"
STORAGE_KEY_ENTRY: Final = f"{DOMAIN}.{{entry_id}}"
