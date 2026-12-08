"""The emailed-code login: set up once by a person, then refresh-token only."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from botocore.exceptions import ClientError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.athlon_groendus import api
from custom_components.athlon_groendus.const import DOMAIN

AUTH = {"IdToken": "id", "AccessToken": "access", "RefreshToken": "refresh-1", "ExpiresIn": 3600}
DRIVER = {"getDriver": {"chargepoints": [{"chargepointId": "CP-1", "currentTariff": {"currency": "EUR"}}]}}


class FakeCognito:
    """Records Cognito calls; answers like the PowerD user pool does."""

    def __init__(self, *, code: str = "123456", refresh_error: str | None = None, rotate: bool = False) -> None:
        self.calls: list[str] = []
        self.code = code
        self.refresh_error = refresh_error
        self.rotate = rotate

    def initiate_auth(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("initiate_auth")
        assert kwargs["AuthFlow"] == "CUSTOM_AUTH"
        return {"ChallengeName": "PASSWORD_VERIFIER", "ChallengeParameters": {"USERNAME": "u"}, "Session": "s1"}

    def respond_to_auth_challenge(self, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["ChallengeName"]
        self.calls.append(f"respond:{name}")
        if name == "PASSWORD_VERIFIER":
            # Password accepted, portal mails a code.
            return {"ChallengeName": "CUSTOM_CHALLENGE", "ChallengeParameters": {"USERNAME": "u"}, "Session": "s2"}
        assert kwargs["Session"] in ("s2", "s3")
        if kwargs["ChallengeResponses"]["ANSWER"] != self.code:
            return {"ChallengeName": "CUSTOM_CHALLENGE", "ChallengeParameters": {"USERNAME": "u"}, "Session": "s3"}
        return {"AuthenticationResult": dict(AUTH)}

    def get_tokens_from_refresh_token(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("refresh")
        if self.refresh_error:
            raise ClientError({"Error": {"Code": self.refresh_error, "Message": "x"}}, "GetTokensFromRefreshToken")
        result = {"IdToken": "id", "AccessToken": "access", "ExpiresIn": 3600}
        if self.rotate:
            result["RefreshToken"] = "refresh-2"
        return {"AuthenticationResult": result}


@pytest.fixture
def cognito():
    fake = FakeCognito()

    async def _graphql_post(self, query, variables=None):
        await self._ensure_authenticated()
        if "listTransactions" in query:
            return {"listTransactions": {"items": [], "totalCount": 0}}
        return DRIVER

    with (
        patch.object(api.AthlonGroendusClient, "_cognito", lambda self, config: fake),
        patch.object(api.AthlonGroendusClient, "async_get_config", _async_config),
        patch.object(api.AthlonGroendusClient, "_graphql", _graphql_post),
        patch.object(api.WarrantLite, "get_auth_params", lambda self: {"USERNAME": "u", "SRP_A": "a"}),
        patch.object(api.WarrantLite, "process_challenge", lambda self, params: {"PASSWORD_CLAIM_SIGNATURE": "sig"}),
        patch("custom_components.athlon_groendus.coordinator.async_import_history", _noop_import),
    ):
        yield fake


async def _async_config(self):
    return api.PortalConfig()


async def _noop_import(*args, **kwargs):
    return {}


def _entry(**data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{DOMAIN}_CP-1",
        data={
            "email": "me@example.com",
            "password": "pw",
            "chargepoint_id": "CP-1",
            "portal_url": "https://thuisladen.powerd.nl/",
            "label": "powerd",
            **data,
        },
        options={"update_interval_seconds": 300, "max_pages": 1},
    )


async def test_user_flow_asks_for_code_and_stores_refresh_token(hass: HomeAssistant, cognito: FakeCognito) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "me@example.com", "password": "pw", "portal_url": "https://thuisladen.powerd.nl/", "label": ""},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mfa"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["step_id"] == "mfa"
    assert result["errors"] == {"base": "invalid_code"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": " 123456 "})
    assert result["step_id"] == "select_chargepoint"

    with patch("custom_components.athlon_groendus.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"chargepoint_id": "CP-1"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["refresh_token"] == "refresh-1"
    assert result["data"]["label"] == "powerd"


async def test_entry_without_refresh_token_asks_for_reauth_without_mailing_a_code(
    hass: HomeAssistant, cognito: FakeCognito
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert cognito.calls == []  # no password login, so no email
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [config_entries.SOURCE_REAUTH]

    # The user clicks through the reauth: one email, one code.
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id, {"password": ""})
    assert result["step_id"] == "mfa"
    result = await hass.config_entries.flow.async_configure(flow_id, {"code": "123456"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["refresh_token"] == "refresh-1"
    assert entry.data["password"] == "pw"
    assert entry.state is ConfigEntryState.LOADED


async def test_polling_uses_only_the_refresh_token(hass: HomeAssistant, cognito: FakeCognito) -> None:
    entry = _entry(refresh_token="refresh-1")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert cognito.calls == ["refresh"]


async def test_rotated_refresh_token_is_saved_without_reloading(hass: HomeAssistant, cognito: FakeCognito) -> None:
    cognito.rotate = True
    entry = _entry(refresh_token="refresh-1")
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_reload") as reload:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["refresh_token"] == "refresh-2"
    reload.assert_not_called()


async def test_rejected_refresh_token_starts_reauth(hass: HomeAssistant, cognito: FakeCognito) -> None:
    cognito.refresh_error = "NotAuthorizedException"
    entry = _entry(refresh_token="expired")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "initiate_auth" not in cognito.calls
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == [
        config_entries.SOURCE_REAUTH
    ]


async def test_network_error_on_refresh_retries_instead_of_reauth(hass: HomeAssistant, cognito: FakeCognito) -> None:
    cognito.refresh_error = "InternalErrorException"
    entry = _entry(refresh_token="refresh-1")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data["refresh_token"] == "refresh-1"
    assert hass.config_entries.flow.async_progress() == []
