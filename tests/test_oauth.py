"""The OAuth implementation and its refresh function against a mocked Keycloak."""

from typing import Any

from aiohttp import ClientConnectionError
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.errors import (
    CkwAuthError,
    CkwError,
    CkwForbiddenError,
    CkwRateLimitedError,
    CkwTransientError,
)
from custom_components.ckw_energy.oauth import (
    OpenEnergyOAuth2Implementation,
    make_refresh,
)

from .conftest import CLIENT_ID, REFRESH_TOKEN, token_data


def test_authorize_parameters(hass: HomeAssistant) -> None:
    implementation = OpenEnergyOAuth2Implementation(hass, CLIENT_ID)
    data = implementation.extra_authorize_data
    assert data["scope"] == "openid"
    assert data["code_challenge_method"] == "S256"
    assert data["code_challenge"]
    assert "response_mode" not in data
    assert implementation.authorize_url == c.OAUTH_AUTHORIZE_URL
    assert implementation.token_url == c.OAUTH_TOKEN_URL
    assert implementation.domain == c.DOMAIN
    assert implementation.name == "CKW OpenEnergy"


def test_every_login_gets_its_own_pkce_verifier(hass: HomeAssistant) -> None:
    first = OpenEnergyOAuth2Implementation(hass, CLIENT_ID)
    second = OpenEnergyOAuth2Implementation(hass, CLIENT_ID)
    assert first.code_verifier != second.code_verifier


async def test_refresh_keeps_fields_the_answer_does_not_repeat(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        c.OAUTH_TOKEN_URL,
        json={"access_token": "next-access", "expires_in": 300},
    )
    refresh = make_refresh(OpenEnergyOAuth2Implementation(hass, CLIENT_ID))
    token = await refresh(token_data())

    assert token["access_token"] == "next-access"
    # Keycloak did not rotate here, so the old refresh token stays.
    assert token["refresh_token"] == REFRESH_TOKEN
    body: dict[str, Any] = aioclient_mock.mock_calls[0][2]
    assert body["grant_type"] == "refresh_token"
    assert body["refresh_token"] == REFRESH_TOKEN
    assert body["client_id"] == CLIENT_ID
    assert "client_secret" not in body


async def test_refresh_sends_the_secret_of_a_confidential_client(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        c.OAUTH_TOKEN_URL, json={"access_token": "next-access", "expires_in": 300}
    )
    refresh = make_refresh(
        OpenEnergyOAuth2Implementation(hass, CLIENT_ID, "fake-client-secret")
    )
    await refresh(token_data())
    assert aioclient_mock.mock_calls[0][2]["client_secret"] == "fake-client-secret"


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, CkwAuthError),
        (401, CkwAuthError),
        (403, CkwForbiddenError),
        (404, CkwTransientError),
        (408, CkwTransientError),
        (429, CkwRateLimitedError),
        (500, CkwTransientError),
        (503, CkwTransientError),
    ],
)
async def test_refresh_error_statuses(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[CkwError],
) -> None:
    aioclient_mock.post(
        c.OAUTH_TOKEN_URL, status=status, json={"error": "invalid_grant"}
    )
    refresh = make_refresh(OpenEnergyOAuth2Implementation(hass, CLIENT_ID))
    with pytest.raises(error) as caught:
        await refresh(token_data())
    assert type(caught.value) is error
    assert REFRESH_TOKEN not in str(caught.value)


@pytest.mark.parametrize("exc", [TimeoutError(), ClientConnectionError("boom")])
async def test_refresh_without_an_answer_is_transient(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.post(c.OAUTH_TOKEN_URL, exc=exc)
    refresh = make_refresh(OpenEnergyOAuth2Implementation(hass, CLIENT_ID))
    with pytest.raises(CkwTransientError):
        await refresh(token_data())
