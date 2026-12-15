"""Config flow: a lamp is found by its Bluetooth advertisement, or picked from the lamps currently in range."""

from typing import Any

import probatio
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS

from .const import DOMAIN, LOCAL_NAME_PREFIX


class GoveeH601EConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        """An advertisement matched the manifest's local_name pattern: ask the user to confirm the lamp."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._create_entry()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._name or self._address or ""},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick one of the lamps in range that is not configured yet."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()  # set up since the form was shown
            name = {info.address: info.name for info in self._unconfigured_lamps()}.get(address)
            if name is None:  # the lamp left range since the form was shown
                return self.async_abort(reason="lamp_not_found")
            self._address = address
            self._name = name
            return await self._create_entry()

        lamps = {info.address: f"{info.name} ({info.address})" for info in self._unconfigured_lamps()}
        if not lamps:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema({probatio.Required(CONF_ADDRESS): probatio.In(lamps)}),
        )

    def _unconfigured_lamps(self) -> list[BluetoothServiceInfoBleak]:
        configured = self._async_current_ids(include_ignore=False)
        return [
            info
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if info.name.startswith(LOCAL_NAME_PREFIX) and info.address not in configured
        ]

    async def _create_entry(self) -> ConfigFlowResult:
        assert self._address is not None and self._name is not None
        await self.async_set_unique_id(self._address, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=self._name, data={CONF_ADDRESS: self._address})
