"""Config flow of sign-in method B: credentials, SMS code, reauth.

CKW's Keycloak and the portal API are played by `portal_fakes` through Home
Assistant's mocked HTTP sessions. The limiter's pauses are instant and
recorded (`no_sleep`).
"""

import json
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.throttle import async_get_limiter

from .conftest import GPNR, POINT_CONSUMPTION, POINT_RETURN, entry_data
from .portal_fakes import (
    ACCOUNT_URL,
    CONTRACTS_URL,
    EMAIL,
    LOCATION_ID,
    MONTH,
    PASSWORD,
    SMS_CODE,
    FakeKeycloak,
    accounts_payload,
    contract,
    contracts_payload,
    kc_page,
    portal_entry_data,
)

pytestmark = pytest.mark.usefixtures("recorder_mock", "no_sleep", "hass_storage")


@pytest.fixture
def keycloak(aioclient_mock: AiohttpClientMocker) -> FakeKeycloak:
    """CKW's login, with an account and one consumption contract behind it."""
    fake = FakeKeycloak()
    fake.register(aioclient_mock)
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    aioclient_mock.get(CONTRACTS_URL, json=contracts_payload())
    return fake


async def open_portal_form(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        c.DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": c.METHOD_PORTAL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal"
    assert result["errors"] == {}
    return result


async def submit(
    hass: HomeAssistant, result: dict[str, Any], **user_input: str
) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    return result


async def to_code_form(hass: HomeAssistant) -> dict[str, Any]:
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["type"] is FlowResultType.FORM
    assert (result["step_id"], result["errors"]) == ("portal_code", {}), result[
        "description_placeholders"
    ]
    return result


def api_calls(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [call[1].path.rsplit("/", 1)[1] for call in aioclient_mock.mock_calls]


# --- setting up ---------------------------------------------------------------


async def test_opening_the_form_sends_nothing(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await open_portal_form(hass)
    assert keycloak.requests == []
    assert result["description_placeholders"]["message"] == ""
    assert list(result["data_schema"].schema) == ["email", "password"]


async def test_full_flow_creates_the_entry_without_the_password(
    hass: HomeAssistant,
    keycloak: FakeKeycloak,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    no_sleep: list[float],
) -> None:
    result = await to_code_form(hass)
    # Password accepted; nothing but the login page and the credentials so far.
    assert keycloak.paths() == ["GET auth", "POST authenticate"]
    assert list(result["data_schema"].schema) == ["code"]

    result = await submit(hass, result, code=" 123 456 ")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "CKW Energy (myCKW)"
    entry = result["result"]
    assert entry.unique_id == f"portal_{GPNR}"
    data = entry.data
    assert set(data) == {
        c.CONF_METHOD,
        c.CONF_ACCOUNT_ID,
        c.CONF_EMAIL,
        c.CONF_TOKEN,
        c.CONF_DELIVERY_POINTS,
    }
    assert data[c.CONF_METHOD] == c.METHOD_PORTAL
    assert data[c.CONF_ACCOUNT_ID] == GPNR
    assert data[c.CONF_EMAIL] == EMAIL
    token = data[c.CONF_TOKEN]
    assert token["access_token"] == "portal-access-1"
    assert token["refresh_token"] == "portal-refresh-1"
    assert token["refresh_expires_at"] - token["refreshed_at"] == MONTH
    assert "id_token" not in token
    assert data[c.CONF_DELIVERY_POINTS] == [
        {
            "id": POINT_CONSUMPTION,
            "kind": "consumption",
            "slug": "000001",
            "supply_start": "2020-01-01",
            "supply_end": None,
            "extra": {
                "gpnr": GPNR,
                "location_id": LOCATION_ID,
                "meter_group_type": "BASIC",
            },
        }
    ]

    # Neither the password nor the code is anywhere in the entry.
    stored = json.dumps(entry.as_dict(), default=str)
    assert PASSWORD not in stored
    assert SMS_CODE not in stored

    # Login page, credentials, code, token exchange, account, contracts.
    assert api_calls(aioclient_mock) == [
        "auth",
        "authenticate",
        "authenticate",
        "token",
        "account",
        "contracts",
    ]
    assert keycloak.forms[2]["code"] == SMS_CODE  # spaces removed
    # Every request after the first waited the interactive 2-6 seconds.
    assert len(no_sleep) == 5
    assert all(2.0 <= pause <= 6.0 for pause in no_sleep)
    assert len(set(no_sleep)) == 5
    # The login is not charged to the data budget; the two lookups are.
    limiter = await async_get_limiter(hass)
    assert limiter.data_requests_last_day() == 2

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    # Setting the entry up sends nothing more.
    assert aioclient_mock.call_count == 6


async def test_missing_time_zone_ends_the_flow_before_any_lookup(
    hass: HomeAssistant, keycloak: FakeKeycloak, aioclient_mock: AiohttpClientMocker
) -> None:
    """Setting the entry up would fail for the same reason; say so here."""
    result = await to_code_form(hass)
    with patch(
        "custom_components.ckw_energy.config_flow.dt_util.async_get_time_zone",
        AsyncMock(return_value=None),
    ):
        result = await submit(hass, result, code=SMS_CODE)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_time_zone"
    assert "account" not in api_calls(aioclient_mock)
    assert hass.config_entries.async_entries(c.DOMAIN) == []


async def test_account_without_a_second_step_skips_the_code_form(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    keycloak.second_step = False
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=f"  {EMAIL} ", password=PASSWORD)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[c.CONF_EMAIL] == EMAIL


async def test_empty_fields_send_nothing(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await open_portal_form(hass)
    result = await submit(hass, result, email="   ", password=PASSWORD)
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "credentials_required"}
    assert keycloak.requests == []

    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["step_id"] == "portal_code"
    result = await submit(hass, result, code="   ")
    assert result["step_id"] == "portal_code"
    assert result["errors"] == {"base": "code_required"}
    assert len(keycloak.requests) == 2


async def test_wrong_password_shows_ckws_text_and_the_next_try_reuses_the_login(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=EMAIL, password="wrong")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["message"] == (
        "\n\nCKW [login]: «Ungültiger Benutzername oder Passwort.»"
    )
    # The e-mail address is offered again, the password is not.
    schema = result["data_schema"].schema
    assert next(iter(schema)).default() == EMAIL

    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["step_id"] == "portal_code"
    assert result["description_placeholders"]["message"] == ""
    assert keycloak.paths() == ["GET auth", "POST authenticate", "POST authenticate"]
    # A wrong password does not trip the circuit breaker.
    assert (await async_get_limiter(hass)).blocked_until is None


async def test_wrong_code_shows_ckws_text_and_can_be_corrected(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await to_code_form(hass)
    result = await submit(hass, result, code="000000")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal_code"
    assert result["errors"] == {"base": "invalid_code"}
    assert result["description_placeholders"]["message"] == (
        "\n\nCKW [login-sms]: «Der Code ist ungültig.»"
    )

    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert keycloak.paths().count("POST authenticate") == 3


async def test_keycloaks_own_otp_page_is_answered_too(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    keycloak.code_page_id = "login-otp.ftl"
    keycloak.code_field = "otp"
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "page_id", ["phone-number-form.ftl", "something-new.ftl", "code.ftl"]
)
async def test_a_page_that_does_not_ask_for_the_code_ends_the_login(
    hass: HomeAssistant, keycloak: FakeKeycloak, page_id: str
) -> None:
    """An account without a mobile number gets `phone-number-form` (theme).

    No SMS was sent, so the code form must not appear: the login stops and
    the form names the page.
    """
    keycloak.code_page_id = page_id
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "unexpected_page"}
    assert (
        f"[{page_id.removesuffix('.ftl')}]"
        in (result["description_placeholders"]["message"])
    )
    assert keycloak.paths().count("POST authenticate") == 1


# --- failures -----------------------------------------------------------------


async def test_403_from_the_login_ends_the_flow_and_pauses_requests(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    keycloak.answer_next_with(403, "<html>blocked</html>")
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "portal_forbidden"
    assert len(keycloak.requests) == 1
    limiter = await async_get_limiter(hass)
    assert limiter.blocked_reason == "forbidden"


async def test_429_from_the_login_ends_the_flow(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await to_code_form(hass)
    keycloak.answer_next_with(429, "", {"Retry-After": "600"})
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "rate_limited"


async def test_server_error_is_not_retried_but_the_user_can_try_again(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    keycloak.answer_next_with(503)
    result = await open_portal_form(hass)
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "cannot_connect"}
    assert len(keycloak.requests) == 1

    # The next try starts a new login from the login page.
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["step_id"] == "portal_code"
    assert keycloak.paths() == ["GET auth", "GET auth", "POST authenticate"]


async def test_unknown_page_stops_the_login_and_names_the_page(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await open_portal_form(hass)
    keycloak.answer_next_with(200, kc_page("login.ftl", keycloak.action_url))
    keycloak.answer_next_with(200, kc_page("login-update-password.ftl", "/x"))
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "unexpected_page"}
    assert result["description_placeholders"]["message"] == (
        "\n\nCKW [login-update-password]"
    )


async def test_login_that_timed_out_while_waiting_for_the_code(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await to_code_form(hass)
    keycloak.answer_next_with(400, kc_page("login-page-expired.ftl", None))
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "login_expired"}

    # Starting over works, with a fresh login.
    keycloak.stage = "new"
    result = await submit(hass, result, email=EMAIL, password=PASSWORD)
    assert result["step_id"] == "portal_code"
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_error_page_from_ckw_is_shown(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await to_code_form(hass)
    keycloak.answer_next_with(
        400, kc_page("error.ftl", None, message="Zu viele Versuche.")
    )
    result = await submit(hass, result, code=SMS_CODE)
    assert result["step_id"] == "portal"
    assert result["errors"] == {"base": "login_failed"}
    assert result["description_placeholders"]["message"] == (
        "\n\nCKW [error]: «Zu viele Versuche.»"
    )


async def test_abandoned_flow_drops_the_login_and_its_cookies(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await to_code_form(hass)
    handler = hass.config_entries.flow._progress[result["flow_id"]]
    assert handler._portal_login is not None
    session = handler._portal_session
    assert session is not None

    hass.config_entries.flow.async_abort(result["flow_id"])

    assert handler._portal_login is None
    assert handler._portal_session is None
    assert session.closed


@pytest.mark.parametrize(
    ("status", "reason"),
    [(403, "portal_forbidden"), (429, "rate_limited"), (400, "cannot_connect")],
)
async def test_account_lookup_errors_after_the_login(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    reason: str,
) -> None:
    fake = FakeKeycloak()
    fake.register(aioclient_mock)
    aioclient_mock.get(ACCOUNT_URL, status=status)
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    # A single attempt while the user waits.
    assert api_calls(aioclient_mock).count("account") == 1


async def test_failed_account_lookup_does_not_cost_a_second_login(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Password and SMS code were accepted; then one request times out."""
    fake = FakeKeycloak()
    fake.register(aioclient_mock)
    answers = [503, 503, 200]

    async def _account(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        status = answers.pop(0)
        if status != 200:
            return AiohttpClientMockResponse(method, url, status=status)
        return AiohttpClientMockResponse(method, url, json=accounts_payload())

    aioclient_mock.get(ACCOUNT_URL, side_effect=_account)
    aioclient_mock.get(CONTRACTS_URL, json=contracts_payload())
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "account_retry"
    assert result["errors"] == {"base": "account_unreachable"}
    logins = len(fake.requests)

    result = await submit(hass, result)
    assert result["step_id"] == "account_retry"
    result = await submit(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[c.CONF_TOKEN]["refresh_token"] == "portal-refresh-1"
    # No further request went to the login.
    assert len(fake.requests) == logins
    assert api_calls(aioclient_mock).count("account") == 3
    stored = json.dumps(result["result"].as_dict(), default=str)
    assert PASSWORD not in stored
    assert SMS_CODE not in stored


async def test_account_without_active_contracts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    fake = FakeKeycloak()
    fake.register(aioclient_mock)
    aioclient_mock.get(ACCOUNT_URL, json=accounts_payload())
    payload = contracts_payload()
    payload["body"]["activeContracts"] = []
    aioclient_mock.get(CONTRACTS_URL, json=payload)
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_meters"


# --- duplicates ---------------------------------------------------------------


async def test_same_account_twice_is_refused(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    MockConfigEntry(
        domain=c.DOMAIN, unique_id=f"portal_{GPNR}", data=portal_entry_data()
    ).add_to_hass(hass)
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(c.DOMAIN)) == 1


async def test_household_already_set_up_through_openenergy_is_refused(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    """Both methods would write the same statistics."""
    MockConfigEntry(
        domain=c.DOMAIN, unique_id="openenergy_user-0001", data=entry_data()
    ).add_to_hass(hass)
    result = await to_code_form(hass)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- reauth -------------------------------------------------------------------


def old_entry(**changes: Any) -> MockConfigEntry:
    data = portal_entry_data(refresh_token="expired-refresh-token")
    data.update(changes)
    return MockConfigEntry(
        domain=c.DOMAIN,
        title="CKW Energy (myCKW)",
        unique_id=f"portal_{data[c.CONF_ACCOUNT_ID]}",
        data=data,
    )


async def start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portal_reauth"
    return result


async def test_reauth_asks_for_password_and_code_again_and_keeps_the_rest(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    points = [dict(item) for item in portal_entry_data()[c.CONF_DELIVERY_POINTS]]
    # A slug that was lengthened once must survive the reauth.
    points[0]["slug"] = "0000001"
    entry = old_entry(**{c.CONF_DELIVERY_POINTS: points})
    keycloak_contracts = contracts_payload(
        contract(), contract(POINT_RETURN, isFeedIn=True)
    )
    assert keycloak_contracts  # a new contract appeared since the first sign-in

    result = await start_reauth(hass, entry)
    # The form names the account and asks for the password only.
    assert result["description_placeholders"]["email"] == EMAIL
    assert result["description_placeholders"]["title"] == "CKW Energy (myCKW)"
    assert list(result["data_schema"].schema) == ["password"]
    assert keycloak.requests == []

    result = await submit(hass, result, password="wrong")
    assert result["step_id"] == "portal_reauth"
    assert result["errors"] == {"base": "invalid_auth"}

    result = await submit(hass, result, password=PASSWORD)
    assert result["step_id"] == "portal_code"
    # The stored e-mail address was used.
    assert keycloak.forms[-1]["username"] == EMAIL

    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"

    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "portal-refresh-1"
    assert entry.data[c.CONF_EMAIL] == EMAIL
    assert entry.data[c.CONF_METHOD] == c.METHOD_PORTAL
    assert [item["slug"] for item in entry.data[c.CONF_DELIVERY_POINTS]] == ["0000001"]
    stored = json.dumps(entry.as_dict(), default=str)
    assert PASSWORD not in stored
    assert SMS_CODE not in stored
    assert len(hass.config_entries.async_entries(c.DOMAIN)) == 1
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_with_a_different_account_is_refused(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    entry = old_entry(**{c.CONF_ACCOUNT_ID: "0000002"})
    result = await start_reauth(hass, entry)
    result = await submit(hass, result, password=PASSWORD)
    result = await submit(hass, result, code=SMS_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[c.CONF_TOKEN]["refresh_token"] == "expired-refresh-token"


async def test_reauth_requires_a_password(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await start_reauth(hass, old_entry())
    result = await submit(hass, result, password="")
    assert result["step_id"] == "portal_reauth"
    assert result["errors"] == {"base": "credentials_required"}
    assert keycloak.requests == []


async def test_reauth_that_times_out_returns_to_the_password_form(
    hass: HomeAssistant, keycloak: FakeKeycloak
) -> None:
    result = await start_reauth(hass, old_entry())
    result = await submit(hass, result, password=PASSWORD)
    keycloak.answer_next_with(400, kc_page("login-page-expired.ftl", None))
    result = await submit(hass, result, code=SMS_CODE)
    assert result["step_id"] == "portal_reauth"
    assert result["errors"] == {"base": "login_expired"}
