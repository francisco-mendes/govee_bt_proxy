"""Commands as programs: what to do with a Session. A Program is an async function of a Session.

A program chooses frames and the pauses between them, and states its own pacing with named constants.
It builds no protocol bytes itself. Every program ends with a request on its final frame, so a program
that returns normally has had its final command echoed by the lamp; otherwise it raises NoReplyError.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence

from .frames import (
    brightness,
    color,
    power,
    solid,
    speed_effect,
    temperature,
    zone_baseline,
    zone_flag_frames,
)
from .frames import SpeedEffect
from .scenes import Scene, scene_frames
from .session import Session
from .values import EffectSpeed, Kelvin, Percent, Rgb, Seconds, Segments, SpeedLevel, ZoneState

Program = Callable[[Session], Awaitable[None]]

# Pacing of the scene upload, as it was observed working on the lamps. Do not change without a
# hardware check: the lamp applies the scene only when these pauses are kept.
POWER_SETTLE = 0.3  # after power on, before the zone baseline
BASELINE_SETTLE = 0.3  # after the zone baseline, before the first upload packet
UPLOAD_GAP = 0.05  # after each upload packet
SELECT_SETTLE = 0.3  # after the last upload packet, before the select frame

ANIM_FRAME_GAP = 0.035  # about 28 frames per second
ANIM_LOOP_GAP = 0.02

_BLACK = Rgb(0, 0, 0)
_BREATHE_FLOOR = 0.03
_CHASE_LEVELS = (1, 0.5, 0.2, 0.05, 0.02, 0.02)
_RING_SEGMENTS = 6


async def send_confirmed(session: Session, frames: Sequence[bytes]) -> None:
    """Send all frames, and request the last one so that its echo is awaited."""
    *head, last = frames
    await session.send_all(head)
    await session.request(last)


def static(frames: Sequence[bytes]) -> Program:
    sent = tuple(frames)

    async def program(session: Session) -> None:
        await send_confirmed(session, sent)

    return program


def powered(frames: Sequence[bytes]) -> Program:
    """Power on, let the lamp settle, then send `frames`."""
    sent = tuple(frames)

    async def program(session: Session) -> None:
        await session.send_all([power(True)], gap=POWER_SETTLE)
        await send_confirmed(session, sent)

    return program


def power_program(on: bool) -> Program:
    return static([power(on)])


def brightness_program(percent: Percent) -> Program:
    return static([brightness(percent)])


def temperature_program(kelvin: Kelvin) -> Program:
    return static([temperature(kelvin)])


def color_program(rgb: Rgb, segments: Segments = Segments.ALL) -> Program:
    return static([color(rgb, segments)])


def solid_program(rgb: Rgb) -> Program:
    return static([solid(rgb)])


def speed_effect_program(kind: SpeedEffect, rgb: Rgb, speed: EffectSpeed) -> Program:
    return static([speed_effect(kind, rgb, speed)])


def zone_program(state: ZoneState) -> Program:
    """Set the center and ring zones. Both off is a power-off; otherwise power on, settle, then the flags."""
    if not state.center and not state.ring:
        return power_program(False)
    return powered(zone_flag_frames(state))


def scene_program(scene: Scene, speed: SpeedLevel | None = None) -> Program:
    """Play a scene. The frames are built here, so an unsupported scene is refused before any connect."""
    frames = scene_frames(scene, speed)

    async def program(session: Session) -> None:
        await session.send_all([power(True)], gap=POWER_SETTLE)
        await session.send_all([zone_baseline()], gap=BASELINE_SETTLE)
        await session.send_all(frames.packets, gap=UPLOAD_GAP)
        await session.pause(SELECT_SETTLE)
        await session.request(frames.select)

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
    """Stream ring frames for `duration`. Only the last frame is echo-checked."""

    async def program(session: Session) -> None:
        dark_center = color(_BLACK, Segments.CENTER)
        await session.send(dark_center)  # the center panel stays dark while the ring animates
        last = dark_center
        loop = asyncio.get_running_loop()
        start = loop.time()
        while (elapsed := loop.time() - start) < duration.value:
            for frame in tick(elapsed):
                await session.send(frame)
                last = frame
                await session.pause(ANIM_FRAME_GAP)
            await session.pause(ANIM_LOOP_GAP)
        await session.request(last)

    return program


def breathe_program(rgb: Rgb, duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: breathe_frames(rgb, elapsed, period.value), duration)


def chase_program(rgb: Rgb, duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: chase_frames(rgb, elapsed, period.value), duration)


def rainbow_program(duration: Seconds, period: Seconds) -> Program:
    return _animate(lambda elapsed: rainbow_frames(elapsed, period.value), duration)
