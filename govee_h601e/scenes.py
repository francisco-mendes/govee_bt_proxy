"""Scene library model and scene -> frame lists.

Loading reads the library JSON once per path (cached) and turns it into Scene values; everything after
that is pure. A scene is sent as a 0xA3 upload followed by a select frame. The upload depends on the
scene's type: V5 scenes send their blob without the layout byte, RGBIC scenes send the whole blob.
"""

import base64
import difflib
import enum
import functools
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .errors import SceneError
from .frames import scene_select
from .protocol import multi_packets
from .speed import LAYOUT, LEVEL_COUNT, Levels, PageSpeed, SpeedConfig, apply_speed
from .values import SceneCode, SpeedLevel

DEFAULT_LIBRARY = Path(__file__).resolve().parent.parent / "h601e_scenes.json"
RGBIC_HEADER = 0x02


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
    speed: SpeedConfig | None  # None when the library does not offer speed for this scene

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
        """Speed can be applied only when configured and the blob has the one layout that is implemented."""
        return self.speed is not None and self.layout == LAYOUT


@dataclass(frozen=True)
class SceneFrames:
    """Everything a scene sends: the upload packets in order, then the select frame."""

    packets: tuple[bytes, ...]
    select: bytes


@dataclass(frozen=True)
class _Upload:
    header: int
    data: bytes


def _v5_upload(blob: bytes) -> _Upload:
    return _Upload(LAYOUT, blob[1:])


def _rgbic_upload(blob: bytes) -> _Upload:
    return _Upload(RGBIC_HEADER, blob)


def _sender_for(scene: Scene) -> Callable[[bytes], _Upload]:
    """The upload builder for a scene. Refuses scenes that have no known sender."""
    if scene.scene_type is SceneType.V5 and scene.layout == LAYOUT:
        return _v5_upload
    if scene.scene_type is SceneType.RGBIC:
        return _rgbic_upload
    raise SceneError(
        f"scene {scene.label!r}: sceneType {scene.scene_type.name} with layout 0x{scene.layout:02x} "
        "has no known sender"
    )


def _levels(values: Any) -> Levels | None:
    if not values:
        return None
    if not isinstance(values, list) or len(values) != LEVEL_COUNT:
        raise ValueError(f"expected {LEVEL_COUNT} speed values, got {values!r}")
    return (values[0], values[1], values[2])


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


def _scene_from_effect(category: str, scene_name: str, effects: list[dict[str, Any]], effect: dict[str, Any]) -> Scene | None:
    param = effect.get("scenceParam")
    if not param:
        return None
    label = scene_name
    if len(effects) > 1 and effect.get("scenceName"):
        label += f" {effect['scenceName']}"
    info = effect.get("speedInfo") or {}
    config_text = info.get("config")
    try:
        speed = _parse_speed(config_text) if info.get("supSpeed") and config_text else None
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


@functools.lru_cache(maxsize=None)
def load_library(path: Path = DEFAULT_LIBRARY) -> tuple[Scene, ...]:
    """Read and parse the library file. Cached per path, so each file is read at most once per process."""
    with open(path, encoding="utf-8") as handle:
        document = json.load(handle)
    scenes: list[Scene] = []
    for category in document["data"]["categories"]:
        for scene in category["scenes"]:
            effects = scene["lightEffects"]
            for effect in effects:
                entry = _scene_from_effect(category["categoryName"], scene["sceneName"], effects, effect)
                if entry is not None:
                    scenes.append(entry)
    return tuple(scenes)


def find(name: str, path: Path = DEFAULT_LIBRARY) -> Scene:
    """The single scene whose label equals `name`, ignoring case."""
    wanted = name.lower()
    library = load_library(path)
    hits = [scene for scene in library if scene.label.lower() == wanted]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SceneError(f"scene {name!r} is ambiguous: {', '.join(hit.label for hit in hits)}")
    by_lower = {scene.label.lower(): scene.label for scene in library}
    close = [by_lower[match] for match in difflib.get_close_matches(wanted, by_lower, n=5, cutoff=0.4)]
    raise SceneError(f"no scene named {name!r}; closest matches: {', '.join(close) or 'none'}")


def _with_speed(scene: Scene, speed: SpeedLevel) -> Scene:
    if scene.speed is None:
        raise SceneError(f"scene {scene.label!r} does not support speed")
    if not scene.speed_usable:
        raise SceneError(
            f"scene {scene.label!r}: speed is only available for layout 0x{LAYOUT:02x}; this one is "
            f"0x{scene.layout:02x}"
        )
    return replace(scene, blob=apply_speed(scene.blob, scene.speed, speed))


def scene_frames(scene: Scene, speed: SpeedLevel | None = None) -> SceneFrames:
    """The upload and select frames for `scene`, with `speed` applied when given."""
    sender = _sender_for(scene)  # a scene without a sender is refused before its speed is considered
    blob = scene.blob if speed is None else _with_speed(scene, speed).blob
    upload = sender(blob)
    return SceneFrames(
        packets=tuple(multi_packets(bytes((upload.header,)), upload.data)),
        select=scene_select(scene.code),
    )
