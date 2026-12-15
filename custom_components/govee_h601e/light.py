"""The lamp as one light: power, brightness, RGB, color temperature, and scenes as effects."""

from dataclasses import replace
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .core.frames import rounded_kelvin
from .core.programs import brightness_program, color_program, power_program, scene_program, temperature_program
from .core.scenes import Scene
from .core.values import KELVIN_MAX, KELVIN_MIN, Rgb
from .entity import LampEntity
from .lamp import Lamp
from .logic import ha_brightness, percent_from_ha, kelvin_from_ha, scene_speed


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([GoveeLight(entry.runtime_data)])


class GoveeLight(LampEntity, LightEntity):
    _attr_name = None
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.RGB}
    _attr_supported_features = LightEntityFeature.EFFECT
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

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Check the effect, power on, apply the requested mode, then brightness. Each step updates the light on
        success, and an unknown effect is refused before the lamp is touched."""
        lamp = self._lamp
        effect: str | None = kwargs.get(ATTR_EFFECT)
        scene = None if effect is None else _scene_named(lamp, effect)
        await lamp.send(power_program(True))
        lamp.set_light(replace(lamp.light, on=True))

        if scene is not None:
            await lamp.send(scene_program(scene, scene_speed(scene, lamp.speed)), "scene")
            lamp.set_light(replace(lamp.light, effect=effect, kelvin=None))
        elif (rgb := kwargs.get(ATTR_RGB_COLOR)) is not None:
            color = Rgb(*rgb)
            await lamp.send(color_program(color), "color")
            lamp.set_light(replace(lamp.light, rgb=color, kelvin=None, effect=None))
        elif (kelvin := kwargs.get(ATTR_COLOR_TEMP_KELVIN)) is not None:
            value = rounded_kelvin(kelvin_from_ha(kelvin))
            await lamp.send(temperature_program(value), "temperature")
            lamp.set_light(replace(lamp.light, kelvin=value.value, effect=None))

        if (brightness := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            percent = percent_from_ha(brightness)
            await lamp.send(brightness_program(percent), "brightness")
            lamp.set_light(replace(lamp.light, brightness=ha_brightness(percent)))

    async def async_turn_off(self, **_kwargs: Any) -> None:
        await self._lamp.send(power_program(False))
        self._lamp.set_light(replace(self._lamp.light, on=False))


def _scene_named(lamp: Lamp, effect: str) -> Scene:
    """The scene behind an effect name. Names that are not in the effect list raise before any frame is sent."""
    scene = lamp.hub.scenes.by_name.get(effect)
    if scene is None:
        raise ServiceValidationError(f"Unknown effect: {effect}")
    return scene
