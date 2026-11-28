"""A scripted stand-in for CKW's login and the portal API. Everything is made up.

`FakeKeycloak` answers like CKW's Keycloak realm does, as far as that is
known: the login page has the shape of the real one (a `kcContext` JavaScript
literal with functions and trailing commas, no HTML form); the page that asks
for the SMS code was never observed, so its id and field name are parameters.

It can be used in two ways: `register(aioclient_mock)` answers requests of
Home Assistant's mocked HTTP sessions (no cookies), `app()` is a real aiohttp
application for a local test server (real cookies and redirects).
"""

import base64
from datetime import date, datetime, timedelta
import hashlib
import json
from typing import Any
from urllib.parse import urlencode

from aiohttp import web
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.model import DeliveryPoint, MeterKind
from custom_components.ckw_energy.portal import (
    ACCOUNT_PATH,
    CONTRACTS_PATH,
    MEASUREMENTS_PATH,
)

from .conftest import GPNR, POINT_CONSUMPTION, POINT_RETURN, token_data

EMAIL = "someone@example.com"
PASSWORD = "correct-horse"
SMS_CODE = "123456"
LOCATION_ID = "900001"
MONTH = 2_592_000

ACCOUNT_URL = f"{c.PORTAL_API_BASE_URL}{ACCOUNT_PATH}"
CONTRACTS_URL = f"{c.PORTAL_API_BASE_URL}{CONTRACTS_PATH}"
MEASUREMENTS_URL = f"{c.PORTAL_API_BASE_URL}{MEASUREMENTS_PATH}"

WRONG_PASSWORD_TEXT = "Ung&uuml;ltiger Benutzername oder Passwort."
WRONG_CODE_TEXT = "Der Code ist ung\\u00FCltig."


def kc_page(
    page_id: str,
    action: str | None,
    *,
    message: str | None = None,
    field_error: str = "",
    extra: str = "",
) -> str:
    """Return a login page in the shape CKW's Keycloakify theme produces.

    `message` is a ready JSON string body for `message.summary`; `field_error`
    goes into `messagesPerField.get` for username and password, as Keycloak
    does for a wrong password.
    """
    escaped = (action or "").replace("/", "\\/") if action else ""
    url_block = f'        "loginAction": "{escaped}",\n' if action else ""
    message_block = (
        f'    "message": {{\n        "summary": "{message}",\n'
        '        "type": "error",\n    },\n'
        if message is not None
        else ""
    )
    inline_id = page_id.removesuffix(".ftl")
    return f"""<!DOCTYPE html><html lang="en"><head><script>


const kcContext = {{
    "social": {{
        "providers": [
            {{
                "displayName": "Google",
                "loginUrl": "\\/realms/CKW-prod/broker/google/login?client_id=dtp-web",
                "alias": "google",
            }},
        ],
    }},
    "auth": {{
        "showResetCredentials": false,
        /*auth.attemptedUsername excluded*/
    }},
    "title": "MyCKW Login",
{message_block}    "login": {{
    }},
    "pageId": "{inline_id}",
    "url": {{
        "oauthAction": "\\/realms/CKW-prod/login-actions/authenticate",
{url_block}        "loginUrl": "\\/realms/CKW-prod/login-actions/authenticate?client_id=dtp-web",
    }},
    "messagesPerField": {{
        "get": function (fieldName) {{ if(fieldName === 'email'){{ return ''; }} if(fieldName === 'username' || fieldName === 'password' ){{ return '{field_error}'; }} if(fieldName === 'totp'){{ return ''; }} }},
        "existsError": function (fieldName) {{ if(fieldName === 'username' || fieldName === 'password' ){{ return {"true" if field_error else "false"}; }} }},
    }},
    "templateName": "{page_id}",
    "client": {{
        "clientId": "dtp-web",
        "attributes": {{
            "pkce.code.challenge.method": "S256",
        }},
    }},
{extra}    "lang": "de",
}};
kcContext.keycloakifyVersion = "11.0.0";
kcContext.themeType = "login";
kcContext.pageId = "{page_id}";
kcContext.ftlTemplateFileName = "{page_id}";
window.kcContext = kcContext;
</script>
        <meta charset="utf-8">
    </head>

    <body>
        <div id="root"></div>
</body></html>"""  # noqa: E501


class FakeKeycloak:
    """Plays the realm: login page, credentials, SMS code, token endpoint."""

    def __init__(
        self,
        realm_url: str = c.KEYCLOAK_REALM_URL,
        *,
        redirect_uri: str = c.PORTAL_REDIRECT_URI,
        code_page_id: str = "login-sms.ftl",
        code_field: str = "code",
        second_step: bool = True,
        redirect_to_code_page: bool = False,
        check_cookies: bool = False,
    ) -> None:
        self.realm_url = realm_url.rstrip("/")
        self.redirect_uri = redirect_uri
        self.code_page_id = code_page_id
        self.code_field = code_field
        self.second_step = second_step
        self.redirect_to_code_page = redirect_to_code_page
        self.check_cookies = check_cookies
        self.auth_url = f"{self.realm_url}/protocol/openid-connect/auth"
        self.action_url = f"{self.realm_url}/login-actions/authenticate"
        self.token_url = f"{self.realm_url}/protocol/openid-connect/token"
        # (method, path, sorted names of the form fields); never any value.
        self.requests: list[tuple[str, str, tuple[str, ...]]] = []
        self.forms: list[dict[str, str]] = []
        self.authorize_query: dict[str, str] = {}
        self.stage = "new"
        self.issued = 0
        self.refresh_token: str | None = None
        self.overrides: list[tuple[int, dict[str, str], str]] = []

    # -- scripting ---------------------------------------------------------------

    def answer_next_with(
        self, status: int, body: str = "", headers: dict[str, str] | None = None
    ) -> None:
        """Answer the next request with this instead of the normal behaviour."""
        self.overrides.append((status, headers or {}, body))

    def _action(self, execution: str) -> str:
        query = f"session_code=sc&execution={execution}&client_id=dtp-web&tab_id=t1"
        return f"{self.action_url}?{query}"

    def _tokens(self) -> tuple[int, dict[str, str], str]:
        self.issued += 1
        self.refresh_token = f"portal-refresh-{self.issued}"
        return (
            200,
            {"content-type": "application/json"},
            json.dumps(
                {
                    "access_token": f"portal-access-{self.issued}",
                    "refresh_token": self.refresh_token,
                    "id_token": "portal-id-token",
                    "token_type": "Bearer",
                    "expires_in": 300,
                    "refresh_expires_in": MONTH,
                    "scope": "openid email profile",
                }
            ),
        )

    def _final_redirect(self) -> tuple[int, dict[str, str], str]:
        self.stage = "redirected"
        query = urlencode(
            {
                "state": self.authorize_query.get("state", ""),
                "session_state": "fake-session-state",
                "iss": self.realm_url,
                "code": "fake-auth-code",
            }
        )
        return 302, {"Location": f"{self.redirect_uri}?{query}"}, ""

    def _code_page(self, wrong: bool = False) -> tuple[int, dict[str, str], str]:
        self.stage = "code"
        return (
            200,
            {},
            kc_page(
                self.code_page_id,
                self._action("sms"),
                message=WRONG_CODE_TEXT if wrong else None,
            ),
        )

    # -- the realm ---------------------------------------------------------------

    def handle(
        self, method: str, url: URL, form: dict[str, str], cookies: dict[str, str]
    ) -> tuple[int, dict[str, str], str]:
        """Answer one request: (status, headers, body)."""
        method = method.upper()
        self.requests.append((method, url.path, tuple(sorted(form))))
        self.forms.append(dict(form))
        if self.overrides:
            return self.overrides.pop(0)
        target = str(url.with_query(None).with_fragment(None))

        if method == "GET" and target == self.auth_url:
            self.authorize_query = dict(url.query)
            self.stage = "credentials"
            return (
                200,
                {"Set-Cookie": "AUTH_SESSION_ID=fake-session; Path=/; HttpOnly"},
                kc_page("login.ftl", self._action("pw")),
            )

        if target == self.action_url:
            if self.check_cookies and cookies.get("AUTH_SESSION_ID") != "fake-session":
                return (
                    400,
                    {},
                    kc_page("error.ftl", None, message="Cookie nicht gefunden."),
                )
            execution = url.query.get("execution")
            if method == "GET" and execution == "sms" and self.stage == "code":
                return self._code_page()
            if method == "POST" and execution == "pw" and self.stage == "credentials":
                if (form.get("username"), form.get("password")) != (EMAIL, PASSWORD):
                    return (
                        200,
                        {},
                        kc_page(
                            "login.ftl",
                            self._action("pw"),
                            field_error=WRONG_PASSWORD_TEXT,
                        ),
                    )
                if not self.second_step:
                    return self._final_redirect()
                if self.redirect_to_code_page:
                    self.stage = "code"
                    return 302, {"Location": self._action("sms")}, ""
                return self._code_page()
            if method == "POST" and execution == "sms" and self.stage == "code":
                # CKW's SMS form posts `code` and the button `login` only;
                # anything else is treated as a wrong code.
                strict = self.code_page_id == "login-sms.ftl"
                if form.get(self.code_field) != SMS_CODE or (
                    strict and set(form) != {"code", "login"}
                ):
                    return self._code_page(wrong=True)
                return self._final_redirect()
            return 400, {}, kc_page("login-page-expired.ftl", None)

        if method == "POST" and target == self.token_url:
            if form.get("grant_type") == "authorization_code":
                challenge = (
                    base64.urlsafe_b64encode(
                        hashlib.sha256(
                            form.get("code_verifier", "").encode("ascii")
                        ).digest()
                    )
                    .rstrip(b"=")
                    .decode("ascii")
                )
                if (
                    self.stage == "redirected"
                    and form.get("code") == "fake-auth-code"
                    and form.get("client_id") == self.authorize_query.get("client_id")
                    and form.get("redirect_uri") == self.redirect_uri
                    and challenge == self.authorize_query.get("code_challenge")
                    and "client_secret" not in form
                ):
                    self.stage = "done"
                    return self._tokens()
            elif (
                form.get("grant_type") == "refresh_token"
                and self.refresh_token is not None
                and form.get("refresh_token") == self.refresh_token
            ):
                return self._tokens()
            return 400, {}, '{"error": "invalid_grant"}'

        return 404, {}, ""

    # -- adapters ------------------------------------------------------------------

    def register(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Answer Home Assistant's mocked HTTP sessions (which have no cookies)."""

        async def _side_effect(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            status, headers, body = self.handle(method, url, dict(data or {}), {})
            return AiohttpClientMockResponse(
                method, url, status=status, text=body, headers=headers
            )

        aioclient_mock.get(self.auth_url, side_effect=_side_effect)
        aioclient_mock.get(self.action_url, side_effect=_side_effect)
        aioclient_mock.post(self.action_url, side_effect=_side_effect)
        aioclient_mock.post(self.token_url, side_effect=_side_effect)

    def app(self) -> web.Application:
        """Return the realm as an aiohttp application."""

        async def _handler(request: web.Request) -> web.Response:
            form = {key: str(value) for key, value in (await request.post()).items()}
            url = URL(self.realm_url).origin().join(request.rel_url)
            status, headers, body = self.handle(
                request.method, url, form, dict(request.cookies)
            )
            return web.Response(
                status=status,
                headers=headers,
                text=body,
                content_type=None if "content-type" in headers else "text/html",
            )

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", _handler)
        return app

    def paths(self) -> list[str]:
        """Return what was requested, as "METHOD last-path-part"."""
        return [
            f"{method} {path.rsplit('/', 1)[1]}" for method, path, _ in self.requests
        ]


# --- portal data API ----------------------------------------------------------


def wrapped(body: Any) -> dict[str, Any]:
    """Wrap a body the way every portal answer is wrapped."""
    return {
        "status": {
            "type": "SUCCESS",
            "code": 200,
            "message": None,
            "textId": None,
            "context": None,
        },
        "body": body,
    }


def accounts_payload(*gpnrs: str) -> dict[str, Any]:
    """Return an account answer; the first customer number is the main account."""
    return wrapped(
        {
            "accounts": [
                {
                    "gpnr": gpnr,
                    "name": "Forename Surname",
                    "address": {
                        "streetAddress": "Street 1",
                        "postalCode": "0000",
                        "city": "Nowhere",
                    },
                    "mainAccount": index == 0,
                }
                for index, gpnr in enumerate(gpnrs or (GPNR,))
            ]
        }
    )


def contract(
    meter_id: str = POINT_CONSUMPTION,
    location_id: str = LOCATION_ID,
    **overrides: Any,
) -> dict[str, Any]:
    """Return one contract in the portal's shape."""
    item = {
        "contractId": "contract-1",
        "meterId": meter_id,
        "supplyStartDate": "2020-01-01",
        "supplyEndDate": None,
        "contractDescription": "Strom",
        "deliveryType": "consumption",
        "locationId": location_id,
        "activeMeterGroupType": "BASIC",
        "energyTrackerAvailable": True,
        "locationWithMultipleContracts": False,
        "isFeedIn": False,
        "isProduction": False,
    }
    item.update(overrides)
    return item


def contracts_payload(*contracts: dict[str, Any]) -> dict[str, Any]:
    """Return a contract answer with the given active contracts."""
    return wrapped(
        {
            "activeContracts": list(contracts) if contracts else [contract()],
            "expiredContracts": [
                contract("CH1003600000000000000000000000009", "900009"),
            ],
        }
    )


def local_rows(
    first: date,
    last: date,
    *,
    energy: str = "0.25",
    cost: str | None = "0.05",
    drop_last_quarters: int = 0,
) -> list[dict[str, Any]]:
    """Return 96 rows per calendar day, naive local time, as the portal does.

    Daylight-saving days are not treated specially here; the tests that care
    build their rows by hand.
    """
    rows = []
    moment = datetime(first.year, first.month, first.day)
    end = datetime(last.year, last.month, last.day) + timedelta(days=1)
    while moment < end:
        row: dict[str, Any] = {
            "timestampStartOfPeriod": moment.strftime("%Y-%m-%dT%H:%M"),
            "energy": energy,
        }
        if cost is not None:
            row["amount"] = {"total": cost}
        rows.append(row)
        moment += timedelta(minutes=15)
    return rows[: len(rows) - drop_last_quarters] if drop_last_quarters else rows


def measurements_payload(
    rows: list[dict[str, Any]], kind: str | None = "consumption"
) -> dict[str, Any]:
    """Return a measurement answer for one location."""
    return wrapped(
        {
            "type": kind,
            "sumEnergy": "0",
            "amountAvailable": True,
            "maxPowerPerMonth": [],
            "measurements": rows,
        }
    )


def portal_point(
    point_id: str = POINT_CONSUMPTION,
    kind: MeterKind = MeterKind.CONSUMPTION,
    *,
    gpnr: str = GPNR,
    location_id: str = LOCATION_ID,
) -> DeliveryPoint:
    """Return a delivery point as the portal discovery stores it."""
    return DeliveryPoint(
        id=point_id,
        kind=kind,
        slug=point_id[-6:].lower(),
        supply_start=date(2020, 1, 1),
        extra={
            "gpnr": gpnr,
            "location_id": location_id,
            "meter_group_type": "BASIC",
        },
    )


def portal_entry_data(
    now: float | None = None, **token_overrides: Any
) -> dict[str, Any]:
    """Return config entry data of a portal entry. No password in it."""
    return {
        c.CONF_METHOD: c.METHOD_PORTAL,
        c.CONF_ACCOUNT_ID: GPNR,
        c.CONF_EMAIL: EMAIL,
        c.CONF_TOKEN: token_data(now, **token_overrides),
        c.CONF_DELIVERY_POINTS: [portal_point().as_dict()],
    }


__all__ = [
    "ACCOUNT_URL",
    "CONTRACTS_URL",
    "EMAIL",
    "LOCATION_ID",
    "MEASUREMENTS_URL",
    "MONTH",
    "PASSWORD",
    "POINT_RETURN",
    "SMS_CODE",
    "FakeKeycloak",
]
