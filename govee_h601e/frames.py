"""Typed commands to wire frames, and typed readers for replies. Pure: no Bluetooth, timing or sessions.

Builders take validated values and return one sealed plaintext frame, or the frame list of a command.
Encryption happens in the session layer.
"""

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .protocol import ProType, Reply, frame
from .values import KELVIN_MAX, EffectSpeed, Kelvin, Percent, Rgb, SceneCode, Segments, ZoneState


class Command(enum.IntEnum):
    POWER = 0x01
    BRIGHTNESS = 0x04
    MODE = 0x05
    ZONE = 0x36
    DIY = 0x50


class SubMode(enum.IntEnum):
    """First payload byte of a MODE command, which a MODE read also reports."""

    SCENE = 0x04
    COLOR = 0x15


class DiyEffect(enum.IntEnum):
    """Built-in ring effect codes inside a DIY command."""

    SOLID = 0x01
    GRADIENT = 0x06
    CHASE = 0x07
    STROBE = 0x0A
    BREATHE = 0x0B


class SpeedEffect(enum.Enum):
    """Built-in ring effects that take a speed byte. Solid has no speed; see solid()."""

    BREATHE = "breathe"
    STROBE = "strobe"
    CHASE = "chase"
    GRADIENT = "gradient"


@dataclass(frozen=True)
class ZoneFlags:
    """Payload of a ZONE command. The lamp reads the flags relative to its current zone state."""

    a: int
    b: int
    c: int

    def __post_init__(self) -> None:
        for flag in (self.a, self.b, self.c):
            if flag not in (0, 1):
                raise ValueError(f"zone flag must be 0 or 1, got {flag!r}")

    def to_bytes(self) -> bytes:
        return bytes((self.a, self.b, self.c))


# Flags are relative to the previous zone frame. A state is therefore always reached from ZONE_BASELINE.
ZONE_BASELINE = ZoneFlags(1, 1, 1)
ZONE_FLAGS: Mapping[ZoneState, ZoneFlags] = MappingProxyType(
    {
        ZoneState(center=True, ring=True): ZoneFlags(1, 1, 1),
        ZoneState(center=True, ring=False): ZoneFlags(1, 0, 0),
        ZoneState(center=False, ring=True): ZoneFlags(0, 0, 1),
    }
)

COLOR_TYPE = 0x01  # second payload byte of a color MODE command
COLOR_PADDING = bytes(5)  # unused bytes between the color and the segment mask
WHITE = Rgb(255, 255, 255)
TEMPERATURE_MASK = bytes((0xFF, 0xFF, 0xFF))  # not the same mask as Segments.ALL
KELVIN_STEP = 100
SOLID_SPEED_BYTE = 0x32  # solid has no speed parameter; the lamp receives this fixed byte
POWER_ON = b"\x01"
POWER_OFF = b"\x00"

_DIY_SCENE_MARKER = 1
_DIY_HEADER_MARKER = bytes((1, 0, 0))
_DIY_FIXED_SIZE = 5
_GRADIENT_HUE_OFFSET = 0.5
_GRADIENT_MIN_SATURATION = 0.8
_GRADIENT_MIN_VALUE = 0.8
_WARM_HUE = 0.08
_WARM_SATURATION_SPAN = 0.6


def power(on: bool) -> bytes:
    return frame(ProType.WRITE, Command.POWER, POWER_ON if on else POWER_OFF)


def brightness(percent: Percent) -> bytes:
    return frame(ProType.WRITE, Command.BRIGHTNESS, bytes((percent.value,)))


def color(rgb: Rgb, segments: Segments = Segments.ALL) -> bytes:
    payload = bytes((SubMode.COLOR, COLOR_TYPE)) + rgb.to_bytes() + COLOR_PADDING + segments.mask_bytes()
    return frame(ProType.WRITE, Command.MODE, payload)


def _warm_rgb(kelvin: Kelvin) -> Rgb:
    """Approximate color of a white temperature. The lamp's own table is not known."""
    saturation = max(0.0, (KELVIN_MAX - kelvin.value) / KELVIN_MAX * _WARM_SATURATION_SPAN)
    return Rgb.from_hsv(_WARM_HUE, saturation, 1)


def temperature(kelvin: Kelvin) -> bytes:
    rounded = round(kelvin.value / KELVIN_STEP) * KELVIN_STEP
    payload = (
        bytes((SubMode.COLOR, COLOR_TYPE))
        + WHITE.to_bytes()
        + rounded.to_bytes(2, "big")
        + _warm_rgb(kelvin).to_bytes()
        + TEMPERATURE_MASK
    )
    return frame(ProType.WRITE, Command.MODE, payload)


def _diy(effect: DiyEffect, body: bytes) -> bytes:
    scene = bytes((_DIY_SCENE_MARKER, effect)) + body
    payload = (
        (_DIY_FIXED_SIZE + len(scene)).to_bytes(2, "little")
        + _DIY_HEADER_MARKER
        + len(scene).to_bytes(2, "little")
        + scene
    )
    return frame(ProType.WRITE, Command.DIY, payload)


def solid(rgb: Rgb) -> bytes:
    return _diy(DiyEffect.SOLID, bytes((SOLID_SPEED_BYTE, 1, 1)) + rgb.to_bytes())


def _breathe(rgb: Rgb, speed: EffectSpeed) -> bytes:
    return _diy(DiyEffect.BREATHE, bytes((speed.value, 4, 1, 1)) + rgb.to_bytes())


def _strobe(rgb: Rgb, speed: EffectSpeed) -> bytes:
    return _diy(DiyEffect.STROBE, bytes((speed.value, 1, 1, 1)) + rgb.to_bytes())


def _chase(rgb: Rgb, speed: EffectSpeed) -> bytes:
    return _diy(DiyEffect.CHASE, bytes((speed.value, 1, 3, 1)) + rgb.to_bytes())


def _gradient(rgb: Rgb, speed: EffectSpeed) -> bytes:
    hue, saturation, value = rgb.to_hsv()
    other = Rgb.from_hsv(
        (hue + _GRADIENT_HUE_OFFSET) % 1,
        max(saturation, _GRADIENT_MIN_SATURATION),
        max(value, _GRADIENT_MIN_VALUE),
    )
    return _diy(DiyEffect.GRADIENT, bytes((speed.value, 2)) + rgb.to_bytes() + other.to_bytes())


_SPEED_BUILDERS: Mapping[SpeedEffect, Callable[[Rgb, EffectSpeed], bytes]] = MappingProxyType(
    {
        SpeedEffect.BREATHE: _breathe,
        SpeedEffect.STROBE: _strobe,
        SpeedEffect.CHASE: _chase,
        SpeedEffect.GRADIENT: _gradient,
    }
)


def speed_effect(kind: SpeedEffect, rgb: Rgb, speed: EffectSpeed) -> bytes:
    return _SPEED_BUILDERS[kind](rgb, speed)


def zone_flags_frame(flags: ZoneFlags) -> bytes:
    return frame(ProType.WRITE, Command.ZONE, flags.to_bytes())


def zone_baseline() -> bytes:
    return zone_flags_frame(ZONE_BASELINE)


def zone_flag_frames(state: ZoneState) -> list[bytes]:
    """Baseline frame, then the flags for `state`. Only meaningful while the lamp is powered on.

    Raises ValueError for the both-off state, which is a power-off rather than a flag sequence.
    """
    flags = ZONE_FLAGS.get(state)
    if flags is None:
        raise ValueError(f"no zone flags are known for center={state.center} ring={state.ring}")
    return [zone_baseline(), zone_flags_frame(flags)]


def read(cmd: Command) -> bytes:
    return frame(ProType.READ, cmd)


def heartbeat() -> bytes:
    return read(Command.ZONE)


def scene_select(code: SceneCode) -> bytes:
    return frame(ProType.WRITE, Command.MODE, bytes((SubMode.SCENE, code.value & 0xFF, code.value >> 8, 0, 0)))


def _read_byte(reply: Reply, cmd: Command) -> int:
    if reply.pro is not ProType.READ or reply.cmd != cmd:
        raise ValueError(f"expected a reply to a read of 0x{cmd:02x}, got {reply.pro.name} 0x{reply.cmd:02x}")
    return reply.payload[0]


def power_state(reply: Reply) -> bool:
    value = _read_byte(reply, Command.POWER)
    if value not in (0, 1):
        raise ValueError(f"power state must be 0 or 1, got {value}")
    return value == 1


def brightness_of(reply: Reply) -> Percent:
    return Percent(_read_byte(reply, Command.BRIGHTNESS))


def mode_of(reply: Reply) -> SubMode:
    return SubMode(_read_byte(reply, Command.MODE))
