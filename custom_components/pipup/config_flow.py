"""Config flow for PiPup: manual entry, zeroconf discovery, reconfigure and reauthentication."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    PipupAuthError,
    PipupClient,
    PipupError,
    PipupForbiddenError,
    PipupRateLimitedError,
)
from .const import DEFAULT_PORT, DOMAIN

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _token(user_input: Mapping[str, Any]) -> str | None:
    """The token the user entered; an empty field means no token."""
    return (user_input.get(CONF_TOKEN) or "").strip() or None


def _is_address_id(unique_id: str | None) -> bool:
    """Whether an entry's unique id is the host:port fallback of an app that reported no id."""
    return unique_id is None or ":" in unique_id


class PipupConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for PiPup."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise discovery state."""
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._name: str | None = None

    def _entry_at(self, host: str, port: int) -> ConfigEntry | None:
        """Return an already-configured entry for this address, if there is one.

        Fallback for when the device id we were given does not match any entry. A reinstalled
        app can report an id we have never seen (older builds kept it only in SharedPreferences,
        which an uninstall wipes; it also legitimately changes on a factory reset or a switch
        between differently-signed builds). Without this, that TV looks like a brand-new device
        and gets a second config entry — duplicate device, duplicate entities, dead automations.

        Matching on address is only consulted after the id lookup misses, so two TVs cannot be
        conflated while both are advertising ids we know.
        """
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get(CONF_HOST) == host and entry.data.get(CONF_PORT) == port:
                return entry
        return None

    def _adopt_existing(
        self, device_id: str | None, host: str, port: int
    ) -> ConfigFlowResult | None:
        """Re-point an existing entry at a TV whose id changed, instead of duplicating it.

        Returns an abort result when the TV was adopted, or None when it is genuinely new.
        """
        entry = self._entry_at(host, port)
        if entry is None:
            return None

        if device_id and entry.unique_id != device_id:
            # Same address, new identity: adopt it so the device, its entities and every
            # automation referencing them survive the app reinstall.
            self.hass.config_entries.async_update_entry(entry, unique_id=device_id)

        return self.async_abort(reason="already_configured")

    async def _async_validate(
        self, host: str, port: int, token: str | None
    ) -> tuple[dict[str, Any], str | None]:
        """Read /status and check the token; returns the status and an error key, if any.

        /status needs no token, so the token is checked separately with a request that does. It is
        checked whenever one was entered or the TV asks for one, so a TV with authentication on is
        not added without a working token.
        """
        client = PipupClient(async_get_clientsession(self.hass), host, port, token)
        try:
            status = await client.async_status()
            if token or status.get("authEnabled"):
                await client.async_check_token()
        except PipupAuthError:
            return {}, "invalid_auth"
        except PipupForbiddenError as err:
            # Without a token the app accepts only an IP address or a local name in Host, against
            # DNS rebinding; any other refusal is its allowed-IP list.
            return {}, "host_refused" if "host header" in str(err).lower() else "forbidden"
        except PipupRateLimitedError:
            return {}, "rate_limited"
        except PipupError:
            return {}, "cannot_connect"
        return status, None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input[CONF_PORT]
            token = _token(user_input)
            status, error = await self._async_validate(host, port, token)
            if error:
                errors["base"] = error
            else:
                # Prefer the device's stable id; fall back to host:port.
                device_id = status.get("id")
                await self.async_set_unique_id(device_id or f"{host}:{port}")
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: host, CONF_PORT: port}
                )
                if adopted := self._adopt_existing(device_id, host, port):
                    return adopted
                return self.async_create_entry(
                    title=f"PiPup ({host})",
                    data={CONF_HOST: host, CONF_PORT: port, CONF_TOKEN: token},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=self._host or ""): str,
                vol.Required(CONF_PORT, default=self._port): int,
                vol.Optional(CONF_TOKEN): TOKEN_SELECTOR,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a TV discovered over mDNS (``_pipup._tcp``)."""
        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT
        properties = discovery_info.properties

        # The app advertises a stable id and a friendly name as TXT records.
        device_id = properties.get("id")
        await self.async_set_unique_id(device_id or f"{host}:{port}")
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        # An app reinstall can re-announce the same TV under a new id. Adopt the existing entry
        # rather than offering it to the user as a newly discovered device.
        if adopted := self._adopt_existing(device_id, host, port):
            return adopted

        self._host = host
        self._port = port
        self._name = properties.get("name") or host
        self.context["title_placeholders"] = {"name": f"PiPup {self._name}"}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a discovered TV (and optionally supply a token)."""
        assert self._host is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            token = _token(user_input)
            _, error = await self._async_validate(self._host, self._port, token)
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=f"PiPup {self._name}",
                    data={
                        CONF_HOST: self._host,
                        CONF_PORT: self._port,
                        CONF_TOKEN: token,
                    },
                )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_TOKEN): TOKEN_SELECTOR}),
            description_placeholders={"host": self._host},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address, port or token of a configured TV, keeping its device and entities.

        An empty token field removes the token. The address must still lead to the same TV: a
        different one is refused (wrong_device), so its entities cannot end up pointing elsewhere.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input[CONF_PORT]
            token = _token(user_input)
            status, error = await self._async_validate(host, port, token)
            if error:
                errors["base"] = error
            else:
                device_id = status.get("id")
                if _is_address_id(entry.unique_id):
                    # Set up from an app that reported no id: its address was its identity.
                    unique_id = device_id or f"{host}:{port}"
                    if unique_id != entry.unique_id and any(
                        other.unique_id == unique_id
                        for other in self._async_current_entries(include_ignore=False)
                        if other.entry_id != entry.entry_id
                    ):
                        return self.async_abort(reason="already_configured")
                else:
                    unique_id = entry.unique_id
                    if device_id and device_id != unique_id:
                        return self.async_abort(reason="wrong_device")
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=unique_id,
                    data_updates={CONF_HOST: host, CONF_PORT: port, CONF_TOKEN: token},
                )

        values = user_input or entry.data
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=values.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=values.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Optional(
                    CONF_TOKEN,
                    description={"suggested_value": values.get(CONF_TOKEN) or ""},
                ): TOKEN_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The TV refused the token (or asks for one now): ask for the current one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the TV's token and check it."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = _token(user_input)
            _, error = await self._async_validate(
                entry.data[CONF_HOST], entry.data[CONF_PORT], token
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_TOKEN: token}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_TOKEN): TOKEN_SELECTOR}),
            description_placeholders={
                "name": entry.title,
                "host": f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}",
            },
            errors=errors,
        )
