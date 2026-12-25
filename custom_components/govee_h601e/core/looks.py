"""What a lit lamp looks like, and moving it from one look to another in steps.

The lamp has no known fade command, so a fade is a stream of ordinary brightness, color and temperature frames. Steps
follow the clock, not a counter: a slow link gets fewer steps, never a longer fade. Nothing waits for answers here;
`confirm_all` reads the result back.
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .frames import brightness, color, rounded_kelvin, temperature, warm_rgb
from .programs import FRAME_GAP, Check, color_check, confirm, temperature_check
from .session import Session
from .values import Kelvin, Percent, Rgb, Segments

# Gap between the frames of one command. The Govee app leaves 20 ms between frames (PROTOCOL.md, "Research notes").
WRITE_GAP = 0.02
# Gap after each frame of a fade: at most 28 frames per second and lamp, the rate of the animations (ANIM_FRAME_GAP).
FADE_GAP = 0.035
# The most time a fade makes up for when it takes over from one that was cut. Fades of a held button follow each other
# more closely than this; without a limit, taking over from a very slow fade would skip the start of the new one.
FADE_CATCH_UP = 0.5

Mode = Rgb | Kelvin

DIMMEST = Percent(1)


@dataclass(frozen=True)
class Look:
    """Brightness and color of a lamp. `mode` is None when it is not known or is a scene. A Kelvin is rounded to the
    lamp's step, so looks compare equal exactly when they send the same frames."""

    brightness: Percent
    mode: Mode | None

    def __post_init__(self) -> None:
        if isinstance(self.mode, Kelvin):
            object.__setattr__(self, "mode", rounded_kelvin(self.mode))


def mode_frame(mode: Mode) -> bytes:
    return temperature(mode) if isinstance(mode, Kelvin) else color(mode)


def mode_check(mode: Mode) -> Check:
    return temperature_check(mode) if isinstance(mode, Kelvin) else color_check(Segments.ALL)


def frames_between(old: Look, new: Look) -> list[bytes]:
    """The frames that turn `old` into `new`: none for what is already equal."""
    frames: list[bytes] = []
    if new.mode is not None and new.mode != old.mode:
        frames.append(mode_frame(new.mode))
    if new.brightness != old.brightness:
        frames.append(brightness(new.brightness))
    return frames


def _mix(start: int, end: int, progress: float) -> int:
    return round(start + (end - start) * progress)


def _mix_brightness(start: int, end: int, progress: float) -> int:
    """Steps of equal ratio look equal to the eye; equal differences would crawl at the top and leap at the bottom.
    There is no ratio from 0, so a start of 0 counts as 1."""
    start = max(start, 1)
    return round(start * (end / start) ** progress)


def _blend_mode(start: Mode | None, end: Mode | None, progress: float) -> Mode | None:
    if start is None or end is None or start == end:
        return end
    if isinstance(start, Kelvin) and isinstance(end, Kelvin):
        return Kelvin(_mix(start.value, end.value, progress))
    # The lamp has no state between a white and a color, so the white is approximated by a color on the way.
    a = warm_rgb(start) if isinstance(start, Kelvin) else start
    b = warm_rgb(end) if isinstance(end, Kelvin) else end
    return Rgb(_mix(a.r, b.r, progress), _mix(a.g, b.g, progress), _mix(a.b, b.b, progress))


def blend(start: Look, end: Look, progress: float) -> Look:
    """The look at `progress` (0..1) of the way. An unknown start color cannot be faded from: the end color applies."""
    return Look(
        Percent(_mix_brightness(start.brightness.value, end.brightness.value, progress)),
        _blend_mode(start.mode, end.mode, progress),
    )


async def fade(
    session: Session,
    start: Look,
    end: Look,
    duration: float,
    began: float,
    reached: Callable[[Look, float], None],
    overtaken: Callable[[], bool],
) -> bool:
    """Step the lamp from `start`, which it must already show, to `end`, on a clock that started at loop time `began`.
    `reached` gets each look once it is sent, with the loop time the look was due. The end is always sent in full.

    Stops, and returns False, when `overtaken` says so after a step; asking only then lets every fade make its step
    however quickly it is overtaken."""
    loop = asyncio.get_running_loop()
    shown = start
    while (now := loop.time()) < began + duration:
        look = blend(start, end, (now - began) / duration)
        frames = frames_between(shown, look)
        if frames:
            await session.send_all(frames, FADE_GAP)
            shown = look
            reached(look, now)
        else:
            await asyncio.sleep(FADE_GAP)
        if overtaken():
            return False
    await session.send_all(frames_between(start, end), WRITE_GAP)
    reached(end, now)
    return True


async def light_up(session: Session, frames: Sequence[bytes]) -> None:
    """Send `frames`, the first of which powers on a dark lamp, then send them again once it has had time to wake.
    The first round makes the lamp react at once; the second covers frames a waking lamp may have missed."""
    await session.send_all(frames, WRITE_GAP)
    if len(frames) > 1:
        await asyncio.sleep(FRAME_GAP)
        await session.send_all(frames[1:], WRITE_GAP)


async def confirm_all(session: Session, checks: Sequence[Check]) -> None:
    """Let the lamp settle, then read back each check in turn."""
    await asyncio.sleep(FRAME_GAP)
    for check in checks:
        await confirm(session, check)
