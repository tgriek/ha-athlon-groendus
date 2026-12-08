from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    AthlonGroendusAuthError,
    AthlonGroendusClient,
    AthlonGroendusInvalidCode,
    AthlonGroendusLabelError,
    AthlonGroendusMfaRequired,
    AthlonGroendusReauthRequired,
)
from .const import (
    CONF_CHARGEPOINT_ID,
    CONF_CODE,
    CONF_EMAIL,
    CONF_LABEL,
    CONF_MAX_PAGES,
    CONF_PASSWORD,
    CONF_PORTAL_URL,
    CONF_REFRESH_TOKEN,
    CONF_UPDATE_INTERVAL,
    DEFAULT_LABEL,
    DEFAULT_MAX_PAGES,
    DEFAULT_PORTAL_URL,
    DEFAULT_UPDATE_INTERVAL_SECONDS,
    DOMAIN,
    derive_label,
)


def _normalize_portal_url(portal_url: str) -> str:
    portal_url = (portal_url or DEFAULT_PORTAL_URL).strip()
    if not portal_url.startswith(("http://", "https://")):
        portal_url = f"https://{portal_url}"
    return portal_url if portal_url.endswith("/") else f"{portal_url}/"


def _login_error(err: Exception) -> str:
    if isinstance(err, AthlonGroendusLabelError):
        return "wrong_label"
    if isinstance(err, AthlonGroendusAuthError):
        return "auth"
    return "unknown"


class AthlonGroendusConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        # The client holds the Cognito session of a login that waits for the
        # emailed code, so it has to live across the flow's steps.
        self._client: AthlonGroendusClient | None = None
        self._email = ""
        self._password = ""
        self._portal_url = DEFAULT_PORTAL_URL
        self._label = DEFAULT_LABEL
        self._driver: dict[str, Any] = {}

    def _new_client(self) -> AthlonGroendusClient:
        return AthlonGroendusClient(
            async_get_clientsession(self.hass),
            email=self._email,
            password=self._password,
            portal_url=self._portal_url,
            label=self._label,
        )

    async def _async_start_login(self, step_id: str, schema: vol.Schema) -> FlowResult:
        """Run the password step; continue to the code step or straight on."""
        self._client = self._new_client()
        try:
            await self._client.async_login()
        except AthlonGroendusMfaRequired:
            return await self.async_step_mfa()
        except Exception as err:  # noqa: BLE001
            return self.async_show_form(
                step_id=step_id, data_schema=schema, errors={"base": _login_error(err)}
            )
        return await self._async_logged_in()

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(CONF_PORTAL_URL, default=DEFAULT_PORTAL_URL): str,
                vol.Optional(CONF_LABEL, default=""): str,
            }
        )
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=schema)

        self._email = user_input[CONF_EMAIL]
        self._password = user_input[CONF_PASSWORD]
        self._portal_url = _normalize_portal_url(user_input.get(CONF_PORTAL_URL, DEFAULT_PORTAL_URL))
        # An empty label means "figure it out from the portal URL", the same
        # way the portal frontend does.
        self._label = (user_input.get(CONF_LABEL) or "").strip() or derive_label(self._portal_url)
        return await self._async_start_login("user", schema)

    async def async_step_mfa(self, user_input: dict | None = None) -> FlowResult:
        """Ask for the one-time code the portal mailed."""
        errors: dict[str, str] = {}
        if user_input is not None and self._client is not None:
            try:
                await self._client.async_submit_mfa_code(user_input[CONF_CODE])
            except AthlonGroendusInvalidCode:
                errors["base"] = "invalid_code"
            except AthlonGroendusAuthError:
                # Session expired or too many attempts: the login must restart.
                return self.async_abort(reason="code_expired")
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                return await self._async_logged_in()

        return self.async_show_form(
            step_id="mfa",
            data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
            errors=errors,
            description_placeholders={"email": self._email},
        )

    async def _async_logged_in(self) -> FlowResult:
        assert self._client is not None
        refresh_token = self._client.refresh_token

        if self.source == config_entries.SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates={CONF_PASSWORD: self._password, CONF_REFRESH_TOKEN: refresh_token},
            )

        try:
            self._driver = await self._client.get_driver_and_chargepoints()
        except Exception:  # noqa: BLE001
            return self.async_abort(reason="unknown")
        if not self._driver.get("chargepoints"):
            return self.async_abort(reason="no_chargepoints")
        return await self.async_step_select_chargepoint()

    async def async_step_select_chargepoint(self, user_input: dict | None = None) -> FlowResult:
        chargepoints = self._driver.get("chargepoints") or []
        options = {cp.get("chargepointId"): cp.get("chargepointId") for cp in chargepoints if cp.get("chargepointId")}

        if user_input is not None:
            cp_id = user_input[CONF_CHARGEPOINT_ID]
            await self.async_set_unique_id(f"{DOMAIN}_{cp_id}")
            self._abort_if_unique_id_configured()

            assert self._client is not None
            return self.async_create_entry(
                title=f"Athlon Groendus ({cp_id})",
                data={
                    CONF_EMAIL: self._email,
                    CONF_PASSWORD: self._password,
                    CONF_CHARGEPOINT_ID: cp_id,
                    CONF_PORTAL_URL: self._portal_url,
                    CONF_LABEL: self._label,
                    CONF_REFRESH_TOKEN: self._client.refresh_token,
                },
                options={
                    CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL_SECONDS,
                    CONF_MAX_PAGES: DEFAULT_MAX_PAGES,
                },
            )

        schema = vol.Schema({vol.Required(CONF_CHARGEPOINT_ID): vol.In(options)})
        return self.async_show_form(step_id="select_chargepoint", data_schema=schema)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """The refresh token expired or is missing: log in once more."""
        entry = self._get_reauth_entry()
        self._email = entry_data[CONF_EMAIL]
        self._password = entry_data[CONF_PASSWORD]
        self._portal_url = _normalize_portal_url(
            entry.options.get(CONF_PORTAL_URL) or entry_data.get(CONF_PORTAL_URL) or DEFAULT_PORTAL_URL
        )
        self._label = (
            entry.options.get(CONF_LABEL) or entry_data.get(CONF_LABEL) or derive_label(self._portal_url)
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict | None = None) -> FlowResult:
        # Submitting this form mails a code, so it only runs on a click.
        schema = vol.Schema({vol.Optional(CONF_PASSWORD, default=""): str})
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=schema,
                description_placeholders={"email": self._email},
            )
        if user_input.get(CONF_PASSWORD):
            self._password = user_input[CONF_PASSWORD]
        return await self._async_start_login("reauth_confirm", schema)

    @staticmethod
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return AthlonGroendusOptionsFlow(config_entry)


class AthlonGroendusOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    def _current(self, key: str, default):
        """Options win over the values stored when the entry was created."""
        value = self._entry.options.get(key, self._entry.data.get(key, default))
        return default if value in (None, "") else value

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            portal_url = _normalize_portal_url(user_input.get(CONF_PORTAL_URL, DEFAULT_PORTAL_URL))
            label = (user_input.get(CONF_LABEL) or "").strip() or derive_label(portal_url)

            # Validate with the stored refresh token: a password login would
            # mail a code on every save.
            client = AthlonGroendusClient(
                async_get_clientsession(self.hass),
                email=self._entry.data[CONF_EMAIL],
                password=self._entry.data[CONF_PASSWORD],
                portal_url=portal_url,
                label=label,
                refresh_token=self._entry.data.get(CONF_REFRESH_TOKEN),
            )
            try:
                await client.get_driver_and_chargepoints()
            except AthlonGroendusReauthRequired:
                errors["base"] = "reauth"
            except AthlonGroendusLabelError:
                errors["base"] = "wrong_label"
            except AthlonGroendusAuthError:
                errors["base"] = "auth"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title="",
                    data={
                        **user_input,
                        CONF_PORTAL_URL: portal_url,
                        CONF_LABEL: label,
                    },
                )

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=self._current(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_SECONDS),
                ): vol.Coerce(int),
                vol.Optional(
                    CONF_MAX_PAGES,
                    default=self._current(CONF_MAX_PAGES, DEFAULT_MAX_PAGES),
                ): vol.Coerce(int),
                vol.Required(
                    CONF_PORTAL_URL,
                    default=self._current(CONF_PORTAL_URL, DEFAULT_PORTAL_URL),
                ): str,
                vol.Optional(
                    CONF_LABEL,
                    default=self._current(CONF_LABEL, derive_label(DEFAULT_PORTAL_URL)),
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
