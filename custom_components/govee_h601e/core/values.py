"""Validated value types. An instance that exists is in range, so builders never re-check.

The one exception is Segments, which is a set: set algebra can yield the empty set, so `mask_bytes` refuses it.
Imports nothing from the package and knows nothing about frames or Bluetooth.
"""

import colorsys
import enum
import math
from dataclasses import dataclass


def in_range(what: str, value: object, low: int, high: int) -> None:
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
            in_range(f"{channel} value", value, 0, 255)

    def to_bytes(self) -> bytes:
        return bytes((self.r, self.g, self.b))

    def scaled(self, level: float) -> "Rgb":
        """Each channel multiplied by `level` (0..1) and truncated."""
        return Rgb(int(self.r * level), int(self.g * level), int(self.b * level))

    def to_hsv(self) -> tuple[float, float, float]:
        return colorsys.rgb_to_hsv(self.r / 255, self.g / 255, self.b / 255)

    @classmethod
    def from_hsv(cls, hue: float, saturation: float, value: float) -> "Rgb":
        r, g, b = colorsys.hsv_to_rgb(hue, saturation, value)
        return cls(int(r * 255), int(g * 255), int(b * 255))


@dataclass(frozen=True)
class Percent:
    value: int

    def __post_init__(self) -> None:
        in_range("percent", self.value, 0, 100)


KELVIN_MIN = 2700  # below this the lamp reports 2700 K, so a lower request would never be confirmed
KELVIN_MAX = 6500


@dataclass(frozen=True)
class Kelvin:
    value: int

    def __post_init__(self) -> None:
        in_range("color temperature (kelvin)", self.value, KELVIN_MIN, KELVIN_MAX)


@dataclass(frozen=True)
class SpeedByte:
    """The speed byte of a built-in ring effect. Its meaning is set by the effect, not by this type."""

    value: int

    def __post_init__(self) -> None:
        in_range("speed byte", self.value, 0, 255)


DEFAULT_SPEED_BYTE = SpeedByte(0x32)


@dataclass(frozen=True)
class SceneCode:
    """The 16-bit code that selects a library scene."""

    value: int

    def __post_init__(self) -> None:
        in_range("scene code", self.value, 0, 0xFFFF)


class SpeedLevel(enum.IntEnum):
    """Scene speed level. The value indexes the three per-level values of a speed config."""

    SLOW = 0
    MEDIUM = 1
    FAST = 2


@dataclass(frozen=True)
class Seconds:
    value: float

    def __post_init__(self) -> None:
        if not (math.isfinite(self.value) and self.value > 0):
            raise ValueError(f"duration must be a positive, finite number of seconds, got {self.value!r}")


class Segments(enum.IntFlag, boundary=enum.STRICT):
    """Light segments a color applies to: bits 0..5 are the ring, bits 6..13 the center.

    The empty set can result from set algebra (`RING & CENTER`). It has no meaning on the wire, so `mask_bytes`
    refuses it, and with it every frame builder.
    """

    SEGMENT_0 = 1 << 0
    SEGMENT_1 = 1 << 1
    SEGMENT_2 = 1 << 2
    SEGMENT_3 = 1 << 3
    SEGMENT_4 = 1 << 4
    SEGMENT_5 = 1 << 5
    RING = 0x3F
    CENTER = 0x3FC0
    ALL = 0x3FFF

    def mask_bytes(self) -> bytes:
        """The mask as three little-endian bytes. Raises ValueError for the empty set."""
        if not self:
            raise ValueError("a color needs at least one segment")
        return int(self).to_bytes(3, "little")

    @classmethod
    def ring_segment(cls, index: int) -> "Segments":
        in_range("ring segment", index, 0, 5)
        return cls(1 << index)


@dataclass(frozen=True)
class ZoneState:
    center: bool
    ring: bool
