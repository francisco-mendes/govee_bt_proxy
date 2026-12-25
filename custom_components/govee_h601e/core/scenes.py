"""Scene library model, loading, and scene -> frame lists.

The bundled library is package data (govee_h601e/data/scenes.json). Parsing turns its text into Scene values
and is the only load step; everything after that is pure. A scene is sent as a 0xA3 upload followed by a select
frame. A V5 scene's upload is its blob unchanged. An RGBIC scene's upload is the RGBIC header byte followed by its
blob. A type-5 scene with layout 0x50 uploads byte 0x58 followed by its blob without the layout byte.
"""

import base64
import difflib
import enum
import functools
import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from typing import Any

from .errors import SceneError
from .frames import scene_select
from .protocol import multi_packets
from .speed import (
    DIY_BLOCK_COUNT,
    LEVEL_COUNT,
    DiySpeedConfig,
    Levels,
    PageSpeed,
    SpeedConfig,
    apply_speed_diy,
    apply_speed_rgbic,
    apply_speed_v5,
)
from .values import SceneCode, SpeedLevel, in_range

BUNDLED_LIBRARY_NAME = "scenes.json"
RGBIC_HEADER = 0x02
DIY_COMMAND = 0x58  # replaces the layout byte in the upload (app: MultiDiyFixedDeviceController); seen working on all nine


class SceneType(enum.Enum):
    RGBIC = 2
    DIY_BLOB = 5
    V5 = 6


@dataclass(frozen=True)
class Scene:
    label: str
    category: str
    code: SceneCode
    scene_type: SceneType
    blob: bytes
    speed: SpeedConfig | DiySpeedConfig | None  # None when the library does not offer speed for this scene

    @property
    def layout(self) -> int:
        """The blob's first byte, which selects its internal layout."""
        return self.blob[0]

    @property
    def speed_usable(self) -> bool:
        """Whether the library offers speed for this scene."""
        return self.speed is not None


@dataclass(frozen=True)
class SceneFrames:
    """Everything a scene sends: the upload packets in order, then the select frame."""

    packets: tuple[bytes, ...]
    select: bytes


def scene_blob(scene: Scene, speed: SpeedLevel | None = None) -> bytes:
    """The scene's blob, with `speed` applied when given. Raises SceneError when the scene cannot take speed."""
    if speed is None:
        return scene.blob
    config = scene.speed
    if config is None:
        raise SceneError(f"scene {scene.label!r} does not support speed")
    if isinstance(config, DiySpeedConfig):
        return apply_speed_diy(scene.blob, config, speed)
    if scene.scene_type is SceneType.RGBIC:
        return apply_speed_rgbic(scene.blob, config, speed)
    return apply_speed_v5(scene.blob, config, speed)


def _upload_bytes(scene: Scene, speed: SpeedLevel | None) -> bytes:
    """The bytes a scene uploads, with `speed` applied when given."""
    blob = scene_blob(scene, speed)
    if scene.scene_type is SceneType.RGBIC:
        return bytes((RGBIC_HEADER,)) + blob
    if scene.scene_type is SceneType.DIY_BLOB:
        return bytes((DIY_COMMAND,)) + blob[1:]
    return blob


def scene_frames(scene: Scene, speed: SpeedLevel | None = None) -> SceneFrames:
    """The upload and select frames for `scene`, with `speed` applied when given."""
    return SceneFrames(
        packets=tuple(multi_packets(_upload_bytes(scene, speed))),
        select=scene_select(scene.code),
    )


def _levels(values: Any) -> Levels:
    if not isinstance(values, list) or len(values) != LEVEL_COUNT:
        raise ValueError(f"expected {LEVEL_COUNT} speed values, got {values!r}")
    for value in values:
        in_range("speed value", value, 0, 255)
    return (values[0], values[1], values[2])


def _optional_levels(values: Any) -> Levels | None:
    """Levels of a page field, or None when the config leaves the field out or empty."""
    return None if values is None or values == [] else _levels(values)


def _parse_diy_speed(config_text: str) -> DiySpeedConfig | None:
    """The speed values of a type-5 config, or None when it lists none (the app then offers no speed)."""
    config = json.loads(config_text)
    if not isinstance(config, dict):
        raise ValueError(f"expected a speed config object, got {config!r}")
    speeds = config.get("speeds")
    if speeds is None or speeds == []:
        return None
    for pair in speeds:
        if not isinstance(pair, list) or len(pair) != DIY_BLOCK_COUNT:
            raise ValueError(f"expected {DIY_BLOCK_COUNT} speed values per level, got {pair!r}")
    return DiySpeedConfig(tuple(_levels([pair[block] for pair in speeds]) for block in range(DIY_BLOCK_COUNT)))


def _brightness_levels(bright: Any) -> tuple[Levels | None, ...]:
    if bright is None:
        return ()
    if not isinstance(bright, list) or not all(isinstance(item, dict) for item in bright):
        raise ValueError(f"expected a list of brightness speeds, got {bright!r}")
    return tuple(_optional_levels(item.get("brightValue")) for item in bright)


def _parse_speed(config_text: str) -> SpeedConfig | None:
    """The per-page speed values of an RGBIC or V5 config, or None when it lists no page."""
    entries = json.loads(config_text)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f"expected a list of speed pages, got {entries!r}")
    pages = tuple(
        PageSpeed(
            page=entry["page"],
            color=_optional_levels(entry.get("color")),
            move_in=_optional_levels(entry.get("moveIn")),
            move_all=_optional_levels(entry.get("moveAll")),
            brightness=_brightness_levels(entry.get("bright")),
        )
        for entry in entries
    )
    return SpeedConfig(pages) if pages else None


def _scene_from_effect(
    category: str, scene_name: str, effects: list[dict[str, Any]], effect: dict[str, Any]
) -> Scene | None:
    param = effect.get("scenceParam")
    if not param:
        return None
    label = scene_name
    if len(effects) > 1 and effect.get("scenceName"):
        label += f" {effect['scenceName']}"
    info = effect.get("speedInfo") or {}
    config_text = info.get("config")
    try:
        scene_type = SceneType(effect.get("sceneType"))
        speed: SpeedConfig | DiySpeedConfig | None = None
        if info.get("supSpeed") and config_text:
            speed = _parse_diy_speed(config_text) if scene_type is SceneType.DIY_BLOB else _parse_speed(config_text)
        return Scene(
            label=label,
            category=category,
            code=SceneCode(effect["sceneCode"]),
            scene_type=scene_type,
            blob=base64.b64decode(param),
            speed=speed,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SceneError(f"scene {label!r} in the library is malformed: {exc}") from exc


def parse_library(text: str) -> tuple[Scene, ...]:
    """Scenes from the library document. Any malformed document raises SceneError."""
    try:
        document = json.loads(text)
        scenes: list[Scene] = []
        for category in document["data"]["categories"]:
            for scene in category["scenes"]:
                effects = scene["lightEffects"]
                for effect in effects:
                    entry = _scene_from_effect(category["categoryName"], scene["sceneName"], effects, effect)
                    if entry is not None:
                        scenes.append(entry)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SceneError(f"scene library is malformed: {exc}") from exc
    return tuple(scenes)


def read_library(source: Traversable) -> tuple[Scene, ...]:
    """Scenes from a library file. A file that cannot be read or parsed raises SceneError."""
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SceneError(f"cannot read the scene library {source}: {exc}") from exc
    return parse_library(text)


@functools.cache
def bundled_library() -> tuple[Scene, ...]:
    """The library shipped inside the package. Read and parsed once per process. The package may be vendored under
    another name: the data is found through the package that holds this module."""
    return read_library(resources.files(__package__) / "data" / BUNDLED_LIBRARY_NAME)


def _lookup_key(text: str) -> str:
    """A scene name as the lookup compares it: case-insensitive, and every run of whitespace counts as one space.
    The library has one no-break space (in Milky Way), which a typed name with a plain space must still find."""
    return " ".join(text.split()).casefold()


def find(library: Sequence[Scene], name: str) -> Scene:
    """The single scene in `library` whose label equals `name` under `_lookup_key`."""
    wanted = _lookup_key(name)
    hits = [scene for scene in library if _lookup_key(scene.label) == wanted]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SceneError(f"scene {name!r} is ambiguous: {', '.join(hit.label for hit in hits)}")
    by_key = {_lookup_key(scene.label): scene.label for scene in library}
    close = [by_key[match] for match in difflib.get_close_matches(wanted, by_key, n=5, cutoff=0.4)]
    raise SceneError(f"no scene named {name!r}; closest matches: {', '.join(close) or 'none'}")
