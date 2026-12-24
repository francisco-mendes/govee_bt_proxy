"""Decisions the Home Assistant entities make, kept free of Home Assistant so they can be tested directly.

Nothing here talks to a lamp. It maps what the library reports (LampState, ModeState) onto what the light shows,
chooses which scene a speed change replays, and says which zone a command leaves behind.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from .core.frames import ColorMode, ModeState, SceneMode
from .core.looks import Look
from .core.programs import LampState
from .core.scenes import Scene
from .core.values import KELVIN_MAX, KELVIN_MIN, Kelvin, Percent, Rgb, SceneCode, SpeedLevel, ZoneState

HA_BRIGHTNESS_MAX = 255

WholeLampCommand = Literal["brightness", "color", "temperature", "scene"]


@dataclass(frozen=True)
class SceneIndex:
    """The scenes the light offers as effects: every library scene with a known sender.

    `by_name` keeps the library order. A label shared by several scenes is disambiguated with its category, then
    with its code, so every effect name is unique and the same for the same library on every start.
    """

    by_name: dict[str, Scene]
    names_by_code: dict[SceneCode, str]

    def scene_for(self, mode: ModeState) -> Scene | None:
        """The effect scene the lamp is playing, or None for a color mode or a code the library does not know."""
        if not isinstance(mode, SceneMode):
            return None
        name = self.names_by_code.get(mode.code)
        return None if name is None else self.by_name[name]


def build_scene_index(library: Sequence[Scene]) -> SceneIndex:
    senders = [scene for scene in library if scene.has_sender]
    labels = [" ".join(scene.label.split()) for scene in senders]
    label_counts = Counter(labels)
    by_name: dict[str, Scene] = {}
    names_by_code: dict[SceneCode, str] = {}
    for scene, label in zip(senders, labels):
        name = label
        if label_counts[label] > 1:
            name = f"{label} ({scene.category}, {scene.code.value:04X})"
        if name in by_name:
            raise ValueError(f"two scenes share the effect name {name!r}")
        by_name[name] = scene
        names_by_code[scene.code] = name
    return SceneIndex(by_name, names_by_code)


def speed_replay_scene(state: LampState, index: SceneIndex) -> Scene | None:
    """The scene a speed change replays: the scene the lamp is playing, when its speed is adjustable.

    None means the speed change sends nothing: the lamp is off (a replay would turn it on), its mode is unknown, it is
    in a color mode, plays an unknown scene, or plays a scene without speed.
    """
    if not state.power or state.mode is None:
        return None
    scene = index.scene_for(state.mode)
    if scene is None or not scene.speed_usable:
        return None
    return scene


def scene_speed(scene: Scene, speed: SpeedLevel) -> SpeedLevel | None:
    """The speed an effect starts with: the speed select's value when the scene has speed, else None."""
    return speed if scene.speed_usable else None


@dataclass(frozen=True)
class LightView:
    """What the light entity shows. `kelvin` is set only in temperature mode; `effect` only in scene mode."""

    on: bool
    brightness: int  # Home Assistant scale, 0..255
    rgb: Rgb | None  # the last color sent: the lamp does not report its color; None until a color is sent
    kelvin: int | None
    effect: str | None


INITIAL_LIGHT = LightView(on=False, brightness=HA_BRIGHTNESS_MAX, rgb=None, kelvin=None, effect=None)


def light_view_from(state: LampState, previous: LightView, index: SceneIndex) -> LightView:
    """The light as the lamp reports it. A color mode (kelvin 0 or no temperature) keeps the last RGB sent. A reply
    without a mode (`state.mode` is None) keeps the previous kelvin and effect too."""
    kelvin: int | None = previous.kelvin
    effect: str | None = previous.effect
    mode = state.mode
    if isinstance(mode, ColorMode):
        kelvin = None if mode.kelvin is None else mode.kelvin.value
        effect = None
    elif mode is not None:
        scene = index.scene_for(mode)
        kelvin = None
        effect = None if scene is None else index.names_by_code[scene.code]
    return LightView(
        on=state.power,
        brightness=ha_brightness(state.brightness),
        rgb=previous.rgb,
        kelvin=kelvin,
        effect=effect,
    )


def ha_brightness(percent: Percent) -> int:
    return round(percent.value * HA_BRIGHTNESS_MAX / 100)


def percent_from_ha(brightness: int) -> Percent:
    """Home Assistant's 0..255 mapped to the lamp's 0..100. Zero stays zero; any level above zero stays above zero."""
    if brightness <= 0:
        return Percent(0)
    return Percent(max(1, min(100, round(brightness * 100 / HA_BRIGHTNESS_MAX))))


def kelvin_from_ha(kelvin: int) -> Kelvin:
    return Kelvin(max(KELVIN_MIN, min(KELVIN_MAX, kelvin)))


@dataclass(frozen=True)
class Actual:
    """What the lamp really does while that differs from the light shown: during a fade, after one was cut short, and
    after a fade to off, which leaves the lamp dimmed."""

    lit: bool
    look: Look


def look_of(light: LightView) -> Look:
    mode = light.rgb if light.kelvin is None else kelvin_from_ha(light.kelvin)
    return Look(percent_from_ha(light.brightness), None if light.effect is not None else mode)


def light_showing(look: Look, previous: LightView) -> LightView:
    """The light, on, with this look. An unknown mode keeps the previous kelvin and effect."""
    light = replace(previous, on=True, brightness=ha_brightness(look.brightness))
    if isinstance(look.mode, Kelvin):
        return replace(light, kelvin=look.mode.value, effect=None)
    if look.mode is not None:
        return replace(light, rgb=look.mode, kelvin=None, effect=None)
    return light


# Zone rule, observed on hardware (PROTOCOL.md "Zones"): color and brightness leave the zones alone, a scene lights
# both, and a temperature keeps both and center only but turns ring only into center only. The select follows these
# values; no zone frame is sent.
def zone_after(command: WholeLampCommand, zone: ZoneState | None) -> ZoneState | None:
    if command == "scene":
        return ZoneState(center=True, ring=True)
    if command == "temperature" and zone == ZoneState(center=False, ring=True):
        return ZoneState(center=True, ring=False)
    return zone
