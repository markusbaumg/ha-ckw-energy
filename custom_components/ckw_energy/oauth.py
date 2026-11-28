"""OAuth pieces for sign-in method A (OpenEnergy), built on Home Assistant's helpers.

CKW gives every developer their own Keycloak client id, so there is nothing
to ship: the user types the client id (and the secret, if the client has one)
into the config flow and it is stored in the config entry.
"""

from typing import Any, override

from aiohttp import ClientError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import OAuth2TokenRequestError
from homeassistant.helpers.config_entry_oauth2_flow import (
    LocalOAuth2ImplementationWithPkce,
)

from .auth import RefreshFunc, clean_token
from .const import DOMAIN, OAUTH_AUTHORIZE_URL, OAUTH_TOKEN_URL, OPENENERGY_SCOPE
from .errors import (
    CkwApiError,
    CkwAuthError,
    CkwError,
    CkwForbiddenError,
    CkwRateLimitedError,
    CkwTransientError,
)
from .throttle import async_get_limiter


class OpenEnergyOAuth2Implementation(LocalOAuth2ImplementationWithPkce):
    """Authorization-code flow with PKCE (S256) against CKW's Keycloak realm.

    The redirect goes through https://my.home-assistant.io/redirect/oauth
    (Home Assistant's default when the `my` integration is loaded). No
    `response_mode` is sent, so Keycloak answers with query parameters. The
    helper leaves an empty client secret out of token requests, which is what
    a public client needs.
    """

    def __init__(
        self, hass: HomeAssistant, client_id: str, client_secret: str = ""
    ) -> None:
        """Create the implementation for one client id."""
        super().__init__(
            hass,
            DOMAIN,
            client_id,
            OAUTH_AUTHORIZE_URL,
            OAUTH_TOKEN_URL,
            client_secret=client_secret,
        )

    @property
    @override
    def name(self) -> str:
        """Name of the implementation."""
        return "CKW OpenEnergy"

    @property
    @override
    def extra_authorize_data(self) -> dict[str, Any]:
        """Add the scope to the PKCE parameters."""
        data: dict[str, Any] = {"scope": OPENENERGY_SCOPE}
        data.update(super().extra_authorize_data)
        return data

    @override
    async def async_resolve_external_data(self, external_data: Any) -> dict:
        """Exchange the authorization code, paced by the shared limiter.

        Like every other request to CKW, the exchange keeps its distance to
        the request before it. The user is waiting, so it is an interactive
        request: a short pause and a single attempt. The config flow helper
        expects the OAuth helper's own exceptions, so those are passed on
        unchanged; the limiter sees them as this integration's errors.
        """
        limiter = await async_get_limiter(self.hass)
        resolve = super().async_resolve_external_data

        async def _exchange() -> dict:
            try:
                return await resolve(external_data)
            except OAuth2TokenRequestError as err:
                if err.status == 403:
                    raise CkwForbiddenError("403 from the token endpoint") from err
                if err.status == 429:
                    raise CkwRateLimitedError("429 from the token endpoint") from err
                if err.status >= 500:
                    raise CkwTransientError("token endpoint failed") from err
                raise CkwApiError("authorization code not accepted") from err
            except (ClientError, TimeoutError) as err:
                raise CkwTransientError("token endpoint not reachable") from err

        try:
            return await limiter.call(
                _exchange, counts_toward_cap=False, interactive=True
            )
        except CkwError as err:
            if isinstance(err.__cause__, Exception):
                raise err.__cause__ from None
            raise


# What Keycloak answers when the refresh token or the client is not accepted.
_REJECTED_STATUSES = (400, 401)


def make_refresh(implementation: OpenEnergyOAuth2Implementation) -> RefreshFunc:
    """Return the refresh function the TokenManager calls.

    It sends one refresh request through Home Assistant's helper and maps the
    helper's errors to this integration's. Only an answer that really says
    "this session is over" (400 invalid_grant, 401) leads to a new sign-in; a
    403 is treated like any other 403 (circuit breaker), everything else as a
    passing problem.
    """

    async def _refresh(token: dict[str, Any]) -> dict[str, Any]:
        try:
            return clean_token(await implementation.async_refresh_token(token))
        except OAuth2TokenRequestError as err:
            if err.status in _REJECTED_STATUSES:
                raise CkwAuthError("refresh token rejected") from err
            if err.status == 403:
                raise CkwForbiddenError("403 from the token endpoint") from err
            if err.status == 429:
                raise CkwRateLimitedError("429 from the token endpoint") from err
            raise CkwTransientError(f"{err.status} from the token endpoint") from err
        except (ClientError, TimeoutError) as err:
            raise CkwTransientError("token endpoint not reachable") from err

    return _refresh
