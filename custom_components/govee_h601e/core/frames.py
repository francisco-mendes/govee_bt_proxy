"""Typed commands to wire frames, and typed readers for the lamp's answers. Pure: no Bluetooth, timing or sessions.

Builders take validated values and return one sealed plaintext frame, or the frame list of a command. Encryption
happens in the session layer. Readers decode the answer to a read. Which of them a program may rely on is decided
in programs.py and recorded in PROTOCOL.md.
"""

import enum
import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .errors import ReplyError
from .protocol import ProType, Reply, frame
from .values import (
    KELVIN_MAX,
    Kelvin,
    Percent,
    Rgb,
    SceneCode,
    Segments,
    ZoneState,
)


class Command(enum.IntEnum):
    POWER = 0x01
    BRIGHTNESS = 0x04
    MODE = 0x05
    ZONE = 0x36


class SubMode(enum.IntEnum):
    """First payload byte of a MODE command, which a MODE read also reports."""

    SCENE = 0x04
    COLOR = 0x15


@dataclass(frozen=True)
class ZoneFlags:
    """Payload of a ZONE command: three flags, sent as the bytes 0 or 1 in positional order.

    The lamp applies them relative to the previous zone frame, so every zone change starts from ZONE_BASELINE.
    What each triple lights from the baseline is recorded in PROTOCOL.md. No read reports the zone state.
    """

    flag0: bool
    flag1: bool
    flag2: bool

    def to_bytes(self) -> bytes:
        return bytes((int(self.flag0), int(self.flag1), int(self.flag2)))


# Flags are relative to the previous zone frame. A state is therefore always reached from ZONE_BASELINE.
ZONE_BASELINE = ZoneFlags(True, True, True)
ZONE_FLAGS: Mapping[ZoneState, ZoneFlags] = MappingProxyType(
    {
        ZoneState(center=True, ring=True): ZoneFlags(True, True, True),
        ZoneState(center=True, ring=False): ZoneFlags(True, False, False),
        ZoneState(center=False, ring=True): ZoneFlags(False, False, True),
    }
)

COLOR_TYPE = 0x01  # second payload byte of a color MODE command
COLOR_PADDING = bytes(5)  # unused bytes between the color and the segment mask
WHITE = Rgb(255, 255, 255)
KELVIN_STEP = 100
POWER_ON = b"\x01"
POWER_OFF = b"\x00"

_WARM_HUE = 0.08
_WARM_SATURATION_SPAN = 0.6


def power(on: bool) -> bytes:
    return frame(ProType.WRITE, Command.POWER, POWER_ON if on else POWER_OFF)


def brightness(percent: Percent) -> bytes:
    return frame(ProType.WRITE, Command.BRIGHTNESS, bytes((percent.value,)))


def color(rgb: Rgb, segments: Segments = Segments.ALL) -> bytes:
    """Color on `segments`. Raises ValueError for the empty set of segments."""
    payload = bytes((SubMode.COLOR, COLOR_TYPE)) + rgb.to_bytes() + COLOR_PADDING + segments.mask_bytes()
    return frame(ProType.WRITE, Command.MODE, payload)


def rounded_kelvin(kelvin: Kelvin) -> Kelvin:
    """The temperature a temperature frame carries: `kelvin` rounded to KELVIN_STEP."""
    return Kelvin(round(kelvin.value / KELVIN_STEP) * KELVIN_STEP)


def warm_rgb(kelvin: Kelvin) -> Rgb:
    """Approximate color of a white temperature. The lamp's own table is not known."""
    saturation = max(0.0, (KELVIN_MAX - kelvin.value) / KELVIN_MAX * _WARM_SATURATION_SPAN)
    return Rgb.from_hsv(_WARM_HUE, saturation, 1)


def temperature(kelvin: Kelvin, segments: Segments = Segments.ALL) -> bytes:
    """White at `kelvin` on `segments`. Raises ValueError for the empty set of segments.

    Observed: the ALL mask whitened both zones (L1); the mask FF FF FF whitened only the center (L2, L4)."""
    mask = segments.mask_bytes()
    payload = (
        bytes((SubMode.COLOR, COLOR_TYPE))
        + WHITE.to_bytes()
        + rounded_kelvin(kelvin).value.to_bytes(2, "big")
        + warm_rgb(kelvin).to_bytes()
        + mask
    )
    return frame(ProType.WRITE, Command.MODE, payload)


def zone_flags_frame(flags: ZoneFlags) -> bytes:
    return frame(ProType.WRITE, Command.ZONE, flags.to_bytes())


def zone_baseline() -> bytes:
    return zone_flags_frame(ZONE_BASELINE)


def zone_flag_frames(state: ZoneState) -> tuple[bytes, bytes]:
    """Baseline frame and the flags frame for `state`, in send order. Only meaningful while the lamp is powered on.

    Raises ValueError for the both-off state, which is a power-off rather than a flag sequence.
    """
    flags = ZONE_FLAGS.get(state)
    if flags is None:
        raise ValueError(f"no zone flags are known for center={state.center} ring={state.ring}")
    return (zone_baseline(), zone_flags_frame(flags))


def read(cmd: Command) -> bytes:
    return frame(ProType.READ, cmd)


def heartbeat() -> bytes:
    return read(Command.ZONE)


def scene_select(code: SceneCode) -> bytes:
    return frame(ProType.WRITE, Command.MODE, bytes((SubMode.SCENE, code.value & 0xFF, code.value >> 8, 0, 0)))


def _reader[T](decode: Callable[[Reply], T]) -> Callable[[Reply], T]:
    """Make `decode` raise ReplyError, whatever it rejects: a wrong reply or a value the lamp could not carry."""

    @functools.wraps(decode)
    def read_reply(reply: Reply) -> T:
        try:
            return decode(reply)
        except ValueError as exc:
            raise ReplyError(str(exc)) from exc

    return read_reply


def _expect_read(reply: Reply, cmd: Command) -> None:
    if reply.pro is not ProType.READ or reply.cmd != cmd:
        raise ValueError(f"expected a reply to a read of 0x{cmd:02x}, got {reply.pro.name} 0x{reply.cmd:02x}")


@_reader
def power_state(reply: Reply) -> bool:
    _expect_read(reply, Command.POWER)
    value = reply.payload[0]
    if value not in (0, 1):
        raise ValueError(f"power state must be 0 or 1, got {value}")
    return value == 1


@_reader
def brightness_of(reply: Reply) -> Percent:
    _expect_read(reply, Command.BRIGHTNESS)
    return Percent(reply.payload[0])


@dataclass(frozen=True)
class ColorMode:
    """The lamp reports color submode. `kelvin` is None when the reply's temperature field is zero.

    Observed on L2: a zero field after ALL and RING colors, the kelvin of the last temperature frame after a
    temperature. The reply carries no RGB, so it cannot tell one color from another.
    """

    kelvin: Kelvin | None


@dataclass(frozen=True)
class SceneMode:
    """The lamp reports scene submode with the code of the scene it last selected (observed on L2)."""

    code: SceneCode


ModeState = ColorMode | SceneMode


@_reader
def mode_state(reply: Reply) -> ModeState:
    """Decode a MODE read. Layouts: `15 hi lo` color (big-endian kelvin field), `04 lo hi` scene (little-endian code).

    Raises ReplyError for any other submode or a field the lamp could not carry.
    """
    _expect_read(reply, Command.MODE)
    submode = reply.payload[0]
    if submode == SubMode.COLOR:
        field = int.from_bytes(reply.payload[1:3], "big")
        return ColorMode(None if field == 0 else Kelvin(field))
    if submode == SubMode.SCENE:
        return SceneMode(SceneCode(int.from_bytes(reply.payload[1:3], "little")))
    raise ValueError(f"unknown mode submode 0x{submode:02x}")
