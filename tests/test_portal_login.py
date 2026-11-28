"""The portal login state machine against a fake Keycloak on localhost.

A real aiohttp server and a real client session are used here, so cookies and
redirects behave as they will against CKW. The pages have the recorded shape
of CKW's login page; the SMS page has the form CKW's public login theme
renders, which was never seen in a real login (see portal_fakes).
"""

import asyncio
from collections.abc import AsyncIterator, Callable
import logging
import random
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiohttp.test_utils import TestServer
import pytest

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.auth import TokenManager
from custom_components.ckw_energy.errors import (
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
from custom_components.ckw_energy.limiter import RequestLimiter
from custom_components.ckw_energy.portal_login import (
    LoginState,
    PortalLogin,
    make_pkce_pair,
    make_portal_refresh,
)

from .portal_fakes import EMAIL, MONTH, PASSWORD, SMS_CODE, FakeKeycloak, kc_page

START = 1_800_000_000.0


class FakeClock:
    def __init__(self) -> None:
        self.now = START
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Realm:
    """A running fake realm with a client session and a limiter."""

    def __init__(
        self, keycloak: FakeKeycloak, session: aiohttp.ClientSession, clock: FakeClock
    ) -> None:
        self.keycloak = keycloak
        self.session = session
        self.clock = clock
        self.limiter = RequestLimiter(
            clock=clock, sleep=clock.sleep, rng=random.Random(7)
        )

    def login(self) -> PortalLogin:
        return PortalLogin(
            self.session,
            self.limiter,
            realm_url=self.keycloak.realm_url,
            clock=self.clock,
        )

    async def to_code_step(self) -> PortalLogin:
        login = self.login()
        await login.async_start()
        assert await login.async_submit_credentials(EMAIL, PASSWORD) is LoginState.CODE
        return login


type RealmFactory = Callable[..., Any]


@pytest.fixture
async def make_realm(socket_enabled: None) -> AsyncIterator[RealmFactory]:
    cleanups: list[Any] = []

    async def _make(**kwargs: Any) -> Realm:
        keycloak = FakeKeycloak("http://127.0.0.1/realms/test", **kwargs)
        server = TestServer(keycloak.app())
        await server.start_server()
        keycloak.__init__(  # type: ignore[misc]
            f"http://127.0.0.1:{server.port}/realms/test", **kwargs
        )
        # Cookies for an IP address need an "unsafe" jar; CKW has a host name.
        session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        cleanups.extend([session.close, server.close])
        return Realm(keycloak, session, FakeClock())

    yield _make
    for cleanup in cleanups:
        await cleanup()


@pytest.fixture
async def realm(make_realm: RealmFactory) -> Realm:
    return await make_realm(check_cookies=True)


# --- the happy path -----------------------------------------------------------


def test_pkce_pair_is_s256() -> None:
    # The example of RFC 7636, appendix B.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert make_pkce_pair(verifier) == (
        verifier,
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    )


def test_authorize_url() -> None:
    login = PortalLogin(None, RequestLimiter())  # type: ignore[arg-type]
    url = urlparse(login.authorize_url)
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "https://id.ckw.ch/realms/CKW-prod/protocol/openid-connect/auth"
    )
    assert query["client_id"] == "dtp-web"
    assert query["redirect_uri"] == "https://my.ckw.ch/"
    assert query["response_type"] == "code"
    assert query["scope"] == "openid email profile"
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) == 43
    assert len(query["state"]) >= 16
    assert "response_mode" not in query
    assert "code_verifier" not in query
    # Every login has its own secrets.
    other = PortalLogin(None, RequestLimiter())  # type: ignore[arg-type]
    assert other.authorize_url != login.authorize_url
    assert login.token_url == c.OAUTH_TOKEN_URL


async def test_full_login_with_sms_code(realm: Realm) -> None:
    login = realm.login()
    assert login.state is LoginState.NEW

    await login.async_start()
    assert login.state is LoginState.CREDENTIALS

    assert await login.async_submit_credentials(EMAIL, PASSWORD) is LoginState.CODE
    assert await login.async_submit_code(SMS_CODE) is LoginState.DONE

    token = login.token
    assert token["access_token"] == "portal-access-1"
    assert token["refresh_token"] == "portal-refresh-1"
    assert token["expires_at"] == realm.clock.now + 300
    assert token["refresh_expires_at"] == realm.clock.now + MONTH
    # The id token holds name and e-mail and is not needed.
    assert "id_token" not in token

    assert realm.keycloak.paths() == [
        "GET auth",
        "POST authenticate",
        "POST authenticate",
        "POST token",
    ]
    # The session cookie set by the first answer came back with every post
    # (the fake realm answers 400 otherwise).
    assert realm.keycloak.requests[1][2] == ("credentialId", "password", "username")
    # Exactly what the theme's SMS form posts: the code and the button.
    assert realm.keycloak.requests[2][2] == ("code", "login")
    assert realm.keycloak.forms[2] == {"code": SMS_CODE, "login": ""}
    exchange = realm.keycloak.forms[3]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["client_id"] == "dtp-web"
    assert exchange["redirect_uri"] == "https://my.ckw.ch/"
    assert len(exchange["code_verifier"]) >= 43
    assert "client_secret" not in exchange


async def test_every_step_of_the_login_goes_through_the_limiter(realm: Realm) -> None:
    login = await realm.to_code_step()
    await login.async_submit_code(SMS_CODE)

    # Four requests, three pauses, each the interactive 2-6 s, none the same.
    assert len(realm.keycloak.requests) == 4
    assert len(realm.clock.sleeps) == 3
    low, high = c.INTERACTIVE_PAUSE_SECONDS
    assert all(low <= pause <= high for pause in realm.clock.sleeps)
    assert len(set(realm.clock.sleeps)) == 3
    # A login does not use up the data budget.
    assert realm.limiter.data_requests_last_day() == 0


async def test_login_keeps_its_distance_to_an_earlier_request(realm: Realm) -> None:
    async def earlier() -> None:
        return None

    await realm.limiter.call(earlier, counts_toward_cap=False)
    await realm.login().async_start()
    assert len(realm.clock.sleeps) == 1


async def test_redirect_inside_the_login_host_is_followed(
    make_realm: RealmFactory,
) -> None:
    realm = await make_realm(redirect_to_code_page=True, check_cookies=True)
    login = await realm.to_code_step()
    assert realm.keycloak.paths() == [
        "GET auth",
        "POST authenticate",
        "GET authenticate",
    ]
    # The extra request was paced as well.
    assert len(realm.clock.sleeps) == 2
    assert await login.async_submit_code(SMS_CODE) is LoginState.DONE


async def test_account_without_a_second_step(make_realm: RealmFactory) -> None:
    realm = await make_realm(second_step=False)
    login = realm.login()
    await login.async_start()
    assert await login.async_submit_credentials(EMAIL, PASSWORD) is LoginState.DONE
    assert login.token["refresh_token"] == "portal-refresh-1"
    assert realm.keycloak.paths() == ["GET auth", "POST authenticate", "POST token"]


async def test_the_final_redirect_is_never_followed(realm: Realm) -> None:
    """Nothing is requested from my.ckw.ch; the test would fail on a socket."""
    login = await realm.to_code_step()
    await login.async_submit_code(SMS_CODE)
    assert all("/realms/test/" in path for _, path, _ in realm.keycloak.requests)


async def test_the_final_redirect_is_not_examined_by_the_session(
    make_realm: RealmFactory,
) -> None:
    """Home Assistant's sessions look at the target of every redirect answer.

    Their middleware resolves the host and refuses loopback addresses, also
    for a redirect that is not followed. Where my.ckw.ch resolves to such an
    address (a DNS filter) the login would fail after the SMS code was used.
    The login requests therefore bypass the session's middlewares.
    """
    realm = await make_realm(check_cookies=True)
    await realm.session.close()

    async def _refuse_redirects(
        request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        response = await handler(request)
        if response.status in (301, 302, 303, 307, 308):
            raise aiohttp.ClientError("redirect target refused")
        return response

    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True), middlewares=(_refuse_redirects,)
    ) as session:
        realm.session = session
        login = await realm.to_code_step()
        assert await login.async_submit_code(SMS_CODE) is LoginState.DONE
    assert realm.keycloak.paths()[-1] == "POST token"


@pytest.mark.parametrize(
    ("page_id", "field", "sent"),
    [
        ("login-otp.ftl", "otp", ("otp",)),
        ("login-sms.ftl", "code", ("code", "login")),
    ],
)
async def test_code_step_variants(
    make_realm: RealmFactory, page_id: str, field: str, sent: tuple[str, ...]
) -> None:
    realm = await make_realm(code_page_id=page_id, code_field=field)
    login = await realm.to_code_step()
    assert await login.async_submit_code(SMS_CODE) is LoginState.DONE
    assert realm.keycloak.requests[2][2] == sent


# --- rejections ---------------------------------------------------------------


async def test_wrong_password_shows_ckws_message_and_allows_another_try(
    realm: Realm,
) -> None:
    login = realm.login()
    await login.async_start()
    with pytest.raises(CkwLoginRejectedError) as caught:
        await login.async_submit_credentials(EMAIL, "wrong")
    assert caught.value.message == "Ungültiger Benutzername oder Passwort."
    assert caught.value.page_id == "login"
    assert login.state is LoginState.CREDENTIALS

    # Same login, same cookies, no new login page.
    assert await login.async_submit_credentials(EMAIL, PASSWORD) is LoginState.CODE
    assert realm.keycloak.paths() == [
        "GET auth",
        "POST authenticate",
        "POST authenticate",
    ]
    # A wrong password is not a failure of the connection.
    assert realm.limiter.blocked_until is None


async def test_wrong_code_shows_ckws_message_and_allows_another_try(
    realm: Realm,
) -> None:
    login = await realm.to_code_step()
    with pytest.raises(CkwLoginRejectedError) as caught:
        await login.async_submit_code("000000")
    assert caught.value.message == "Der Code ist ungültig."
    assert caught.value.page_id == "login-sms"
    assert login.state is LoginState.CODE

    assert await login.async_submit_code(SMS_CODE) is LoginState.DONE


async def test_steps_out_of_order_send_nothing(realm: Realm) -> None:
    login = realm.login()
    with pytest.raises(CkwLoginError):
        await login.async_submit_credentials(EMAIL, PASSWORD)
    with pytest.raises(CkwLoginError):
        await login.async_submit_code(SMS_CODE)
    with pytest.raises(CkwLoginError):
        _ = login.token
    assert realm.keycloak.requests == []

    await login.async_start()
    with pytest.raises(CkwLoginError):
        await login.async_start()
    with pytest.raises(CkwLoginError):
        await login.async_submit_code(SMS_CODE)
    assert len(realm.keycloak.requests) == 1


async def test_lost_cookies_end_the_login_with_ckws_error_page(
    make_realm: RealmFactory,
) -> None:
    realm = await make_realm(check_cookies=True)
    login = realm.login()
    await login.async_start()
    realm.session.cookie_jar.clear()
    with pytest.raises(CkwLoginError) as caught:
        await login.async_submit_credentials(EMAIL, PASSWORD)
    assert caught.value.message == "Cookie nicht gefunden."
    assert caught.value.page_id == "error"
    assert login.state is LoginState.FAILED


async def test_login_that_timed_out_at_ckw(realm: Realm) -> None:
    login = await realm.to_code_step()
    realm.keycloak.answer_next_with(400, kc_page("login-page-expired.ftl", None))
    with pytest.raises(CkwLoginExpiredError):
        await login.async_submit_code(SMS_CODE)
    assert login.state is LoginState.FAILED


async def test_back_at_the_credentials_page_after_the_code(realm: Realm) -> None:
    login = await realm.to_code_step()
    realm.keycloak.answer_next_with(
        200, kc_page("login.ftl", f"{realm.keycloak.action_url}?execution=pw")
    )
    with pytest.raises(CkwLoginExpiredError):
        await login.async_submit_code(SMS_CODE)


@pytest.mark.parametrize(
    ("status", "body", "headers", "page_id"),
    [
        (200, "<html>Just a moment...</html>", {}, None),
        (200, "", {}, None),
        (200, kc_page("login-update-password.ftl", "/x"), {}, "login-update-password"),
        (302, "", {}, None),
        (302, "", {"Location": "https://accounts.example.com/o/oauth2"}, None),
        (302, "", {"Location": "https://my.ckw.ch/?state=wrong&code=abc"}, None),
        (302, "", {"Location": "https://my.ckw.ch/?state=x"}, None),
        (200, kc_page("login-sms.ftl", "https://elsewhere.example.com/post"), {}, None),
    ],
)
async def test_answers_the_login_does_not_understand(
    realm: Realm,
    status: int,
    body: str,
    headers: dict[str, str],
    page_id: str | None,
) -> None:
    login = realm.login()
    await login.async_start()
    realm.keycloak.answer_next_with(status, body, headers)
    with pytest.raises(CkwLoginUnexpectedError) as caught:
        await login.async_submit_credentials(EMAIL, PASSWORD)
    if page_id:
        assert caught.value.page_id == page_id
    assert login.state is LoginState.FAILED
    # Nothing was sent anywhere else.
    assert len(realm.keycloak.requests) == 2


async def test_redirect_with_an_error(realm: Realm) -> None:
    login = realm.login()
    await login.async_start()
    realm.keycloak.answer_next_with(
        302, "", {"Location": "https://my.ckw.ch/?error=access_denied&state=x"}
    )
    with pytest.raises(CkwLoginError) as caught:
        await login.async_submit_credentials(EMAIL, PASSWORD)
    assert caught.value.message == "access_denied"


async def test_endless_redirects_stop(realm: Realm) -> None:
    login = realm.login()
    for _ in range(10):
        realm.keycloak.answer_next_with(
            302, "", {"Location": "/realms/test/login-actions/authenticate"}
        )
    with pytest.raises(CkwLoginUnexpectedError):
        await login.async_start()
    assert len(realm.keycloak.requests) == 7


async def test_rejected_code_exchange(realm: Realm) -> None:
    login = await realm.to_code_step()
    realm.keycloak.stage = "code"
    realm.keycloak.authorize_query["code_challenge"] = "something-else"
    with pytest.raises(CkwLoginError):
        await login.async_submit_code(SMS_CODE)
    assert login.state is LoginState.FAILED


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (403, {}, CkwForbiddenError),
        (429, {"Retry-After": "120"}, CkwRateLimitedError),
        (500, {}, CkwTransientError),
        (503, {}, CkwTransientError),
        (408, {}, CkwTransientError),
    ],
)
async def test_http_errors_reach_the_limiter(
    realm: Realm, status: int, headers: dict[str, str], error: type[Exception]
) -> None:
    realm.keycloak.answer_next_with(status, "", headers)
    with pytest.raises(error):
        await realm.login().async_start()
    # A single attempt while the user waits, and background requests pause.
    assert len(realm.keycloak.requests) == 1
    assert realm.limiter.blocked_until is not None
    if status == 403:
        assert realm.limiter.blocked_reason == "forbidden"
    if status == 429:
        assert realm.limiter.blocked_until >= realm.clock.now + 120


async def test_connection_problem_is_transient(make_realm: RealmFactory) -> None:
    realm = await make_realm()
    login = PortalLogin(
        realm.session, realm.limiter, realm_url="http://127.0.0.1:1/realms/test"
    )
    with pytest.raises(CkwTransientError):
        await login.async_start()


async def test_nothing_secret_is_logged(
    realm: Realm, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    login = realm.login()
    await login.async_start()
    with pytest.raises(CkwLoginRejectedError):
        await login.async_submit_credentials(EMAIL, "wrong-password")
    await login.async_submit_credentials(EMAIL, PASSWORD)
    with pytest.raises(CkwLoginRejectedError):
        await login.async_submit_code("000000")
    await login.async_submit_code(SMS_CODE)

    # Only what the integration logs (the test server has its own access log).
    text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.ckw_energy")
    )
    # Page ids and field names are there to debug the first real login ...
    assert "page login-sms" in text
    assert "field(s) code, login" in text
    # ... but no value is.
    for secret in (
        EMAIL,
        PASSWORD,
        "wrong-password",
        SMS_CODE,
        "000000",
        "fake-auth-code",
        "portal-access-1",
        "portal-refresh-1",
        "session_code",
    ):
        assert secret not in text


# --- token refresh ------------------------------------------------------------


async def signed_in(realm: Realm) -> dict[str, Any]:
    login = await realm.to_code_step()
    await login.async_submit_code(SMS_CODE)
    return login.token


async def test_refresh_rotates_and_the_new_token_is_persisted_first(
    realm: Realm,
) -> None:
    token = await signed_in(realm)
    stored: list[dict[str, Any]] = []
    manager = TokenManager(
        token,
        refresh=make_portal_refresh(realm.session, realm_url=realm.keycloak.realm_url),
        persist=stored.append,
        limiter=realm.limiter,
        clock=realm.clock,
    )
    requests_before = len(realm.keycloak.requests)
    sleeps_before = len(realm.clock.sleeps)

    await manager.async_refresh()

    assert manager.token["refresh_token"] == "portal-refresh-2"
    assert manager.token["access_token"] == "portal-access-2"
    assert [item["refresh_token"] for item in stored] == ["portal-refresh-2"]
    assert "id_token" not in stored[0]
    form = realm.keycloak.forms[-1]
    assert form == {
        "grant_type": "refresh_token",
        "client_id": "dtp-web",
        "refresh_token": "portal-refresh-1",
    }
    # One request, paced by the limiter, not counted as a data request.
    assert len(realm.keycloak.requests) == requests_before + 1
    assert len(realm.clock.sleeps) == sleeps_before + 1
    assert realm.limiter.data_requests_last_day() == 0

    # The old refresh token is dead; the manager uses the new one.
    await manager.async_refresh()
    assert realm.keycloak.forms[-1]["refresh_token"] == "portal-refresh-2"
    assert manager.token["refresh_token"] == "portal-refresh-3"


async def test_rejected_refresh_token_means_sign_in_again(realm: Realm) -> None:
    token = await signed_in(realm)
    refresh = make_portal_refresh(realm.session, realm_url=realm.keycloak.realm_url)
    with pytest.raises(CkwAuthError):
        await refresh({**token, "refresh_token": "an-old-one"})


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (401, "", CkwAuthError),
        (403, "", CkwForbiddenError),
        (429, "", CkwRateLimitedError),
        (500, "", CkwTransientError),
        (404, "", CkwApiError),
        (200, "not json", CkwApiError),
        (200, '{"token_type": "Bearer"}', CkwApiError),
        (200, "[]", CkwApiError),
    ],
)
async def test_refresh_errors(
    realm: Realm, status: int, body: str, error: type[Exception]
) -> None:
    refresh = make_portal_refresh(realm.session, realm_url=realm.keycloak.realm_url)
    realm.keycloak.answer_next_with(status, body)
    with pytest.raises(error):
        await refresh({"refresh_token": "portal-refresh-1"})


async def test_concurrent_refreshes_are_serialised(realm: Realm) -> None:
    token = await signed_in(realm)
    manager = TokenManager(
        {**token, "expires_at": 0},
        refresh=make_portal_refresh(realm.session, realm_url=realm.keycloak.realm_url),
        persist=lambda _token: None,
        limiter=realm.limiter,
        clock=realm.clock,
    )
    before = len(realm.keycloak.requests)
    first, second = await asyncio.gather(
        manager.async_get_access_token(), manager.async_get_access_token()
    )
    # One refresh served both callers; a second one would have used a
    # rotated-away token.
    assert first == second == "portal-access-2"
    assert len(realm.keycloak.requests) == before + 1
