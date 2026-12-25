"""The bundled scene library (data/scenes.json), and a scene as the frames that play it.

A scene is sent as a 0xA3 upload followed by a select frame. A V5 scene's upload is its blob unchanged. An RGBIC
scene's upload is the RGBIC header byte followed by its blob. A type-5 scene with layout 0x50 uploads byte 0x58
followed by its blob without the layout byte.

The library's structure is not checked here: the tests load it and build every scene at every speed.
"""

import base64
import enum
import functools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .frames import scene_select
from .protocol import multi_packets
from .speed import DiySpeedConfig, Levels, PageSpeed, SpeedConfig, apply_speed, apply_speed_diy
from .values import SceneCode, SpeedLevel

_LIBRARY = Path(__file__).parent / "data" / "scenes.json"
_RGBIC_HEADER = 0x02
_DIY_COMMAND = 0x58  # replaces the layout byte in the upload, as in the Govee app; seen working on all nine scenes
_V5_PAGE_COUNT_AT = 1
_RGBIC_PAGE_COUNT_AT = 0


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


@dataclass(frozen=True)
class SceneFrames:
    """Everything a scene sends: the upload packets in order, then the select frame."""

    packets: tuple[bytes, ...]
    select: bytes


def scene_blob(scene: Scene, speed: SpeedLevel) -> bytes:
    """The scene's blob, at `speed` when the scene has speed."""
    if scene.speed is None:
        return scene.blob
    if isinstance(scene.speed, DiySpeedConfig):
        return apply_speed_diy(scene.blob, scene.speed, speed)
    count_at = _RGBIC_PAGE_COUNT_AT if scene.scene_type is SceneType.RGBIC else _V5_PAGE_COUNT_AT
    return apply_speed(scene.blob, count_at, scene.speed, speed)


def scene_frames(scene: Scene, speed: SpeedLevel) -> SceneFrames:
    """The upload and select frames for `scene`, at `speed` when the scene has speed."""
    upload = scene_blob(scene, speed)
    if scene.scene_type is SceneType.RGBIC:
        upload = bytes((_RGBIC_HEADER,)) + upload
    elif scene.scene_type is SceneType.DIY_BLOB:
        upload = bytes((_DIY_COMMAND,)) + upload[1:]
    return SceneFrames(tuple(multi_packets(upload)), scene_select(scene.code))


def _levels(values: list[int] | None) -> Levels | None:
    """The value per speed level, or None when the config leaves the field out or empty."""
    if not values:
        return None
    slow, medium, fast = values
    return slow, medium, fast


def _parse_diy_speed(config: dict[str, Any]) -> DiySpeedConfig | None:
    """The speed values of a type-5 config, or None when it lists none (the app then offers no speed)."""
    speeds = config.get("speeds")
    return DiySpeedConfig(tuple(zip(*speeds, strict=True))) if speeds else None


def _parse_speed(config: list[dict[str, Any]]) -> SpeedConfig | None:
    """The per-page speed values of an RGBIC or V5 config, or None when it lists no page."""
    pages = tuple(
        PageSpeed(
            page=entry["page"],
            color=_levels(entry.get("color")),
            move_in=_levels(entry.get("moveIn")),
            move_all=_levels(entry.get("moveAll")),
            brightness=tuple(_levels(item.get("brightValue")) for item in entry.get("bright") or ()),
        )
        for entry in config
    )
    return SpeedConfig(pages) if pages else None


def _parse_scene(category: str, label: str, effect: dict[str, Any]) -> Scene:
    scene_type = SceneType(effect["sceneType"])
    info = effect.get("speedInfo") or {}
    speed: SpeedConfig | DiySpeedConfig | None = None
    if info.get("supSpeed") and info.get("config"):
        config = json.loads(info["config"])
        speed = _parse_diy_speed(config) if scene_type is SceneType.DIY_BLOB else _parse_speed(config)
    return Scene(
        label=label,
        category=category,
        code=SceneCode(effect["sceneCode"]),
        scene_type=scene_type,
        blob=base64.b64decode(effect["scenceParam"]),
        speed=speed,
    )


@functools.cache
def bundled_library() -> tuple[Scene, ...]:
    """Every scene of the library that has data to upload, in library order."""
    scenes: list[Scene] = []
    for category in json.loads(_LIBRARY.read_text(encoding="utf-8"))["data"]["categories"]:
        for scene in category["scenes"]:
            effects = scene["lightEffects"]
            for effect in effects:
                if not effect.get("scenceParam"):
                    continue
                label = scene["sceneName"]
                if len(effects) > 1 and effect.get("scenceName"):
                    label += f" {effect['scenceName']}"
                scenes.append(_parse_scene(category["categoryName"], label, effect))
    return tuple(scenes)
