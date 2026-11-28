"""Config flow (menu, OpenEnergy, its reauth) and options flow.

The portal steps are in test_config_flow_portal.py.
"""

from typing import Any
from urllib.parse import parse_qs, urlparse

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import config_entry_oauth2_flow
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.throttle import async_get_limiter

from .conftest import (
    CLIENT_ID,
    CUSTOMER_URL,
    POINT_CONSUMPTION,
    POINT_RETURN,
    USER_ID,
    customer_payload,
    entry_data,
)

LOCAL_REDIRECT = "https://example.com/auth/external/callback"
MY_REDIRECT = "https://my.home-assistant.io/redirect/oauth"
NEW_TOKEN = {
    "access_token": "issued-access-token",
    "refresh_token": "issued-refresh-token",
    "token_type": "Bearer",
    "expires_in": 300,
    "refresh_expires_in": 2_592_000,
    "id_token": "issued-id-token",
}

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "current_request_with_host", "no_sleep", "hass_storage"
)


async def start_openenergy(
    hass: HomeAssistant, client_id: str = CLIENT_ID, secret: str | None = None
) -> dict[str, Any]:
    """Go from the menu to the point where the browser would open."""
    result = await hass.config_entries.flow.async_init(
        c.DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": c.METHOD_OPENENERGY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "openenergy"
    user_input = {c.CONF_CLIENT_ID: client_id}
    if secret is not None:
        user_input[c.CONF_CLIENT_SECRET] = secret
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def come_back_from_ckw(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    result: dict[str, Any],
    redirect_uri: str = LOCAL_REDIRECT,
) -> dict[str, Any]:
    """Play the browser returning with an authorization code."""
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    state = config_entry_oauth2_flow._encode_jwt(
        hass, {"flow_id": result["flow_id"], "redirect_uri": redirect_uri}
    )
    client = await hass_client_no_auth()
    response = await client.get(f"/auth/external/callback?code=abcd&state={state}")
    assert response.status == 200
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()
    return result


def token_requests(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if str(call[1]) == c.OAUTH_TOKEN_URL
    ]


# --- menu ---------------------------------------------------------------------


async def test_flow_starts_with_a_menu_of_both_methods(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        c.DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == ["openenergy", "portal"]


# --- method A: OpenEnergy -----------------------------------------------------


async def test_client_id_is_required(hass: HomeAssistant) -> None:
    result = await start_openenergy(hass, client_id="   ")
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {c.CONF_CLIENT_ID: "client_id_required"}


async def test_authorize_url_uses_pkce_and_no_fragment_response_mode(
    hass: HomeAssistant,
) -> None:
    result = await start_openenergy(hass)
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    url = urlparse(result["url"])
    query = {key: values[0] for key, values in parse_qs(url.query).items()}

    assert f"{url.scheme}://{url.netloc}{url.path}" == c.OAUTH_AUTHORIZE_URL
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == LOCAL_REDIRECT
    assert query["scope"] == "openid"
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) == 43
    assert "response_mode" not in query
    assert "client_secret" not in query
    assert "code_verifier" not in query


async def test_redirect_goes_through_my_home_assistant_when_available(
    hass: HomeAssistant,
) -> None:
    hass.config.components.add("my")
    result = await start_openenergy(hass)
    query = parse_qs(urlparse(result["url"]).query)
    assert query["redirect_uri"] == [MY_REDIRECT]


async def test_full_flow_creates_the_entry(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    no_sleep: list[float],
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())

    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "CKW Energy (OpenEnergy)"
    entry = result["result"]
    assert entry.unique_id == f"openenergy_{USER_ID}"
    data = entry.data
    assert data[c.CONF_METHOD] == c.METHOD_OPENENERGY
    assert data[c.CONF_ACCOUNT_ID] == USER_ID
    assert data[c.CONF_CLIENT_ID] == CLIENT_ID
    assert data[c.CONF_CLIENT_SECRET] == ""
    assert "auth_implementation" not in data
    token = data[c.CONF_TOKEN]
    # CKW's answer has an id_token (name, e-mail address); it is not stored.
    assert "id_token" not in token
    assert token["access_token"] == "issued-access-token"
    assert token["refresh_token"] == "issued-refresh-token"
    assert token["refresh_expires_at"] - token["refreshed_at"] == 2_592_000
    assert token["expires_at"] - token["refreshed_at"] == 300
    assert data[c.CONF_DELIVERY_POINTS] == [
        {
            "id": POINT_CONSUMPTION,
            "kind": "consumption",
            "slug": "000001",
            "supply_start": "2020-01-01",
            "supply_end": None,
            "extra": {},
        },
        {
            "id": POINT_RETURN,
            "kind": "return",
            "slug": "000002",
            "supply_start": "2020-01-01",
            "supply_end": None,
            "extra": {},
        },
    ]

    # The code exchange: PKCE verifier, public client without a secret.
    (exchange,) = token_requests(aioclient_mock)
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["code"] == "abcd"
    assert exchange["client_id"] == CLIENT_ID
    assert exchange["redirect_uri"] == LOCAL_REDIRECT
    assert len(exchange["code_verifier"]) >= 43
    assert "client_secret" not in exchange

    # The customer lookup used the new token and kept a distance to the
    # code exchange.
    customer = next(
        call for call in aioclient_mock.mock_calls if str(call[1]) == CUSTOMER_URL
    )
    assert customer[3]["authorization"] == "Bearer issued-access-token"
    # (The clock is frozen: a pause is recorded exactly as it was drawn.)
    assert len(no_sleep) == 1
    assert 2.0 <= no_sleep[0] <= 6.0

    # The entry is set up, and setting up asked CKW for nothing more.
    assert entry.state is ConfigEntryState.LOADED
    assert aioclient_mock.call_count == 2


async def test_confidential_client_sends_its_secret(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await start_openenergy(hass, secret="fake-client-secret")
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[c.CONF_CLIENT_SECRET] == "fake-client-secret"
    (exchange,) = token_requests(aioclient_mock)
    assert exchange["client_secret"] == "fake-client-secret"


async def test_same_account_twice_is_refused(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_entry: MockConfigEntry,
) -> None:
    mock_entry.add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(c.DOMAIN)) == 1


async def test_same_metering_point_through_another_login_is_refused(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    # The household already exists under a different account id (as it would
    # after signing in with the other method).
    MockConfigEntry(
        domain=c.DOMAIN, unique_id="portal_0000001", data=entry_data()
    ).add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_new_meters_never_reuse_a_slug_of_another_entry(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    other = entry_data()
    other[c.CONF_DELIVERY_POINTS] = [
        {
            "id": "CH1003600000000000000000009000001",
            "kind": "consumption",
            "slug": "000001",
        }
    ]
    MockConfigEntry(
        domain=c.DOMAIN, unique_id="openenergy_other", data=other
    ).add_to_hass(hass)
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    slugs = [item["slug"] for item in result["result"].data[c.CONF_DELIVERY_POINTS]]
    assert slugs == ["0000001", "000002"]


async def test_account_without_electricity_meters(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    payload = customer_payload()
    payload["User"][0]["locations"][0]["meters"] = []
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=payload)
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_meters"


@pytest.mark.parametrize(
    ("status", "reason", "requests"),
    [
        (403, "forbidden", 1),
        (429, "rate_limited", 1),
        (400, "cannot_connect", 1),
    ],
)
async def test_customer_lookup_errors_abort_after_a_single_attempt(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    reason: str,
    requests: int,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, status=status)
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    lookups = [c_ for c_ in aioclient_mock.mock_calls if str(c_[1]) == CUSTOMER_URL]
    assert len(lookups) == requests
    assert hass.config_entries.async_entries(c.DOMAIN) == []


async def test_403_during_setup_pauses_background_requests(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, status=403)
    result = await start_openenergy(hass)
    await come_back_from_ckw(hass, hass_client_no_auth, result)
    limiter = await async_get_limiter(hass)
    assert limiter.blocked_reason == "forbidden"


async def test_token_that_ckw_does_not_accept_for_the_api(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, status=401)
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_auth"


async def test_code_exchange_rejected(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(
        c.OAUTH_TOKEN_URL, status=401, json={"error": "unauthorized_client"}
    )
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_unauthorized"
    assert aioclient_mock.call_count == 1


async def test_user_cancels_at_ckw(
    hass: HomeAssistant, hass_client_no_auth: ClientSessionGenerator
) -> None:
    result = await start_openenergy(hass)
    state = config_entry_oauth2_flow._encode_jwt(
        hass, {"flow_id": result["flow_id"], "redirect_uri": LOCAL_REDIRECT}
    )
    client = await hass_client_no_auth()
    await client.get(f"/auth/external/callback?error=access_denied&state={state}")
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "user_rejected_authorize"


async def test_failed_customer_lookup_can_be_repeated_without_a_new_sign_in(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A passing problem after the sign-in does not throw the tokens away."""
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, status=503)
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "account_retry"
    assert result["errors"] == {"base": "account_unreachable"}
    assert hass.config_entries.async_entries(c.DOMAIN) == []

    aioclient_mock.clear_requests()
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (
        result["result"].data[c.CONF_TOKEN]["refresh_token"]
        == (NEW_TOKEN["refresh_token"])
    )
    # Only the lookup was repeated: no second code exchange, no refresh.
    assert token_requests(aioclient_mock) == []


async def test_customer_lookup_gives_up_after_three_attempts(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, status=500)
    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["step_id"] == "account_retry"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "account_retry"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    lookups = [c_ for c_ in aioclient_mock.mock_calls if str(c_[1]) == CUSTOMER_URL]
    assert len(lookups) == 3


async def test_code_exchange_keeps_its_distance_to_the_request_before_it(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    no_sleep: list[float],
) -> None:
    """The exchange of the authorization code goes through the limiter too."""
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())

    async def earlier() -> None:
        return None

    limiter = await async_get_limiter(hass)
    await limiter.call(earlier, counts_toward_cap=False)
    assert no_sleep == []

    result = await start_openenergy(hass)
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # One pause before the exchange, one before the customer lookup.
    low, high = c.INTERACTIVE_PAUSE_SECONDS
    assert len(no_sleep) == 2
    assert all(low <= pause <= high for pause in no_sleep)


# --- reauth -------------------------------------------------------------------


async def start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    return result


async def test_reauth_signs_in_again_and_keeps_slugs(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_entry: MockConfigEntry,
) -> None:
    data = dict(mock_entry.data)
    # A slug that was lengthened once must survive the reauth.
    points = [dict(item) for item in data[c.CONF_DELIVERY_POINTS]]
    points[0]["slug"] = "0000001"
    data[c.CONF_DELIVERY_POINTS] = points
    data[c.CONF_CLIENT_SECRET] = "stored-secret"
    mock_entry = MockConfigEntry(
        domain=c.DOMAIN,
        title=mock_entry.title,
        unique_id=mock_entry.unique_id,
        data=data,
    )
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())

    result = await start_reauth(hass, mock_entry)
    # The form offers the stored client id; the secret field stays empty.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {c.CONF_CLIENT_ID: CLIENT_ID}
    )
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_entry.data[c.CONF_TOKEN]["refresh_token"] == "issued-refresh-token"
    assert mock_entry.data[c.CONF_CLIENT_SECRET] == "stored-secret"
    assert [item["slug"] for item in mock_entry.data[c.CONF_DELIVERY_POINTS]] == [
        "0000001",
        "000002",
    ]
    (exchange,) = token_requests(aioclient_mock)
    assert exchange["client_secret"] == "stored-secret"
    assert len(hass.config_entries.async_entries(c.DOMAIN)) == 1
    assert mock_entry.state is ConfigEntryState.LOADED


async def test_reauth_can_switch_to_a_new_client_id(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_entry: MockConfigEntry,
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=customer_payload())
    result = await start_reauth(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {c.CONF_CLIENT_ID: "replacement-client"}
    )
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)
    assert result["reason"] == "reauth_successful"
    assert mock_entry.data[c.CONF_CLIENT_ID] == "replacement-client"


async def test_reauth_with_a_different_account_is_refused(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_entry: MockConfigEntry,
) -> None:
    payload = customer_payload()
    payload["User"][0]["id"] = "user-0002"
    aioclient_mock.post(c.OAUTH_TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(CUSTOMER_URL, json=payload)
    old_token = dict(mock_entry.data[c.CONF_TOKEN])

    result = await start_reauth(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {c.CONF_CLIENT_ID: CLIENT_ID}
    )
    result = await come_back_from_ckw(hass, hass_client_no_auth, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert mock_entry.data[c.CONF_TOKEN] == old_token


async def test_reauth_requires_a_client_id(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    result = await start_reauth(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {c.CONF_CLIENT_ID: " "}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {c.CONF_CLIENT_ID: "client_id_required"}


# --- options ------------------------------------------------------------------


def options_input(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        c.CONF_PAUSE_MIN: 5,
        c.CONF_PAUSE_MAX: 20,
        c.CONF_DAILY_CAP: 40,
        c.CONF_HISTORY_DAYS: 730,
        c.CONF_BACKFILL_GAP_MIN: 4,
        c.CONF_BACKFILL_GAP_MAX: 12,
        c.CONF_OVERLAP_DAYS: 7,
        c.CONF_CHUNK_DAYS: 7,
        c.CONF_WINDOW_START: "05:00:00",
        c.CONF_WINDOW_END: "09:00:00",
    }
    values.update(overrides)
    return values


async def test_options_are_saved_as_integers(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    mock_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        options_input(
            **{
                c.CONF_PAUSE_MIN: 30.0,
                c.CONF_PAUSE_MAX: 90.0,
                c.CONF_DAILY_CAP: 12.0,
                c.CONF_WINDOW_START: "04:30:00",
                c.CONF_WINDOW_END: "07:00:00",
            }
        ),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options[c.CONF_PAUSE_MIN] == 30
    assert isinstance(mock_entry.options[c.CONF_PAUSE_MIN], int)
    assert mock_entry.options[c.CONF_PAUSE_MAX] == 90
    assert mock_entry.options[c.CONF_DAILY_CAP] == 12
    assert mock_entry.options[c.CONF_WINDOW_START] == "04:30:00"


@pytest.mark.parametrize(
    ("overrides", "errors"),
    [
        (
            {c.CONF_PAUSE_MIN: 20, c.CONF_PAUSE_MAX: 21},
            {c.CONF_PAUSE_MAX: "pause_spread"},
        ),
        (
            {c.CONF_BACKFILL_GAP_MIN: 30, c.CONF_BACKFILL_GAP_MAX: 30},
            {c.CONF_BACKFILL_GAP_MAX: "gap_spread"},
        ),
        (
            {c.CONF_WINDOW_START: "08:30:00", c.CONF_WINDOW_END: "09:00:00"},
            {c.CONF_WINDOW_END: "window_too_short"},
        ),
    ],
)
async def test_options_that_would_make_requests_predictable_are_refused(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
    overrides: dict[str, Any],
    errors: dict[str, str],
) -> None:
    mock_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], options_input(**overrides)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    assert dict(mock_entry.options) == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {c.CONF_PAUSE_MIN: c.MIN_PAUSE_MIN - 1},
        {c.CONF_PAUSE_MAX: c.MIN_PAUSE_MAX - 1},
        {c.CONF_DAILY_CAP: c.MAX_DAILY_CAP + 1},
        {c.CONF_BACKFILL_GAP_MIN: c.MIN_BACKFILL_GAP_MIN - 1},
        {c.CONF_CHUNK_DAYS: c.MAX_CHUNK_DAYS + 1},
        {c.CONF_OVERLAP_DAYS: 0},
    ],
)
async def test_the_form_does_not_accept_values_beyond_the_safe_limits(
    hass: HomeAssistant, mock_entry: MockConfigEntry, overrides: dict[str, Any]
) -> None:
    mock_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], options_input(**overrides)
        )
    assert dict(mock_entry.options) == {}
