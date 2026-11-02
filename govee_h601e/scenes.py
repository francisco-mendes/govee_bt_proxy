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

    @property
    def layout(self) -> int:
        """The blob's first byte, which selects its internal layout."""
        return self.blob[0]

    @property
    def speed_usable(self) -> bool:
        """Speed can be applied when configured and the blob is one of the framings that is implemented."""
        if isinstance(self.speed, DiySpeedConfig):
            return self.scene_type is SceneType.DIY_BLOB and self.layout == DIY_LAYOUT
        if isinstance(self.speed, SpeedConfig):
            return self.scene_type is SceneType.RGBIC or (self.scene_type is SceneType.V5 and self.layout == V5_LAYOUT)
        return False


@dataclass(frozen=True)
class SceneFrames:
    """Everything a scene sends: the upload packets in order, then the select frame."""

    packets: tuple[bytes, ...]
    select: bytes


def _blob_with_speed(scene: Scene, speed: SpeedLevel | None) -> bytes:
    if speed is None:
        return scene.blob
    if scene.speed is None:
        raise SceneError(f"scene {scene.label!r} does not support speed")
    if not scene.speed_usable:
        raise SceneError(
            f"scene {scene.label!r}: speed is not implemented for sceneType {scene.scene_type.name} "
            f"with layout 0x{scene.layout:02x}"
        )
    if isinstance(scene.speed, DiySpeedConfig):
        return apply_speed_diy(scene.blob, scene.speed, speed)
    if scene.scene_type is SceneType.RGBIC:
        return apply_speed_rgbic(scene.blob, scene.speed, speed)
    return apply_speed_v5(scene.blob, scene.speed, speed)


def _upload_bytes(scene: Scene, speed: SpeedLevel | None) -> bytes:
    """The bytes a scene uploads, with `speed` applied when given. Refuses scenes that have no known upload."""
    if scene.scene_type is SceneType.RGBIC:
        return bytes((RGBIC_HEADER,)) + _blob_with_speed(scene, speed)
    if scene.scene_type is SceneType.V5 and scene.layout == V5_LAYOUT:
        return _blob_with_speed(scene, speed)
    if scene.scene_type is SceneType.DIY_BLOB and scene.layout == DIY_LAYOUT:
        return bytes((DIY_COMMAND,)) + _blob_with_speed(scene, speed)[1:]
    raise SceneError(
        f"scene {scene.label!r}: sceneType {scene.scene_type.name} with layout 0x{scene.layout:02x} "
        "has no known sender"
    )


def scene_frames(scene: Scene, speed: SpeedLevel | None = None) -> SceneFrames:
    """The upload and select frames for `scene`, with `speed` applied when given."""
    return SceneFrames(
        packets=tuple(multi_packets(_upload_bytes(scene, speed))),
        select=scene_select(scene.code),
    )


def _levels(values: Any) -> Levels | None:
    if not values:
        return None
    if not isinstance(values, list) or len(values) != LEVEL_COUNT:
        raise ValueError(f"expected {LEVEL_COUNT} speed values, got {values!r}")
    return (values[0], values[1], values[2])


def _parse_diy_speed(config_text: str) -> DiySpeedConfig | None:
    """The per-level speed pairs of a type-5 config, or None when the config lists none (the app then offers no speed)."""
    speeds = json.loads(config_text).get("speeds")
    if not speeds:
        return None
    return DiySpeedConfig(tuple((pair[0], pair[1]) for pair in speeds))


def _parse_speed(config_text: str) -> SpeedConfig:
    pages = tuple(
        PageSpeed(
            page=entry["page"],
            color=_levels(entry.get("color")),
            move_in=_levels(entry.get("moveIn")),
            move_all=_levels(entry.get("moveAll")),
            brightness=tuple(_levels(item.get("brightValue")) for item in entry.get("bright") or []),
        )
        for entry in json.loads(config_text)
        if isinstance(entry, dict) and "page" in entry
    )
    return SpeedConfig(pages)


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
            scene_type=SceneType(effect.get("sceneType")),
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
    """The library shipped inside the package. Read and parsed once per process."""
    return read_library(resources.files("govee_h601e") / "data" / BUNDLED_LIBRARY_NAME)


def find(library: Sequence[Scene], name: str) -> Scene:
    """The single scene in `library` whose label equals `name`, ignoring case."""
    wanted = name.lower()
    hits = [scene for scene in library if scene.label.lower() == wanted]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SceneError(f"scene {name!r} is ambiguous: {', '.join(hit.label for hit in hits)}")
    by_lower = {scene.label.lower(): scene.label for scene in library}
    close = [by_lower[match] for match in difflib.get_close_matches(wanted, by_lower, n=5, cutoff=0.4)]
    raise SceneError(f"no scene named {name!r}; closest matches: {', '.join(close) or 'none'}")
