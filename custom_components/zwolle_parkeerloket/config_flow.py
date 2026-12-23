"""Config and options flow for the Zwolle Parkeerloket integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import ApiError, CannotConnect, InvalidAuth
from .client import async_create_client
from .const import (
    CONF_MELDNUMMER,
    CONF_PINCODE,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_SCAN_INTERVAL_MINUTES,
    NAME,
)

_MELDNUMMER_SELECTOR = TextSelector(TextSelectorConfig(autocomplete="username"))
_PINCODE_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)


def _user_schema() -> vol.Schema:
    """Return the schema asking for both credentials."""
    return vol.Schema(
        {
            vol.Required(CONF_MELDNUMMER): _MELDNUMMER_SELECTOR,
            vol.Required(CONF_PINCODE): _PINCODE_SELECTOR,
        }
    )


def _pincode_schema() -> vol.Schema:
    """Return the schema asking only for the Pincode, since the Meldnummer is fixed."""
    return vol.Schema({vol.Required(CONF_PINCODE): _PINCODE_SELECTOR})


async def _async_validate_credentials(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> dict[str, str]:
    """Log in with the given credentials and translate failures into form errors."""
    client = async_create_client(hass, data)
    try:
        await client.async_login()
    except InvalidAuth:
        return {"base": "invalid_auth"}
    except CannotConnect:
        return {"base": "cannot_connect"}
    except ApiError:
        return {"base": "unknown"}
    return {}


class ZwolleParkeerloketConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow for a single parking account."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the credentials and verify them against the portal."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # A space pasted along with it would pass for a different account.
            user_input = {
                **user_input,
                CONF_MELDNUMMER: user_input[CONF_MELDNUMMER].strip(),
            }
            await self.async_set_unique_id(user_input[CONF_MELDNUMMER])
            self._abort_if_unique_id_configured()
            errors = await _async_validate_credentials(self.hass, user_input)
            if not errors:
                return self.async_create_entry(
                    title=f"{NAME} ({user_input[CONF_MELDNUMMER]})",
                    data=dict(user_input),
                )

        return self.async_show_form(
            step_id="user", data_schema=_user_schema(), errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start the reauthentication flow for an entry whose session was rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Pincode again after the portal rejected it."""
        return await self._async_step_pincode("reauth_confirm", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user enter a new Pincode at a moment of their own choosing.

        The Meldnummer is what identifies the account and its entities, so another
        Meldnummer is another entry rather than a change to this one.
        """
        return await self._async_step_pincode("reconfigure", user_input)

    async def _async_step_pincode(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Ask for the Pincode of an existing entry, verify it and store it."""
        entry = (
            self._get_reauth_entry()
            if self.source == SOURCE_REAUTH
            else self._get_reconfigure_entry()
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            updates = {CONF_PINCODE: user_input[CONF_PINCODE]}
            errors = await _async_validate_credentials(
                self.hass, {**entry.data, **updates}
            )
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=updates)

        return self.async_show_form(
            step_id=step_id,
            data_schema=_pincode_schema(),
            errors=errors,
            description_placeholders={"meldnummer": entry.data[CONF_MELDNUMMER]},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        """Return the options flow, which only configures the polling interval."""
        return ZwolleParkeerloketOptionsFlow()


class ZwolleParkeerloketOptionsFlow(OptionsFlowWithReload):
    """Handle the polling interval option, which a reload puts into effect."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how often the portal should be polled."""
        if user_input is not None:
            # The number selector yields a float; whole minutes are what we store.
            return self.async_create_entry(
                title="",
                data={CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])},
            )

        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL_MINUTES,
                            max=MAX_SCAN_INTERVAL_MINUTES,
                            step=1,
                            unit_of_measurement="min",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
        )
