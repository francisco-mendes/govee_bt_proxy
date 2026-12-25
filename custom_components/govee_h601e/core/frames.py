"""Typed commands to wire frames, and typed readers for the lamp's answers. Pure: no Bluetooth, timing or sessions.

Builders return one sealed plaintext frame. Encryption happens in the session layer.
"""

import enum
import functools
from collections.abc import Callable
from dataclasses import dataclass

from .errors import ReplyError
from .protocol import ProType, Reply, frame
from .values import KELVIN_MAX, Kelvin, Percent, Rgb, SceneCode, ZoneState


class Command(enum.IntEnum):
    POWER = 0x01
    BRIGHTNESS = 0x04
    MODE = 0x05
    ZONE = 0x36


class SubMode(enum.IntEnum):
    """First payload byte of a MODE command, which a MODE read also reports."""

    SCENE = 0x04
    COLOR = 0x15


# The lamp applies zone flags relative to the previous zone frame, so every zone is reached from the baseline, which
# lights both. No read reports the zone.
_ZONE_FLAGS = {
    ZoneState.BOTH: b"\x01\x01\x01",
    ZoneState.CENTER: b"\x01\x00\x00",
    ZoneState.RING: b"\x00\x00\x01",
}

_COLOR_TYPE = 0x01  # second payload byte of a color MODE command
_COLOR_PADDING = bytes(5)  # unused bytes between the color and the segment mask
# Little-endian bit mask of the light segments: bits 0..5 are the ring, bits 6..13 the center. This is all of them.
# A temperature sent with the mask FF FF FF whitened only the center.
_ALL_SEGMENTS = b"\xff\x3f\x00"
_WHITE = Rgb(255, 255, 255)
_KELVIN_STEP = 100
_WARM_HUE = 0.08
_WARM_SATURATION_SPAN = 0.6


def power(on: bool) -> bytes:
    return frame(ProType.WRITE, Command.POWER, bytes((on,)))


def brightness(percent: Percent) -> bytes:
    return frame(ProType.WRITE, Command.BRIGHTNESS, bytes((percent.value,)))


def color(rgb: Rgb) -> bytes:
    payload = bytes((SubMode.COLOR, _COLOR_TYPE)) + rgb.to_bytes() + _COLOR_PADDING + _ALL_SEGMENTS
    return frame(ProType.WRITE, Command.MODE, payload)


def rounded_kelvin(kelvin: Kelvin) -> Kelvin:
    """The temperature a temperature frame carries: `kelvin` rounded to the lamp's step."""
    return Kelvin(round(kelvin.value / _KELVIN_STEP) * _KELVIN_STEP)


def warm_rgb(kelvin: Kelvin) -> Rgb:
    """Approximate color of a white temperature. The lamp's own table is not known."""
    saturation = max(0.0, (KELVIN_MAX - kelvin.value) / KELVIN_MAX * _WARM_SATURATION_SPAN)
    return Rgb.from_hsv(_WARM_HUE, saturation, 1)


def temperature(kelvin: Kelvin) -> bytes:
    payload = (
        bytes((SubMode.COLOR, _COLOR_TYPE))
        + _WHITE.to_bytes()
        + rounded_kelvin(kelvin).value.to_bytes(2, "big")
        + warm_rgb(kelvin).to_bytes()
        + _ALL_SEGMENTS
    )
    return frame(ProType.WRITE, Command.MODE, payload)


def zone(state: ZoneState) -> bytes:
    return frame(ProType.WRITE, Command.ZONE, _ZONE_FLAGS[state])


def zone_baseline() -> bytes:
    return zone(ZoneState.BOTH)


def read(cmd: Command) -> bytes:
    return frame(ProType.READ, cmd)


def heartbeat() -> bytes:
    return read(Command.ZONE)


def scene_select(code: SceneCode) -> bytes:
    return frame(ProType.WRITE, Command.MODE, bytes((SubMode.SCENE,)) + code.value.to_bytes(2, "little"))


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

    The field is zero after a color, and the kelvin of the last temperature frame after a temperature. The reply
    carries no RGB, so it cannot tell one color from another.
    """

    kelvin: Kelvin | None


@dataclass(frozen=True)
class SceneMode:
    """The lamp reports scene submode with the code of the scene it last selected."""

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
