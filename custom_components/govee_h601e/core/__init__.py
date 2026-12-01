"""Local Bluetooth LE control for Govee H601E ceiling lights.

The public names are listed in `__all__`. They load on first use, so importing a pure layer (values, frames,
scenes, config) does not import bleak. Type checkers see the real definitions through the TYPE_CHECKING block.
"""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import LampTable, Light, load_lamp_table, parse_lamp_table
    from .connector import Connector, Target
    from .errors import ConfigError, H601EError, HandshakeError, NoReplyError, NotConfirmedError, SceneError
    from .frames import ColorMode, ModeState, RingEffect, SceneMode
    from .pool import LampPool
    from .programs import (
        LampState,
        Program,
        brightness_program,
        breathe_program,
        chase_program,
        color_program,
        power_program,
        rainbow_program,
        read_state,
        ring_effect_program,
        scene_program,
        solid_program,
        temperature_program,
        zone_program,
    )
    from .runner import LampResult, open_sessions, run_on_lights
    from .scenes import Scene, bundled_library, find, scene_frames
    from .session import Client, Session, SessionTiming
    from .values import Kelvin, Percent, Rgb, Seconds, Segments, SceneCode, SpeedByte, SpeedLevel, ZoneState

__all__ = [
    "Client",
    "ColorMode",
    "ConfigError",
    "Connector",
    "H601EError",
    "HandshakeError",
    "Kelvin",
    "LampPool",
    "LampResult",
    "LampState",
    "LampTable",
    "Light",
    "ModeState",
    "NoReplyError",
    "NotConfirmedError",
    "Percent",
    "Program",
    "RingEffect",
    "Rgb",
    "Scene",
    "SceneCode",
    "SceneError",
    "SceneMode",
    "Seconds",
    "Segments",
    "Session",
    "SessionTiming",
    "SpeedByte",
    "SpeedLevel",
    "Target",
    "ZoneState",
    "breathe_program",
    "brightness_program",
    "bundled_library",
    "chase_program",
    "color_program",
    "find",
    "load_lamp_table",
    "open_sessions",
    "parse_lamp_table",
    "power_program",
    "rainbow_program",
    "read_state",
    "ring_effect_program",
    "run_on_lights",
    "scene_frames",
    "scene_program",
    "solid_program",
    "temperature_program",
    "zone_program",
]

_OWNERS = {
    "Client": "session",
    "ColorMode": "frames",
    "ConfigError": "errors",
    "Connector": "connector",
    "H601EError": "errors",
    "HandshakeError": "errors",
    "Kelvin": "values",
    "LampPool": "pool",
    "LampResult": "runner",
    "LampState": "programs",
    "LampTable": "config",
    "Light": "config",
    "ModeState": "frames",
    "NoReplyError": "errors",
    "NotConfirmedError": "errors",
    "Percent": "values",
    "Program": "programs",
    "RingEffect": "frames",
    "Rgb": "values",
    "Scene": "scenes",
    "SceneCode": "values",
    "SceneError": "errors",
    "SceneMode": "frames",
    "Seconds": "values",
    "Segments": "values",
    "Session": "session",
    "SessionTiming": "session",
    "SpeedByte": "values",
    "SpeedLevel": "values",
    "Target": "connector",
    "ZoneState": "values",
    "breathe_program": "programs",
    "brightness_program": "programs",
    "bundled_library": "scenes",
    "chase_program": "programs",
    "color_program": "programs",
    "find": "scenes",
    "load_lamp_table": "config",
    "open_sessions": "runner",
    "parse_lamp_table": "config",
    "power_program": "programs",
    "rainbow_program": "programs",
    "read_state": "programs",
    "ring_effect_program": "programs",
    "run_on_lights": "runner",
    "scene_frames": "scenes",
    "scene_program": "programs",
    "solid_program": "programs",
    "temperature_program": "programs",
    "zone_program": "programs",
}


def __getattr__(name: str) -> Any:
    owner = _OWNERS.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{owner}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
