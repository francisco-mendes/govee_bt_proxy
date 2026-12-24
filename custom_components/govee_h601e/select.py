"""Two selects per lamp: the zone the lamp lights, and the speed scenes play at.

The zone cannot be read back from the lamp, so the zone select shows the last value set (restored after a restart).
Every zone option lights the lamp, so setting one also turns the light on.
The speed select holds the speed the next effect starts with. When the lamp is on and plays a scene with speed, a new
speed also replays that scene at it; otherwise nothing is sent.

Both selects restore their option from extra data rather than from the state: while the lamp is unreachable the state
is "unavailable", and the option must survive that.
"""

from dataclasses import replace

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from .core.programs import scene_program, zone_program
from .core.values import SpeedLevel, ZoneState
from .entity import LampEntity
from .lamp import Lamp
from .logic import speed_replay_scene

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
        zone = ZONE_OPTIONS[option]
        await self._lamp.send(zone_program(zone))
        self._lamp.set_zone(zone)
        self._lamp.set_light(replace(self._lamp.light, on=True))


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
        level = SPEED_OPTIONS[option]
        lamp = self._lamp
        if lamp.fading:  # a read would wait the fade out; the light knows what plays
            effect = lamp.light.effect if lamp.light.on else None
            scene = None if effect is None else lamp.hub.scenes.by_name[effect]
            if scene is not None and not scene.speed_usable:
                scene = None
        else:
            scene = speed_replay_scene(await lamp.refresh(), lamp.hub.scenes)
        if scene is not None:
            await self._lamp.send(scene_program(scene, level), "scene")
        self._lamp.set_speed(level)
