"""Scene and zone commands as programs, the reads that confirm a command, and the read of the lamp's whole state.

A program sends frames to a Session with the pauses the lamp needs, then ends with one read of the state its frames
set. It returns normally only if the lamp's answer satisfies the check. No program sends a read before its last frame,
and the heartbeat is never awaited, so an earlier frame cannot answer the confirming read. Each check proves only what
its reply shows (PROTOCOL.md, "Confirmation"): one that the state already matched before the frames were sent cannot
fail if the frames were dropped.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .errors import NotConfirmedError, ReplyError
from .frames import (
    ColorMode,
    Command,
    ModeState,
    SceneMode,
    brightness_of,
    mode_state,
    power,
    power_state,
    read,
    rounded_kelvin,
    zone,
    zone_baseline,
)
from .protocol import Reply
from .scenes import Scene, scene_frames
from .session import Session
from .values import Kelvin, Percent, SpeedLevel, ZoneState

Program = Callable[[Session], Awaitable[None]]

# Pacing of the scene upload, as it was observed working on the lamps. Other pauses were not tried: do not
# change these without a hardware check.
POWER_SETTLE = 0.3  # after power on, before the zone baseline
BASELINE_SETTLE = 0.3  # after the zone baseline, before the first upload packet
UPLOAD_GAP = 0.05  # after each upload packet
SELECT_SETTLE = 0.3  # after the last upload packet, before the select frame

FRAME_GAP = 0.15  # before a confirming read, and while a dark lamp wakes. Not verified on lamps.


@dataclass(frozen=True)
class Check:
    """Read `cmd` after the frames. The decoded answer must satisfy `accept`, or the command raises NotConfirmedError."""

    what: str
    cmd: Command
    decode: Callable[[Reply], Any]
    accept: Callable[[Any], bool]


def _decode[T](reply: Reply, what: str, decode: Callable[[Reply], T]) -> T:
    try:
        return decode(reply)
    except ReplyError as exc:
        raise NotConfirmedError(f"{what}: unreadable reply {reply.payload[:3].hex()} ({exc})") from exc


async def confirm(session: Session, check: Check) -> None:
    """Send the confirming read and judge the answer. A reply that does not decode is a NotConfirmedError too."""
    actual = _decode(await session.request(read(check.cmd)), check.what, check.decode)
    if not check.accept(actual):
        raise NotConfirmedError(f"{check.what}: the lamp reports {actual}")


@dataclass(frozen=True)
class LampState:
    """What the lamp reports about itself. `mode` is None when the MODE reply does not decode: power and brightness
    are still reported, and the caller keeps what it knew about the mode."""

    power: bool
    brightness: Percent
    mode: ModeState | None


async def read_state(session: Session) -> LampState:
    """Read power, brightness and mode, one request each in that order. A power or brightness reply that does not
    decode raises NotConfirmedError."""
    on = _decode(await session.request(read(Command.POWER)), "power", power_state)
    level = _decode(await session.request(read(Command.BRIGHTNESS)), "brightness", brightness_of)
    reply = await session.request(read(Command.MODE))
    try:
        mode: ModeState | None = mode_state(reply)
    except ReplyError:
        mode = None
    return LampState(on, level, mode)


def power_check(on: bool) -> Check:
    return Check(f"power {'on' if on else 'off'}", Command.POWER, power_state, lambda state: state == on)


def brightness_check(percent: Percent) -> Check:
    return Check(f"brightness {percent.value}%", Command.BRIGHTNESS, brightness_of, lambda value: value == percent)


def color_check() -> Check:
    """Color mode with a zero temperature field, as the lamp reports after a color. It proves the lamp is not in
    temperature or scene mode, not the color: one color reads the same as another."""
    return Check("color", Command.MODE, mode_state, lambda mode: mode == ColorMode(None))


def temperature_check(kelvin: Kelvin) -> Check:
    """Color mode with the exact kelvin sent (after rounding to the step)."""
    rounded = rounded_kelvin(kelvin)
    return Check(f"temperature {rounded.value} K", Command.MODE, mode_state, lambda mode: mode == ColorMode(rounded))


def scene_check(scene: Scene) -> Check:
    return Check(f"scene {scene.label}", Command.MODE, mode_state, lambda mode: mode == SceneMode(scene.code))


def zone_program(state: ZoneState) -> Program:
    """Power on, let the lamp settle, then send the zone baseline and the zone back to back.

    Going from center only to ring only, the lamp shows both zones for about a second whatever the pause
    (PROTOCOL.md, "Zones"). Only the power-on frame is confirmed: zones have no reading.
    """

    async def program(session: Session) -> None:
        await session.send_all([power(True)], POWER_SETTLE)
        await session.send(zone_baseline())
        await session.send_all([zone(state)], FRAME_GAP)
        await confirm(session, power_check(True))

    return program


def scene_program(scene: Scene, speed: SpeedLevel) -> Program:
    """Play a scene, at `speed` if it has speed, and confirm the scene code the lamp reports."""
    frames = scene_frames(scene, speed)

    async def program(session: Session) -> None:
        await session.send_all([power(True)], POWER_SETTLE)
        await session.send_all([zone_baseline()], BASELINE_SETTLE)
        await session.send_all(frames.packets, UPLOAD_GAP)
        await asyncio.sleep(SELECT_SETTLE)  # verified: the pause falls before the select frame, not after it
        await session.send_all([frames.select], FRAME_GAP)
        await confirm(session, scene_check(scene))

    return program
