"""Sign-in method B: the interactive login at CKW's Keycloak, as a state machine.

No Home Assistant imports. What a browser does on https://my.ckw.ch is done
here over plain HTTP:

    NEW --async_start--> CREDENTIALS --async_submit_credentials--> CODE
                              |                                      |
                              +------- (no second step) ------+      | async_submit_code
                                                              v      v
                                                               DONE (tokens)

* `async_start` opens the authorization URL (client `dtp-web`, PKCE S256,
  redirect_uri https://my.ckw.ch/) and reads the form target out of the page.
* `async_submit_credentials` posts e-mail and password. CKW answers with the
  same page again (rejected), with the page that asks for the SMS code, or,
  if the account has no second step, with the final redirect.
* `async_submit_code` posts the SMS code (page `login-sms`, field `code`).
* The final redirect to my.ckw.ch is never followed; its `code` is exchanged
  for tokens at the token endpoint together with the PKCE verifier.

The Keycloak session lives in the cookies of the aiohttp session given to
`PortalLogin`, so that session must have its own cookie jar and must be kept,
together with the `PortalLogin` object, between the two steps.

Every request, including each step of the login and the code exchange, goes
through the shared `RequestLimiter` (`interactive=True`: a pause of a few
seconds, a single attempt, not counted toward the data cap).

Passwords and codes are passed through and never kept or logged. What the
pages post is taken from CKW's public login theme (docs/portal-api.md); no
login has been run against CKW's server yet.
"""

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import aiohttp

from .auth import RefreshFunc, clean_token, stamp_token
from .const import (
    KEYCLOAK_REALM_URL,
    PORTAL_CLIENT_ID,
    PORTAL_REDIRECT_URI,
    PORTAL_SCOPE,
)
from .errors import (
    CkwApiError,
    CkwAuthError,
    CkwForbiddenError,
    CkwLoginError,
    CkwLoginExpiredError,
    CkwLoginRejectedError,
    CkwLoginUnexpectedError,
    CkwRateLimitedError,
    CkwTransientError,
)
from .limiter import RequestLimiter, parse_retry_after, wall_clock
from .portal_parse import (
    LoginPage,
    PageKind,
    classify_page,
    parse_login_page,
    sms_code_form,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 60
# Redirects followed inside the login host before giving up.
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# What the token endpoint answers when a code or refresh token is not accepted.
_REJECTED_STATUSES = (400, 401)


class LoginState(StrEnum):
    """Where a login attempt stands."""

    NEW = "new"
    CREDENTIALS = "credentials"  # waiting for e-mail and password
    CODE = "code"  # waiting for the SMS code
    DONE = "done"  # tokens are available
    FAILED = "failed"  # start again with a new PortalLogin


@dataclass(frozen=True, slots=True)
class _Answer:
    status: int
    headers: Mapping[str, str]
    body: str
    url: str


def make_pkce_pair(verifier: str) -> tuple[str, str]:
    """Return (verifier, S256 challenge) for a PKCE verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _same_origin(first: str, second: str) -> bool:
    one, two = urlsplit(first), urlsplit(second)
    return (one.scheme, one.netloc.lower()) == (two.scheme, two.netloc.lower())


def _is_redirect_target(url: str, redirect_uri: str) -> bool:
    one, two = urlsplit(url), urlsplit(redirect_uri)
    return _same_origin(url, redirect_uri) and (one.path or "/") == (two.path or "/")


async def _async_send(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    data: Mapping[str, str] | None,
    accept: str,
    client_timeout: aiohttp.ClientTimeout,
) -> _Answer:
    """Send one request to the login host, without following redirects.

    403, 429, 408 and 5xx become the errors the limiter reacts to; every
    other answer is returned for the caller to interpret.

    `middlewares=()` switches off the session's middlewares for this request.
    Home Assistant's sessions carry one that resolves the target of every
    redirect answer (to refuse redirects to loopback addresses), also when
    the redirect is not followed. The login ends with a redirect to
    my.ckw.ch that is only read, never opened: it must not cause a DNS
    lookup, nor fail on a network that answers that name with a blocked
    address. Redirects are followed by hand and only inside the login host
    (`PortalLogin._async_advance`).
    """
    try:
        async with session.request(
            method,
            url,
            data=dict(data) if data is not None else None,
            headers={"accept": accept},
            allow_redirects=False,
            middlewares=(),
            timeout=client_timeout,
        ) as response:
            status = response.status
            headers = dict(response.headers)
            body = await response.text(errors="replace")
    except TimeoutError as err:
        raise CkwTransientError("login request timed out") from err
    except aiohttp.ClientError as err:
        raise CkwTransientError(f"connection problem: {type(err).__name__}") from err
    if status == 403:
        raise CkwForbiddenError("403 from the login server")
    retry_after = parse_retry_after(headers, time.time())
    if status == 429:
        raise CkwRateLimitedError("429 from the login server", retry_after=retry_after)
    if status == 408 or status >= 500:
        raise CkwTransientError(
            f"{status} from the login server", retry_after=retry_after
        )
    return _Answer(status=status, headers=headers, body=body, url=url)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


class PortalLogin:
    """One attempt to sign in to the myCKW portal."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        limiter: RequestLimiter,
        *,
        realm_url: str = KEYCLOAK_REALM_URL,
        client_id: str = PORTAL_CLIENT_ID,
        redirect_uri: str = PORTAL_REDIRECT_URI,
        scope: str = PORTAL_SCOPE,
        token_factory: Callable[[int], str] = secrets.token_urlsafe,
        clock: Callable[[], float] = wall_clock,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Prepare a login.

        `session` must have a cookie jar of its own. `token_factory` makes the
        random PKCE verifier, state and nonce (injectable for tests).
        """
        self._session = session
        self._limiter = limiter
        self._realm_url = realm_url.rstrip("/")
        self._client_id = client_id
        self._redirect_uri = redirect_uri
        self._scope = scope
        self._clock = clock
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._verifier, self._challenge = make_pkce_pair(token_factory(48))
        self._oauth_state = token_factory(16)
        self._nonce = token_factory(16)
        self._state = LoginState.NEW
        self._action: str | None = None
        self._page = LoginPage()
        self._token: dict[str, Any] | None = None

    # -- what the config flow looks at ----------------------------------------

    @property
    def state(self) -> LoginState:
        """Return where the login stands."""
        return self._state

    @property
    def token(self) -> dict[str, Any]:
        """Return the tokens (with absolute expiry times) once the login is done."""
        if self._token is None:
            raise CkwLoginError("login is not finished")
        return self._token

    @property
    def authorize_url(self) -> str:
        """Return the URL a browser would open to start this login."""
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "response_type": "code",
                "scope": self._scope,
                "state": self._oauth_state,
                "nonce": self._nonce,
                "code_challenge": self._challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{self._realm_url}/protocol/openid-connect/auth?{query}"

    @property
    def token_url(self) -> str:
        """Return the realm's token endpoint."""
        return f"{self._realm_url}/protocol/openid-connect/token"

    # -- the three steps ---------------------------------------------------------

    async def async_start(self) -> None:
        """Open the login page. Afterwards the state is CREDENTIALS."""
        if self._state is not LoginState.NEW:
            raise CkwLoginError("login was already started")
        await self._async_advance(await self._async_request("GET", self.authorize_url))
        if self._state is not LoginState.CREDENTIALS:
            # A code page or tokens without a password would mean an existing
            # session, which a fresh cookie jar cannot have.
            self._fail(CkwLoginUnexpectedError, "no credentials page")

    async def async_submit_credentials(self, email: str, password: str) -> LoginState:
        """Post e-mail and password. Return CODE or DONE.

        Raises CkwLoginRejectedError when CKW shows the credentials page
        again; the login stays usable for another try.
        """
        if self._state is not LoginState.CREDENTIALS or self._action is None:
            raise CkwLoginError("login is not waiting for credentials")
        _LOGGER.debug("Login: posting fields username, password, credentialId")
        answer = await self._async_request(
            "POST",
            self._action,
            data={"username": email, "password": password, "credentialId": ""},
        )
        await self._async_advance(answer)
        if self._state is LoginState.CREDENTIALS:
            raise CkwLoginRejectedError(
                "credentials rejected",
                message=self._page.message,
                page_id=self._page.page_id,
            )
        return self._state

    async def async_submit_code(self, code: str) -> LoginState:
        """Post the SMS code. Return DONE.

        Raises CkwLoginRejectedError when CKW asks for the code again (the
        login stays usable), CkwLoginExpiredError when CKW went back to the
        credentials page.
        """
        if self._state is not LoginState.CODE or self._action is None:
            raise CkwLoginError("login is not waiting for a code")
        form = sms_code_form(self._page, code)
        _LOGGER.debug(
            "Login: posting the code to page %s as field(s) %s",
            self._page.page_id,
            ", ".join(form),
        )
        await self._async_advance(
            await self._async_request("POST", self._action, data=form)
        )
        if self._state is LoginState.CODE:
            raise CkwLoginRejectedError(
                "code rejected", message=self._page.message, page_id=self._page.page_id
            )
        if self._state is LoginState.CREDENTIALS:
            raise CkwLoginExpiredError(
                "back at the credentials page",
                message=self._page.message,
                page_id=self._page.page_id,
            )
        return self._state

    # -- internals -----------------------------------------------------------------

    async def _async_request(
        self,
        method: str,
        url: str,
        *,
        data: Mapping[str, str] | None = None,
        accept: str = "text/html",
    ) -> _Answer:
        """Send one request through the shared limiter."""
        return await self._limiter.call(
            lambda: _async_send(
                self._session,
                method,
                url,
                data=data,
                accept=accept,
                client_timeout=self._timeout,
            ),
            counts_toward_cap=False,
            interactive=True,
        )

    def _fail(self, error: type[CkwLoginError], reason: str) -> None:
        self._state = LoginState.FAILED
        self._action = None
        raise error(reason, message=self._page.message, page_id=self._page.page_id)

    async def _async_advance(self, answer: _Answer) -> None:
        """Follow an answer until it is a page to fill in or the final redirect."""
        for _ in range(MAX_REDIRECTS + 1):
            if answer.status in _REDIRECT_STATUSES:
                location = _header(answer.headers, "location")
                if not location:
                    self._fail(CkwLoginUnexpectedError, "redirect without a target")
                target = urljoin(answer.url, location)
                if _is_redirect_target(target, self._redirect_uri):
                    await self._async_finish(target)
                    return
                if not _same_origin(target, self._realm_url):
                    # Never follow the login anywhere else (Google, Apple, ...).
                    self._fail(CkwLoginUnexpectedError, "redirect to another host")
                answer = await self._async_request("GET", target)
                continue

            self._page = page = parse_login_page(answer.body)
            kind = classify_page(page)
            _LOGGER.debug(
                "Login: HTTP %d, page %s -> %s; inputs: %s; message type: %s",
                answer.status,
                page.page_id,
                kind.value,
                ", ".join(page.field_names) or "none",
                page.message_type,
            )
            if kind in (PageKind.CREDENTIALS, PageKind.CODE):
                assert page.login_action is not None
                action = urljoin(answer.url, page.login_action)
                if not _same_origin(action, self._realm_url):
                    self._fail(CkwLoginUnexpectedError, "form posts to another host")
                self._action = action
                self._state = (
                    LoginState.CREDENTIALS
                    if kind is PageKind.CREDENTIALS
                    else LoginState.CODE
                )
                return
            if kind is PageKind.EXPIRED:
                self._fail(CkwLoginExpiredError, "login page expired")
            if kind is PageKind.ERROR:
                self._fail(CkwLoginError, "CKW showed an error page")
            # A page that asks for something else (a phone number, a new
            # password, ...) or one that is not known. The message names it.
            self._fail(
                CkwLoginUnexpectedError, f"unexpected answer (HTTP {answer.status})"
            )
        self._fail(CkwLoginUnexpectedError, "too many redirects")

    async def _async_finish(self, target: str) -> None:
        """Take the code out of the final redirect and exchange it for tokens."""
        parts = urlsplit(target)
        params = dict(parse_qsl(parts.query)) | dict(parse_qsl(parts.fragment))
        self._page = LoginPage()
        if params.get("error"):
            # The error code (e.g. access_denied) is not personal.
            self._page = LoginPage(message=str(params["error"])[:80])
            self._fail(CkwLoginError, "CKW ended the login with an error")
        code = params.get("code")
        if not code or params.get("state") != self._oauth_state:
            self._fail(CkwLoginUnexpectedError, "redirect without a valid code")
        assert code is not None

        answer = await self._async_request(
            "POST",
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "client_id": self._client_id,
                "code": code,
                "redirect_uri": self._redirect_uri,
                "code_verifier": self._verifier,
            },
            accept="application/json",
        )
        token = _token_from(answer)
        if token is None or not token.get("refresh_token"):
            self._fail(CkwLoginError, "code exchange failed")
        assert token is not None
        self._token = stamp_token(token, self._clock())
        self._state = LoginState.DONE
        self._action = None
        _LOGGER.debug("Login: finished")


def _token_from(answer: _Answer) -> dict[str, Any] | None:
    """Return the token of a 200 answer of the token endpoint, else None."""
    if answer.status != 200:
        return None
    try:
        token = json.loads(answer.body)
    except ValueError:
        return None
    if not isinstance(token, dict) or not token.get("access_token"):
        return None
    return token


def make_portal_refresh(
    session: aiohttp.ClientSession,
    *,
    realm_url: str = KEYCLOAK_REALM_URL,
    client_id: str = PORTAL_CLIENT_ID,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> RefreshFunc:
    """Return the refresh function the TokenManager calls for a portal session.

    It sends one refresh_token grant for the public client. CKW's refresh
    tokens rotate; the TokenManager stores the new one right away. An answer
    that says "this session is over" (400 invalid_grant, 401) leads to a new
    sign-in; 403, 429 and passing problems are raised by the sender.
    """
    token_url = f"{realm_url.rstrip('/')}/protocol/openid-connect/token"
    client_timeout = aiohttp.ClientTimeout(total=timeout)

    async def _refresh(token: dict[str, Any]) -> dict[str, Any]:
        answer = await _async_send(
            session,
            "POST",
            token_url,
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": str(token.get("refresh_token") or ""),
            },
            accept="application/json",
            client_timeout=client_timeout,
        )
        if answer.status in _REJECTED_STATUSES:
            raise CkwAuthError("refresh token rejected")
        new = _token_from(answer)
        if new is None:
            raise CkwApiError(
                f"unexpected answer from the token endpoint (HTTP {answer.status})"
            )
        return clean_token({**token, **new})

    return _refresh
