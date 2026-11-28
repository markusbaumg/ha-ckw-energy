"""Config flow: a menu with the two sign-in methods, reauth, and the options.

Method A (OpenEnergy) sends the user to CKW's login page in the browser.
Method B (myCKW portal login) asks for e-mail and password, then for the SMS
code, and performs the login itself (`portal_login.PortalLogin`). The password
and the code are handed to that login and never stored.
"""

from collections.abc import Awaitable, Callable, Mapping
import logging
import re
import time
from typing import Any, override

import aiohttp
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.config_entry_oauth2_flow import (
    MY_AUTH_CALLBACK_PATH,
    AbstractOAuth2FlowHandler,
)
from homeassistant.util import dt as dt_util
import probatio

from . import const as c
from .auth import TokenManager, stamp_token
from .backend import CkwBackend
from .errors import (
    CkwAuthError,
    CkwError,
    CkwForbiddenError,
    CkwLoginError,
    CkwLoginExpiredError,
    CkwLoginRejectedError,
    CkwLoginUnexpectedError,
    CkwRateLimitedError,
    CkwTransientError,
)
from .logic import assign_slugs
from .model import Account, DeliveryPoint
from .oauth import OpenEnergyOAuth2Implementation, make_refresh
from .openenergy import OpenEnergyBackend, OpenEnergyClient
from .portal import PortalBackend, PortalClient
from .portal_login import LoginState, PortalLogin, make_portal_refresh
from .settings import validate_options
from .throttle import async_get_limiter

_LOGGER = logging.getLogger(__name__)

DOCS_URL = "https://github.com/markusbaumg/ha-ckw-energy#setup"

_PASSWORD = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


STEP_PORTAL = c.METHOD_PORTAL
STEP_PORTAL_REAUTH = "portal_reauth"
STEP_PORTAL_CODE = "portal_code"
STEP_ACCOUNT_RETRY = "account_retry"
# How often the account lookup is tried in one flow before it gives up.
MAX_ACCOUNT_LOOKUPS = 3

type FinishFunc = Callable[[Account], Awaitable[ConfigFlowResult]]

_EMAIL = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.EMAIL, autocomplete="username"
    )
)
_CODE = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.TEXT, autocomplete="one-time-code"
    )
)
_WHITESPACE = re.compile(r"\s+")


def _portal_schema(email: str = "") -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(c.CONF_EMAIL, default=email): _EMAIL,
            probatio.Required(c.FIELD_PASSWORD): _PASSWORD,
        }
    )


_PORTAL_REAUTH_SCHEMA = probatio.Schema(
    {probatio.Required(c.FIELD_PASSWORD): _PASSWORD}
)
_PORTAL_CODE_SCHEMA = probatio.Schema({probatio.Required(c.FIELD_CODE): _CODE})


def _ckw_message(err: CkwLoginError | None) -> str:
    """Return what CKW's login page showed, formatted for a form description.

    The name of the page in brackets (useful when reporting a problem, never
    personal), then the page's own message, already reduced to one line of
    plain text. Empty when there is neither.
    """
    if err is None or not (err.message or err.page_id):
        return ""
    label = f"CKW [{err.page_id}]" if err.page_id else "CKW"
    return f"\n\n{label}: «{err.message}»" if err.message else f"\n\n{label}"


def _client_schema(client_id: str = "") -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(c.CONF_CLIENT_ID, default=client_id): str,
            probatio.Optional(c.CONF_CLIENT_SECRET): _PASSWORD,
        }
    )


class CkwEnergyConfigFlow(AbstractOAuth2FlowHandler, domain=c.DOMAIN):
    """Add a CKW account, or sign in again."""

    DOMAIN = c.DOMAIN
    VERSION = 1

    def __init__(self) -> None:
        """Start without credentials."""
        super().__init__()
        self._client_id = ""
        self._client_secret = ""
        # Method B: the login in progress. Its HTTP session holds Keycloak's
        # cookies and must survive from the password step to the code step.
        self._portal_email = ""
        self._portal_login: PortalLogin | None = None
        self._portal_session: aiohttp.ClientSession | None = None
        # Signed in, but the account lookup failed: the backend (with the
        # fresh tokens, in memory only) and what to do with its answer.
        self._lookup: tuple[CkwBackend, FinishFunc] | None = None
        self._lookups = 0

    @property
    @override
    def logger(self) -> logging.Logger:
        """Return the logger the OAuth helper uses."""
        return _LOGGER

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> CkwEnergyOptionsFlow:
        """Return the options flow."""
        return CkwEnergyOptionsFlow()

    # -- entry point: choose the sign-in method --------------------------------

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose how to sign in."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[c.METHOD_OPENENERGY, c.METHOD_PORTAL],
            description_placeholders={"docs_url": DOCS_URL},
        )

    # -- method A: OpenEnergy ---------------------------------------------------

    async def async_step_openenergy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the client id CKW issued, then start the OAuth login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client_id = str(user_input.get(c.CONF_CLIENT_ID, "")).strip()
            if client_id:
                return await self._async_start_oauth(
                    client_id, str(user_input.get(c.CONF_CLIENT_SECRET) or "").strip()
                )
            errors[c.CONF_CLIENT_ID] = "client_id_required"
        return self.async_show_form(
            step_id=c.METHOD_OPENENERGY,
            data_schema=_client_schema(),
            errors=errors,
            description_placeholders={
                "redirect_uri": MY_AUTH_CALLBACK_PATH,
                "docs_url": DOCS_URL,
            },
        )

    async def _async_start_oauth(
        self, client_id: str, client_secret: str
    ) -> ConfigFlowResult:
        self._client_id = client_id
        self._client_secret = client_secret
        # The implementation holds the PKCE verifier; it lives on this flow
        # object until the browser comes back with the authorization code.
        self.flow_impl = OpenEnergyOAuth2Implementation(
            self.hass, client_id, client_secret
        )
        return await self.async_step_auth()

    @override
    async def async_oauth_create_entry(self, data: dict) -> ConfigFlowResult:
        """Tokens are here: look up the account, then create or update the entry."""
        limiter = await async_get_limiter(self.hass)
        assert isinstance(self.flow_impl, OpenEnergyOAuth2Implementation)
        # `stamp_token` leaves the id_token out: it holds name and e-mail
        # address and nothing needs it.
        tokens = TokenManager(
            stamp_token(data[c.CONF_TOKEN], time.time()),
            refresh=make_refresh(self.flow_impl),
            persist=lambda _token: None,
            limiter=limiter,
        )
        backend = OpenEnergyBackend(
            OpenEnergyClient(async_get_clientsession(self.hass)), tokens, limiter
        )

        async def _finish(account: Account) -> ConfigFlowResult:
            return await self._async_finish(
                method=c.METHOD_OPENENERGY,
                account=account,
                title="CKW Energy (OpenEnergy)",
                auth_data={
                    c.CONF_CLIENT_ID: self._client_id,
                    c.CONF_CLIENT_SECRET: self._client_secret,
                    c.CONF_TOKEN: tokens.token,
                },
            )

        return await self._async_discover(backend, _finish)

    # -- method B: myCKW portal login --------------------------------------------

    async def async_step_portal(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the myCKW e-mail and password, then start the login."""
        if user_input is not None:
            email = str(user_input.get(c.CONF_EMAIL, "")).strip()
            password = str(user_input.get(c.FIELD_PASSWORD, ""))
            self._portal_email = email
            if email and password:
                return await self._async_portal_credentials(email, password)
            return self._portal_form(STEP_PORTAL, "credentials_required")
        return self._portal_form(STEP_PORTAL)

    async def async_step_portal_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The portal session ended: ask for the password again."""
        if user_input is not None:
            password = str(user_input.get(c.FIELD_PASSWORD, ""))
            if password:
                return await self._async_portal_credentials(
                    self._portal_email, password
                )
            return self._portal_form(STEP_PORTAL_REAUTH, "credentials_required")
        return self._portal_form(STEP_PORTAL_REAUTH)

    async def async_step_portal_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the code CKW sent by SMS and finish the login."""
        login = self._portal_login
        if login is None or login.state is not LoginState.CODE:
            return self._portal_form(self._portal_first_step, "login_expired")
        if user_input is None:
            return self._portal_form(STEP_PORTAL_CODE)
        code = _WHITESPACE.sub("", str(user_input.get(c.FIELD_CODE, "")))
        if not code:
            return self._portal_form(STEP_PORTAL_CODE, "code_required")
        try:
            await login.async_submit_code(code)
        except CkwLoginRejectedError as err:
            return self._portal_form(STEP_PORTAL_CODE, "invalid_code", err)
        except CkwError as err:
            return self._portal_failed(err)
        return await self._async_portal_finish(login)

    @property
    def _portal_first_step(self) -> str:
        return STEP_PORTAL_REAUTH if self.source == SOURCE_REAUTH else STEP_PORTAL

    def _portal_form(
        self, step_id: str, error: str | None = None, err: CkwLoginError | None = None
    ) -> ConfigFlowResult:
        """Show one of the three portal forms, with CKW's own message if any."""
        placeholders = {
            "docs_url": DOCS_URL,
            "email": self._portal_email,
            "message": _ckw_message(err),
        }
        if step_id == STEP_PORTAL:
            schema = _portal_schema(self._portal_email)
        elif step_id == STEP_PORTAL_REAUTH:
            schema = _PORTAL_REAUTH_SCHEMA
            placeholders["title"] = self._get_reauth_entry().title
        else:
            schema = _PORTAL_CODE_SCHEMA
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors={"base": error} if error else {},
            description_placeholders=placeholders,
        )

    def _portal_failed(self, err: CkwError) -> ConfigFlowResult:
        """Turn a failed login request into an abort or a form to try again.

        A refusal (403) or an exhausted quota ends the flow, so that nobody
        hammers CKW's login. Everything else returns to the first form; the
        login in progress is dropped and the next try starts a new one.
        """
        self._async_drop_portal_login()
        if isinstance(err, CkwForbiddenError):
            return self.async_abort(reason="portal_forbidden")
        if isinstance(err, CkwRateLimitedError):
            return self.async_abort(reason="rate_limited")
        step_id = self._portal_first_step
        if isinstance(err, CkwLoginExpiredError):
            return self._portal_form(step_id, "login_expired", err)
        if isinstance(err, CkwLoginUnexpectedError):
            return self._portal_form(step_id, "unexpected_page", err)
        if isinstance(err, CkwLoginError):
            return self._portal_form(step_id, "login_failed", err)
        _LOGGER.debug("Login request failed: %s", type(err).__name__)
        return self._portal_form(step_id, "cannot_connect")

    async def _async_portal_credentials(
        self, email: str, password: str
    ) -> ConfigFlowResult:
        """Send e-mail and password to CKW; continue with the code or finish.

        After a rejected password the same login is used for the next try,
        as a browser would do.
        """
        try:
            login = self._portal_login
            if login is None or login.state is not LoginState.CREDENTIALS:
                self._async_drop_portal_login()
                limiter = await async_get_limiter(self.hass)
                # A session of its own: the login depends on Keycloak's cookies.
                self._portal_session = async_create_clientsession(
                    self.hass, auto_cleanup=False
                )
                login = self._portal_login = PortalLogin(self._portal_session, limiter)
                await login.async_start()
            state = await login.async_submit_credentials(email, password)
        except CkwLoginRejectedError as err:
            return self._portal_form(self._portal_first_step, "invalid_auth", err)
        except CkwError as err:
            return self._portal_failed(err)
        if state is LoginState.DONE:
            return await self._async_portal_finish(login)
        return self._portal_form(STEP_PORTAL_CODE)

    async def _async_portal_finish(self, login: PortalLogin) -> ConfigFlowResult:
        """Tokens are here: look up accounts and contracts, then finish."""
        token = login.token
        self._async_drop_portal_login()
        limiter = await async_get_limiter(self.hass)
        ckw_tz = await dt_util.async_get_time_zone(c.CKW_TIME_ZONE)
        if ckw_tz is None:
            # Setting the entry up would fail for the same reason.
            return self.async_abort(reason="no_time_zone")
        session = async_get_clientsession(self.hass)
        tokens = TokenManager(
            token,
            refresh=make_portal_refresh(session),
            persist=lambda _token: None,
            limiter=limiter,
        )
        backend = PortalBackend(PortalClient(session), tokens, limiter, ckw_tz)

        async def _finish(account: Account) -> ConfigFlowResult:
            return await self._async_finish(
                method=c.METHOD_PORTAL,
                account=account,
                title="CKW Energy (myCKW)",
                auth_data={
                    c.CONF_EMAIL: self._portal_email,
                    c.CONF_TOKEN: tokens.token,
                },
            )

        return await self._async_discover(backend, _finish)

    @callback
    def _async_drop_portal_login(self) -> None:
        """Forget the login in progress and its cookies."""
        self._portal_login = None
        if self._portal_session is not None:
            self._portal_session.detach()
            self._portal_session = None

    @callback
    @override
    def async_remove(self) -> None:
        """The flow is over, finished or not: nothing of the login is kept."""
        self._async_drop_portal_login()
        self._lookup = None

    # -- shared end of both methods ------------------------------------------------

    async def _async_discover(
        self, backend: CkwBackend, finish: FinishFunc
    ) -> ConfigFlowResult:
        """Ask CKW for the account and hand it to `finish`.

        A refusal, a rejected login or an exhausted quota ends the flow. A
        passing problem (timeout, 5xx) does not: the user has just signed in,
        with the portal method by password and SMS code, and must not have to
        do that again because one request failed. The tokens stay on this
        flow object and a form offers to repeat the lookup alone.
        """
        self._lookups += 1
        try:
            account = await backend.async_discover(interactive=True)
        except CkwForbiddenError:
            return self.async_abort(
                reason="forbidden"
                if backend.method == c.METHOD_OPENENERGY
                else "portal_forbidden"
            )
        except CkwAuthError:
            return self.async_abort(reason="invalid_auth")
        except CkwRateLimitedError:
            return self.async_abort(reason="rate_limited")
        except CkwError as err:
            _LOGGER.debug("Account lookup failed: %s", type(err).__name__)
            if (
                not isinstance(err, CkwTransientError)
                or self._lookups >= MAX_ACCOUNT_LOOKUPS
            ):
                return self.async_abort(reason="cannot_connect")
            self._lookup = (backend, finish)
            return self.async_show_form(
                step_id=STEP_ACCOUNT_RETRY,
                data_schema=probatio.Schema({}),
                errors={"base": "account_unreachable"},
            )
        self._lookup = None
        return await finish(account)

    async def async_step_account_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Repeat the account lookup with the tokens of the finished sign-in."""
        if self._lookup is None:
            return self.async_abort(reason="cannot_connect")
        if user_input is None:
            return self.async_show_form(
                step_id=STEP_ACCOUNT_RETRY, data_schema=probatio.Schema({})
            )
        return await self._async_discover(*self._lookup)

    async def _async_finish(
        self,
        *,
        method: str,
        account: Account,
        title: str,
        auth_data: dict[str, Any],
    ) -> ConfigFlowResult:
        """Create the entry, or update it after a reauth. Same for every method."""
        if not account.meters:
            return self.async_abort(reason="no_meters")

        await self.async_set_unique_id(f"{method}_{account.id}")

        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            entry = self._get_reauth_entry()
            return self.async_update_reload_and_abort(
                entry,
                data_updates={
                    **auth_data,
                    c.CONF_DELIVERY_POINTS: self._delivery_points(account, entry),
                },
            )

        self._abort_if_unique_id_configured()
        # The same household through the other sign-in method would write the
        # same statistics twice.
        wanted = {meter.id for meter in account.meters}
        for other in self._async_current_entries():
            known = {item["id"] for item in other.data.get(c.CONF_DELIVERY_POINTS, [])}
            if wanted & known:
                return self.async_abort(reason="already_configured")

        return self.async_create_entry(
            title=title,
            data={
                c.CONF_METHOD: method,
                c.CONF_ACCOUNT_ID: account.id,
                **auth_data,
                c.CONF_DELIVERY_POINTS: self._delivery_points(account, None),
            },
        )

    def _delivery_points(
        self, account: Account, entry: ConfigEntry | None
    ) -> list[dict[str, Any]]:
        """Give meters their slugs; meters an entry already has keep theirs.

        Slugs are part of the statistic ids, so they must never change and must
        not repeat across entries.
        """
        existing: dict[str, DeliveryPoint] = {}
        taken: set[str] = set()
        for other in self._async_current_entries():
            for item in other.data.get(c.CONF_DELIVERY_POINTS, []):
                point = DeliveryPoint.from_dict(item)
                taken.add(point.slug)
                if entry is not None and other.entry_id == entry.entry_id:
                    existing[point.id] = point
        new = assign_slugs(
            [meter for meter in account.meters if meter.id not in existing], taken
        )
        return [point.as_dict() for point in (*existing.values(), *new)]

    # -- reauth ----------------------------------------------------------------------

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The login session ended; ask the user to sign in again."""
        if entry_data.get(c.CONF_METHOD) == c.METHOD_PORTAL:
            # Only the e-mail address was kept; password and code are asked again.
            self._portal_email = str(entry_data.get(c.CONF_EMAIL, ""))
            return await self.async_step_portal_reauth()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm (or correct) the client id, then run the OAuth login again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            client_id = str(user_input.get(c.CONF_CLIENT_ID, "")).strip()
            if client_id:
                # An empty secret field means: keep the stored one.
                secret = str(user_input.get(c.CONF_CLIENT_SECRET) or "").strip()
                return await self._async_start_oauth(
                    client_id, secret or entry.data.get(c.CONF_CLIENT_SECRET, "")
                )
            errors[c.CONF_CLIENT_ID] = "client_id_required"
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_client_schema(entry.data.get(c.CONF_CLIENT_ID, "")),
            errors=errors,
            description_placeholders={"title": entry.title},
        )


def _number(low: int, high: int, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=low, max=high, step=1, mode=selector.NumberSelectorMode.BOX
    )
    if unit is not None:
        # The selector rejects an explicit None.
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


_INT_OPTIONS: tuple[tuple[str, int, int, int, str | None], ...] = (
    (c.CONF_PAUSE_MIN, c.DEFAULT_PAUSE_MIN, c.MIN_PAUSE_MIN, c.MAX_PAUSE_MIN, "s"),
    (c.CONF_PAUSE_MAX, c.DEFAULT_PAUSE_MAX, c.MIN_PAUSE_MAX, c.MAX_PAUSE_MAX, "s"),
    (c.CONF_DAILY_CAP, c.DEFAULT_DAILY_CAP, c.MIN_DAILY_CAP, c.MAX_DAILY_CAP, None),
    (
        c.CONF_HISTORY_DAYS,
        c.DEFAULT_HISTORY_DAYS,
        c.MIN_HISTORY_DAYS,
        c.MAX_HISTORY_DAYS,
        "d",
    ),
    (
        c.CONF_BACKFILL_GAP_MIN,
        c.DEFAULT_BACKFILL_GAP_MIN,
        c.MIN_BACKFILL_GAP_MIN,
        c.MAX_BACKFILL_GAP_MIN,
        "min",
    ),
    (
        c.CONF_BACKFILL_GAP_MAX,
        c.DEFAULT_BACKFILL_GAP_MAX,
        c.MIN_BACKFILL_GAP_MAX,
        c.MAX_BACKFILL_GAP_MAX,
        "min",
    ),
    (
        c.CONF_OVERLAP_DAYS,
        c.DEFAULT_OVERLAP_DAYS,
        c.MIN_OVERLAP_DAYS,
        c.MAX_OVERLAP_DAYS,
        "d",
    ),
    (c.CONF_CHUNK_DAYS, c.DEFAULT_CHUNK_DAYS, c.MIN_CHUNK_DAYS, c.MAX_CHUNK_DAYS, "d"),
)
_TIME_OPTIONS: tuple[tuple[str, str], ...] = (
    (c.CONF_WINDOW_START, c.DEFAULT_WINDOW_START),
    (c.CONF_WINDOW_END, c.DEFAULT_WINDOW_END),
)


def _options_schema(current: Mapping[str, Any]) -> probatio.Schema:
    fields: dict[Any, Any] = {}
    for key, default, low, high, unit in _INT_OPTIONS:
        fields[probatio.Required(key, default=current.get(key, default))] = _number(
            low, high, unit
        )
    for key, default in _TIME_OPTIONS:
        fields[probatio.Required(key, default=current.get(key, default))] = (
            selector.TimeSelector()
        )
    return probatio.Schema(fields)


class CkwEnergyOptionsFlow(OptionsFlowWithReload):
    """Change pacing, the update window and the history depth.

    Saving changed options reloads the entry.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the form; the field limits are the safe minimums."""
        errors: dict[str, str] = {}
        current: Mapping[str, Any] = self.config_entry.options
        if user_input is not None:
            # Number fields arrive as floats.
            current = {
                **user_input,
                **{key: int(user_input[key]) for key, *_ in _INT_OPTIONS},
            }
            errors = validate_options(current)
            if not errors:
                return self.async_create_entry(data=dict(current))
        return self.async_show_form(
            step_id="init", data_schema=_options_schema(current), errors=errors
        )
