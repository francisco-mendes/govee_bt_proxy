"""The lamp as one light: power, brightness, RGB, color temperature, and scenes as effects."""

from dataclasses import replace
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from .core.looks import Mode
from .core.programs import scene_program
from .core.scenes import Scene
from .core.values import KELVIN_MAX, KELVIN_MIN, Rgb
from .entity import LampEntity
from .lamp import Lamp
from .logic import kelvin_from_ha, percent_from_ha, scene_speed


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([GoveeLight(entry.runtime_data)])


class GoveeLight(LampEntity, LightEntity, RestoreEntity):
    _attr_name = None
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.RGB}
    _attr_supported_features = LightEntityFeature.EFFECT | LightEntityFeature.TRANSITION
    _attr_min_color_temp_kelvin = KELVIN_MIN
    _attr_max_color_temp_kelvin = KELVIN_MAX

    def __init__(self, lamp: Lamp) -> None:
        super().__init__(lamp, "light")
        self._attr_effect_list = list(lamp.hub.scenes.by_name)

    @property
    def is_on(self) -> bool:
        return self._lamp.light.on

    @property
    def brightness(self) -> int:
        return self._lamp.light.brightness

    @property
    def color_mode(self) -> ColorMode:
        return ColorMode.COLOR_TEMP if self._lamp.light.kelvin is not None else ColorMode.RGB

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        rgb = self._lamp.light.rgb
        return None if rgb is None else (rgb.r, rgb.g, rgb.b)

    @property
    def color_temp_kelvin(self) -> int | None:
        return self._lamp.light.kelvin

    @property
    def effect(self) -> str | None:
        return self._lamp.light.effect

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        return RestoredExtraData({"dimmed": self._lamp.dimmed})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        dimmed = None if last is None else last.as_dict().get("dimmed")
        if dimmed is not None:
            self._lamp.restore_dimmed(**dimmed)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Send everything the call names at once. An effect is played first, and an unknown one is refused before the
        lamp is touched."""
        lamp = self._lamp
        level: int | None = kwargs.get(ATTR_BRIGHTNESS)
        brightness = None if level is None else percent_from_ha(level)
        transition: float = kwargs.get(ATTR_TRANSITION, 0)
        mode: Mode | None = None

        if (effect := kwargs.get(ATTR_EFFECT)) is not None:
            scene = _scene_named(lamp, effect)
            await lamp.send(scene_program(scene, scene_speed(scene, lamp.speed)), "scene")
            lamp.set_light(replace(lamp.light, on=True, effect=effect, kelvin=None))
            if brightness is None:
                return
        elif (rgb := kwargs.get(ATTR_RGB_COLOR)) is not None:
            mode = Rgb(*rgb)
        elif (kelvin := kwargs.get(ATTR_COLOR_TEMP_KELVIN)) is not None:
            mode = kelvin_from_ha(kelvin)
        await lamp.turn_on(brightness=brightness, mode=mode, transition=transition)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._lamp.turn_off(transition=kwargs.get(ATTR_TRANSITION, 0))


def _scene_named(lamp: Lamp, effect: str) -> Scene:
    """The scene behind an effect name. Names that are not in the effect list raise before any frame is sent."""
    scene = lamp.hub.scenes.by_name.get(effect)
    if scene is None:
        raise ServiceValidationError(f"Unknown effect: {effect}")
    return scene
