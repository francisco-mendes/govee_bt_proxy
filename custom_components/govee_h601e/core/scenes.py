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
    DIY_LAYOUT,
    LEVEL_COUNT,
    V5_LAYOUT,
    DiySpeedConfig,
    Levels,
    PageSpeed,
    SpeedConfig,
    apply_speed_diy,
    apply_speed_rgbic,
    apply_speed_v5,
)
from .values import SceneCode, SpeedLevel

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

    def __post_init__(self) -> None:
        if not isinstance(self.code, SceneCode):
            raise TypeError(f"scene {self.label!r}: code must be a SceneCode, got {self.code!r}")
        if not isinstance(self.scene_type, SceneType):
            raise TypeError(f"scene {self.label!r}: scene_type must be a SceneType, got {self.scene_type!r}")
        if not self.blob:
            raise ValueError(f"scene {self.label!r} has an empty blob")
        if self.speed is not None and isinstance(self.speed, DiySpeedConfig) != (self.scene_type is SceneType.DIY_BLOB):
            raise TypeError(
                f"scene {self.label!r}: a {type(self.speed).__name__} does not fit sceneType {self.scene_type.name}"
            )

    @property
    def layout(self) -> int:
        """The blob's first byte, which selects its internal layout."""
        return self.blob[0]

    @property
    def has_sender(self) -> bool:
        """Whether an upload is implemented for the scene's type and layout. Speed can be applied exactly then."""
        if self.scene_type is SceneType.RGBIC:
            return True
        return self.layout == (V5_LAYOUT if self.scene_type is SceneType.V5 else DIY_LAYOUT)

    @property
    def speed_usable(self) -> bool:
        """Speed can be applied when configured and the scene has a sender."""
        return self.speed is not None and self.has_sender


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
    if not scene.has_sender:
        raise SceneError(f"scene {scene.label!r}: {_no_sender(scene)}")
    try:
        if isinstance(config, DiySpeedConfig):
            return apply_speed_diy(scene.blob, config, speed)
        if scene.scene_type is SceneType.RGBIC:
            return apply_speed_rgbic(scene.blob, config, speed)
        return apply_speed_v5(scene.blob, config, speed)
    except ValueError as exc:
        raise SceneError(f"scene {scene.label!r}: speed cannot be applied to its blob: {exc}") from exc


def _no_sender(scene: Scene) -> str:
    return f"sceneType {scene.scene_type.name} with layout 0x{scene.layout:02x} has no known sender"


def _upload_bytes(scene: Scene, speed: SpeedLevel | None) -> bytes:
    """The bytes a scene uploads, with `speed` applied when given. Refuses scenes that have no known upload."""
    if not scene.has_sender:
        raise SceneError(f"scene {scene.label!r}: {_no_sender(scene)}")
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
    if not isinstance(speeds, list) or len(speeds) != LEVEL_COUNT:
        raise ValueError(f"expected {LEVEL_COUNT} speed levels, got {speeds!r}")
    for pair in speeds:
        if not isinstance(pair, list) or len(pair) != DIY_BLOCK_COUNT:
            raise ValueError(f"expected {DIY_BLOCK_COUNT} speed values per level, got {pair!r}")
    return DiySpeedConfig(tuple(tuple(pair[block] for pair in speeds) for block in range(DIY_BLOCK_COUNT)))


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
