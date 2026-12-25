"""Two selects per lamp: the zone the lamp lights, and the speed scenes play at.

The zone cannot be read back from the lamp, so the zone select shows the last value set (restored after a restart).
Every zone option lights the lamp, so setting one also turns the light on.
The speed select holds the speed the next effect starts with. When the lamp is on and plays a scene with speed, a new
speed also replays that scene at it; otherwise nothing is sent.

Both selects restore their option from extra data rather than from the state: while the lamp is unreachable the state
is "unavailable", and the option must survive that.
"""

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from .core.values import SpeedLevel, ZoneState
from .entity import LampEntity
from .lamp import Lamp

ZONE_OPTIONS: dict[str, ZoneState] = {
    "center": ZoneState(center=True, ring=False),
    "ring": ZoneState(center=False, ring=True),
    "both": ZoneState(center=True, ring=True),
}
SPEED_OPTIONS: dict[str, SpeedLevel] = {
    "slow": SpeedLevel.SLOW,
    "medium": SpeedLevel.MEDIUM,
    "fast": SpeedLevel.FAST,
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    lamp = entry.runtime_data
    async_add_entities([ZoneSelect(lamp), SpeedSelect(lamp)])


class ZoneSelect(LampEntity, SelectEntity, RestoreEntity):
    _attr_translation_key = "zone"
    _attr_options = list(ZONE_OPTIONS)

    def __init__(self, lamp: Lamp) -> None:
        super().__init__(lamp, "zone")

    @property
    def current_option(self) -> str | None:
        for option, zone in ZONE_OPTIONS.items():
            if zone == self._lamp.zone:
                return option
        return None

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        return RestoredExtraData({"option": self.current_option})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        option = None if last is None else last.as_dict().get("option")
        if option in ZONE_OPTIONS:
            self._lamp.set_zone(ZONE_OPTIONS[option])

    async def async_select_option(self, option: str) -> None:
        """Set the zone. The zone program powers the lamp on, so the light shows on as well."""
        await self._lamp.light_zone(ZONE_OPTIONS[option])


class SpeedSelect(LampEntity, SelectEntity, RestoreEntity):
    _attr_translation_key = "speed"
    _attr_options = list(SPEED_OPTIONS)

    def __init__(self, lamp: Lamp) -> None:
        super().__init__(lamp, "speed")

    @property
    def current_option(self) -> str:
        return next(option for option, candidate in SPEED_OPTIONS.items() if candidate is self._lamp.speed)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        return RestoredExtraData({"option": self.current_option})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        option = None if last is None else last.as_dict().get("option")
        if option in SPEED_OPTIONS:
            self._lamp.set_speed(SPEED_OPTIONS[option])

    async def async_select_option(self, option: str) -> None:
        """Keep the new speed, and replay the playing scene at it when the lamp is on and the scene has speed."""
        lamp = self._lamp
        lamp.set_speed(SPEED_OPTIONS[option])
        await lamp.poll()
        # The light shows where the newest command takes the lamp, also one that came during the poll. No await may come
        # between this look at it and the replay, or the replay could undo a turn-off.
        light = lamp.light
        if light.on and light.effect is not None and lamp.hub.scenes.by_name[light.effect].speed_usable:
            await lamp.turn_on(effect=light.effect)
