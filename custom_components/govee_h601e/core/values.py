"""Validated value types. An instance that exists is in range, so frame builders never re-check."""

import colorsys
import enum
from dataclasses import dataclass


def _in_range(what: str, value: object, low: int, high: int) -> None:
    """Raise ValueError unless `value` is a whole number (not a bool) in low..high."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{what} must be a whole number in {low}..{high}, got {value!r}")


@dataclass(frozen=True)
class Rgb:
    r: int
    g: int
    b: int

    def __post_init__(self) -> None:
        for channel, value in (("red", self.r), ("green", self.g), ("blue", self.b)):
            _in_range(f"{channel} value", value, 0, 255)

    def to_bytes(self) -> bytes:
        return bytes((self.r, self.g, self.b))

    @classmethod
    def from_hsv(cls, hue: float, saturation: float, value: float) -> "Rgb":
        r, g, b = colorsys.hsv_to_rgb(hue, saturation, value)
        return cls(int(r * 255), int(g * 255), int(b * 255))


@dataclass(frozen=True)
class Percent:
    value: int

    def __post_init__(self) -> None:
        _in_range("percent", self.value, 0, 100)


KELVIN_MIN = 2700  # below this the lamp reports 2700 K, so a lower request would never be confirmed
KELVIN_MAX = 6500


@dataclass(frozen=True)
class Kelvin:
    value: int

    def __post_init__(self) -> None:
        _in_range("color temperature (kelvin)", self.value, KELVIN_MIN, KELVIN_MAX)


@dataclass(frozen=True)
class SceneCode:
    """The 16-bit code that selects a library scene."""

    value: int

    def __post_init__(self) -> None:
        _in_range("scene code", self.value, 0, 0xFFFF)


class SpeedLevel(enum.IntEnum):
    """Scene speed level. The value indexes the three per-level values of a speed config."""

    SLOW = 0
    MEDIUM = 1
    FAST = 2


class ZoneState(enum.Enum):
    """The zones a lit lamp lights. The values are the options of the zone select."""

    CENTER = "center"
    RING = "ring"
    BOTH = "both"
