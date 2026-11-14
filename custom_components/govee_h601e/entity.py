"""The base every entity of a lamp shares: one device per lamp, availability from the lamp, redraw on change."""

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, MANUFACTURER, MODEL
from .lamp import Lamp


class LampEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, lamp: Lamp, key: str) -> None:
        self._lamp = lamp
        self._attr_unique_id = f"{lamp.address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, lamp.address)},
            connections={(CONNECTION_BLUETOOTH, lamp.address)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=lamp.name,
        )

    @property
    def available(self) -> bool:
        return self._lamp.available

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._lamp.add_listener(self.async_write_ha_state))
