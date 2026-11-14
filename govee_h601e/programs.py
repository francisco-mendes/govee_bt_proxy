"""Commands as programs: what to send to a Session, in what order, with what pauses, and what the lamp must read back.

A program chooses frames and states its own pacing with named constants. It builds no protocol bytes itself.

Confirmation. Every program ends with one read (proType 0xAA) of the state its frames set. The program returns
normally only if the lamp answered that read and the answer satisfies the program's check. No program sends a
read before its last frame, and the heartbeat is never awaited, so an earlier frame cannot answer the confirming
read. Each check proves only what its reply layout shows (see the constructors below and PROTOCOL.md,
"Confirmation"). A check that the state already matched before the frames were sent cannot fail if the frames
were dropped; the tests name those cases.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import NotConfirmedError, ReplyError
from .frames import (
    Command,
    ColorMode,
    ModeState,
    RingEffect,
    SceneMode,
    brightness,
    brightness_of,
    color,
    mode_state,
    power,
    power_state,
    read,
    ring_effect,
    rounded_kelvin,
    solid,
    temperature,
    zone_baseline,
    zone_flag_frames,
)
from .protocol import Reply
from .scenes import Scene, SceneFrames, scene_frames
from .session import Session
from .values import Kelvin, Percent, Rgb, Seconds, Segments, SpeedByte, SpeedLevel, ZoneState

Program = Callable[[Session], Awaitable[None]]

# Pacing of the scene upload, as it was observed working on the lamps. Do not change without a
# hardware check: the lamp applies the scene only when these pauses are kept.
POWER_SETTLE = 0.3  # after power on, before the zone baseline
BASELINE_SETTLE = 0.3  # after the zone baseline, before the first upload packet
UPLOAD_GAP = 0.05  # after each upload packet
SELECT_SETTLE = 0.3  # after the last upload packet, before the select frame

# Gap between the frames of an ordinary command, and before its confirming read. Not verified on lamps.
FRAME_GAP = 0.15
ANIM_FRAME_GAP = 0.035  # about 28 frames per second
ANIM_LOOP_GAP = 0.02

_BLACK = Rgb(0, 0, 0)
_BREATHE_FLOOR = 0.03
_CHASE_LEVELS = (1, 0.5, 0.2, 0.05, 0.02, 0.02)
_RING_SEGMENTS = 6
_COLOR_CHECKED_MASKS = (Segments.ALL, Segments.RING)


@dataclass(frozen=True)
class Readback[T]:
    """Read `cmd` after the frames. The decoded answer must satisfy `accept`, or the program raises NotConfirmedError."""

    what: str
    cmd: Command
    decode: Callable[[Reply], T]
    accept: Callable[[T], bool]


@dataclass(frozen=True)
class Answer:
    """Read `cmd` after the frames. The reply must decode; its value is not compared."""

    what: str
    cmd: Command
    decode: Callable[[Reply], object]


Check = Readback[Any] | Answer


def _decode[T](reply: Reply, what: str, decode: Callable[[Reply], T]) -> T:
    """Decode `reply`. A reply that does not decode is a NotConfirmedError naming what was read."""
    try:
        return decode(reply)
    except ReplyError as exc:
        raise NotConfirmedError(f"{what}: unreadable reply {reply.payload[:3].hex()} ({exc})") from exc


async def confirm(session: Session, check: Check) -> None:
    """Send the confirming read and judge the answer. A reply that does not decode is a NotConfirmedError too."""
    actual = _decode(await session.request(read(check.cmd)), check.what, check.decode)
    if isinstance(check, Readback) and not check.accept(actual):
        raise NotConfirmedError(f"{check.what}: the lamp reports {actual}")


@dataclass(frozen=True)
class LampState:
    """What the lamp reports about itself: power, brightness, and its mode (color submode or scene).

    `mode` is None when the MODE reply does not decode: power and brightness are still reported, and the caller
    keeps what it knew about the mode.
    """

    power: bool
    brightness: Percent
    mode: ModeState | None


async def read_state(session: Session) -> LampState:
    """Read power, brightness and mode, one request each in that order. Sends no write.

    Raises like any request when the lamp does not answer. A power or brightness reply that does not decode raises
    NotConfirmedError; an undecodable mode reply gives `mode=None` instead.
    """
    on = _decode(await session.request(read(Command.POWER)), "power", power_state)
    level = _decode(await session.request(read(Command.BRIGHTNESS)), "brightness", brightness_of)
    try:
        mode: ModeState | None = _decode(await session.request(read(Command.MODE)), "mode", mode_state)
    except NotConfirmedError:
        mode = None
    return LampState(on, level, mode)


def power_check(on: bool) -> Readback[bool]:
    """Power state. Proves the power frame took effect when the lamp was in the other state."""
    return Readback(f"power {'on' if on else 'off'}", Command.POWER, power_state, lambda state: state == on)


def brightness_check(percent: Percent) -> Readback[Percent]:
    """Brightness. Proves the brightness frame took effect when the lamp was at another value."""
    return Readback(
        f"brightness {percent.value}%", Command.BRIGHTNESS, brightness_of, lambda value: value == percent
    )


def color_check(segments: Segments) -> Readback[ModeState]:
    """Color mode with a zero temperature field: the mode after an ALL or RING color (observed on L2).

    It proves the lamp is in color mode, not temperature or scene mode. It does not prove the color: one color
    reads the same as another. Other masks were not observed, so they are checked with color_submode_check.
    """
    if segments not in _COLOR_CHECKED_MASKS:
        return color_submode_check()
    return Readback(
        "color",
        Command.MODE,
        mode_state,
        lambda mode: isinstance(mode, ColorMode) and mode.kelvin is None,
    )


def color_submode_check() -> Readback[ModeState]:
    """Color submode with any temperature field. Proves only the submode: temperature frames also report it.

    Used for animations (their frames take segment masks that were not observed) and for the two-frame sequences,
    whose reply after the mixed sequence has not been probed.
    """
    return Readback("color mode", Command.MODE, mode_state, lambda mode: isinstance(mode, ColorMode))


def temperature_check(kelvin: Kelvin) -> Readback[ModeState]:
    """Color mode with the exact kelvin sent (after rounding to the step). Proves that temperature, not color."""
    rounded = rounded_kelvin(kelvin)
    expected = ColorMode(rounded)
    return Readback(
        f"temperature {rounded.value} K",
        Command.MODE,
        mode_state,
        lambda mode: mode == expected,
    )


def scene_check(scene: Scene) -> Readback[ModeState]:
    """Scene mode with the scene's code. Proves the scene named by its code was selected, not another scene."""
    expected = SceneMode(scene.code)
    return Readback(f"scene {scene.label}", Command.MODE, mode_state, lambda mode: mode == expected)


def power_answer() -> Answer:
    """Power read answered, value not compared. For commands with no reading of their own (DIY effects, raw zones)."""
    return Answer("power (answer only)", Command.POWER, power_state)


def static(frames: Sequence[bytes], check: Check) -> Program:
    """Send `frames` with FRAME_GAP after each, then confirm."""
    sent = tuple(frames)

    async def program(session: Session) -> None:
        await session.send_all(sent, FRAME_GAP)
        await confirm(session, check)

    return program


async def _power_on(session: Session) -> None:
    await session.send_all([power(True)], POWER_SETTLE)


def powered(frames: Sequence[bytes], check: Check) -> Program:
    """Power on, let the lamp settle, send `frames` with FRAME_GAP after each, then confirm."""
    sent = tuple(frames)

    async def program(session: Session) -> None:
        await _power_on(session)
        await session.send_all(sent, FRAME_GAP)
        await confirm(session, check)

    return program


def power_program(on: bool) -> Program:
    return static([power(on)], power_check(on))


def brightness_program(percent: Percent) -> Program:
    return static([brightness(percent)], brightness_check(percent))


def temperature_program(kelvin: Kelvin) -> Program:
    return static([temperature(kelvin)], temperature_check(kelvin))


def color_program(rgb: Rgb, segments: Segments = Segments.ALL) -> Program:
    return static([color(rgb, segments)], color_check(segments))


def center_temperature_then_ring_color_program(kelvin: Kelvin, rgb: Rgb) -> Program:
    """Two frames verified on L2: center temperature, then ring color. The reply after them is unprobed."""
    return static([temperature(kelvin, Segments.CENTER), color(rgb, Segments.RING)], color_submode_check())


def ring_temperature_then_center_color_program(kelvin: Kelvin, rgb: Rgb) -> Program:
    """Two frames verified on L2: ring temperature, then center color. The reply after them is unprobed."""
    return static([temperature(kelvin, Segments.RING), color(rgb, Segments.CENTER)], color_submode_check())


def solid_program(rgb: Rgb) -> Program:
    return static([solid(rgb)], power_answer())


def ring_effect_program(kind: RingEffect, rgb: Rgb, speed: SpeedByte) -> Program:
    return static([ring_effect(kind, rgb, speed)], power_answer())


def zone_program(state: ZoneState) -> Program:
    """Set the center and ring zones. Both off is a power-off; otherwise power on, settle, then the baseline and
    the flags back to back.

    Going from center only to ring only, the lamp shows both zones for about a second whatever the pause (pause
    varied on L2; see PROTOCOL.md "Zones").
    Only the power-on frame is confirmed. Zone flags have no reading, so a lamp that drops them still passes.
    """
    if not state.center and not state.ring:
        return power_program(False)
    baseline, flags = zone_flag_frames(state)

    async def program(session: Session) -> None:
        await _power_on(session)
        await session.send(baseline)
        await session.send_all([flags], FRAME_GAP)
        await confirm(session, power_check(True))

    return program


def scene_program(scene: Scene, speed: SpeedLevel | None = None) -> Program:
    """Play a scene and confirm the scene code the lamp reports. Frames are built here, so an unsupported scene
    is refused before any connect."""
    frames: SceneFrames = scene_frames(scene, speed)

    async def program(session: Session) -> None:
        await _power_on(session)
        await session.send_all([zone_baseline()], BASELINE_SETTLE)
        await session.send_all(frames.packets, UPLOAD_GAP)
        await asyncio.sleep(SELECT_SETTLE)  # verified: the pause falls before the select frame, not after it
        await session.send_all([frames.select], FRAME_GAP)
        await confirm(session, scene_check(scene))

    return program


def breathe_frames(rgb: Rgb, elapsed: float, period: float) -> list[bytes]:
    level = max(_BREATHE_FLOOR, (1 - math.cos(elapsed * 2 * math.pi / period)) / 2)
    return [color(rgb.scaled(level), Segments.RING)]


def chase_frames(rgb: Rgb, elapsed: float, period: float) -> list[bytes]:
    head = int(elapsed / period * _RING_SEGMENTS) % _RING_SEGMENTS
    return [
        color(rgb.scaled(_CHASE_LEVELS[(head - index) % _RING_SEGMENTS]), Segments.ring_segment(index))
        for index in range(_RING_SEGMENTS)
    ]


def rainbow_frames(elapsed: float, period: float) -> list[bytes]:
    return [
        color(
            Rgb.from_hsv((elapsed / period + index / _RING_SEGMENTS) % 1, 1, 1),
            Segments.ring_segment(index),
        )
        for index in range(_RING_SEGMENTS)
    ]


def _animate(tick: Callable[[float], list[bytes]], duration: Seconds) -> Program:
    """Stream ring frames for `duration`, then confirm the color submode. Frames are not awaited one by one."""

    async def program(session: Session) -> None:
        await session.send(color(_BLACK, Segments.CENTER))  # the center panel stays dark while the ring animates
        loop = asyncio.get_running_loop()
        start = loop.time()
        while (elapsed := loop.time() - start) < duration.value:
            for frame in tick(elapsed):
                await session.send(frame)
                await asyncio.sleep(ANIM_FRAME_GAP)
            await asyncio.sleep(ANIM_LOOP_GAP)
        await confirm(session, color_submode_check())

    return program


def breathe_program(rgb: Rgb, duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: breathe_frames(rgb, elapsed, period.value), duration)


def chase_program(rgb: Rgb, duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: chase_frames(rgb, elapsed, period.value), duration)


def rainbow_program(duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: rainbow_frames(elapsed, period.value), duration)

