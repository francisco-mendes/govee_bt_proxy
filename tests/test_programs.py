"""Programs and checks against a fake lamp: frame order, the verified pauses, and what each confirmation proves."""

import pytest

from custom_components.govee_h601e.core import frames
from custom_components.govee_h601e.core.errors import NoReplyError, NotConfirmedError
from custom_components.govee_h601e.core.frames import ColorMode, Command, SceneMode, SubMode, read
from custom_components.govee_h601e.core.programs import (
    Check,
    LampState,
    Program,
    brightness_check,
    color_check,
    confirm,
    power_check,
    read_state,
    scene_check,
    scene_program,
    temperature_check,
    zone_program,
)
from custom_components.govee_h601e.core.scenes import bundled_library, scene_frames
from custom_components.govee_h601e.core.values import Kelvin, Percent, Rgb, SceneCode, SpeedLevel, ZoneState
from tests.support import FakeLamp, open_session

TOLERANCE = 0.02
SCENES = {scene.label: scene for scene in bundled_library()}
RED = Rgb(255, 0, 0)
COLOR_MODE = bytes((SubMode.COLOR, 0, 0))
WHITE_4000 = bytes((SubMode.COLOR, 0x0F, 0xA0))


async def run(program: Program, lamp: FakeLamp) -> None:
    async with open_session(lamp) as session:
        await program(session)


async def test_a_scene_is_uploaded_with_the_verified_pauses() -> None:
    sent = scene_frames(SCENES["Wave"], SpeedLevel.FAST)
    lamp = FakeLamp()
    await run(scene_program(SCENES["Wave"], SpeedLevel.FAST), lamp)
    assert lamp.frames == [
        frames.power(True), frames.zone_baseline(), *sent.packets, sent.select, read(Command.MODE)
    ]  # fmt: skip
    times = [at for at, _ in lamp.writes]
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    # after power on, after the baseline, after each packet but the last, before the select frame
    expected = [0.3, 0.3, *[0.05] * (len(sent.packets) - 1), 0.05 + 0.3]
    assert all(gap >= pause - TOLERANCE for gap, pause in zip(gaps, expected)), gaps


async def test_a_zone_is_sent_back_to_back_with_the_baseline_after_the_lamp_settled() -> None:
    lamp = FakeLamp()
    await run(zone_program(ZoneState.CENTER), lamp)
    assert lamp.frames == [
        frames.power(True), frames.zone_baseline(), frames.zone(ZoneState.CENTER), read(Command.POWER)
    ]  # fmt: skip
    times = [at for at, _ in lamp.writes]
    assert times[1] - times[0] >= 0.3 - TOLERANCE
    assert times[2] - times[1] < TOLERANCE


async def test_a_zone_program_whose_power_frame_is_dropped_fails() -> None:
    with pytest.raises(NotConfirmedError, match="power on: the lamp reports False"):
        await run(zone_program(ZoneState.CENTER), FakeLamp(ignore_commands={Command.POWER}))


CHECKS = {
    "power": (frames.power(True), power_check(True)),
    "brightness": (frames.brightness(Percent(20)), brightness_check(Percent(20))),
    "color": (frames.color(RED), color_check()),
    "temperature": (frames.temperature(Kelvin(2749)), temperature_check(Kelvin(2749))),  # rounded to 2700 K
}


async def send_and_confirm(lamp: FakeLamp, frame: bytes, check: Check) -> None:
    async with open_session(lamp, request_timeout=0.1) as session:
        await session.send(frame)
        await confirm(session, check)


@pytest.mark.parametrize("name", CHECKS)
async def test_a_check_passes_when_the_frame_is_taken_and_fails_when_it_is_dropped(name: str) -> None:
    frame, check = CHECKS[name]
    await send_and_confirm(FakeLamp(), frame, check)
    with pytest.raises(NotConfirmedError):
        await send_and_confirm(FakeLamp(ignore_commands={frame[1]}), frame, check)


async def test_a_scene_is_confirmed_by_its_code_not_by_the_scene_mode() -> None:
    aurora, rainbow = SCENES["Aurora"], SCENES["Rainbow"]
    playing = bytes((SubMode.SCENE,)) + rainbow.code.value.to_bytes(2, "little")
    select, check = frames.scene_select(aurora.code), scene_check(aurora)
    await send_and_confirm(FakeLamp(mode=playing), select, check)
    with pytest.raises(NotConfirmedError, match="scene Aurora: the lamp reports SceneMode"):
        await send_and_confirm(FakeLamp(mode=playing, ignore_commands={Command.MODE}), select, check)


async def test_a_color_is_not_confirmed_by_a_temperature_nor_one_temperature_by_another() -> None:
    for name in ("color", "temperature"):
        with pytest.raises(NotConfirmedError):
            await send_and_confirm(FakeLamp(mode=WHITE_4000, ignore_commands={Command.MODE}), *CHECKS[name])


async def test_limit_a_dropped_color_passes_when_the_lamp_already_shows_a_color() -> None:
    """The reply carries no color, so the check cannot tell one color from another."""
    await send_and_confirm(FakeLamp(mode=COLOR_MODE, ignore_commands={Command.MODE}), *CHECKS["color"])


async def test_an_undecodable_answer_is_not_confirmed_and_names_the_payload() -> None:
    lamp = FakeLamp(mode=bytes((0x0A, 0, 0)), ignore_commands={Command.MODE})
    with pytest.raises(NotConfirmedError, match="unreadable reply 0a0000"):
        await send_and_confirm(lamp, *CHECKS["color"])


async def test_no_answer_to_the_confirming_read_is_a_no_reply_error() -> None:
    with pytest.raises(NoReplyError, match="no reply to READ 0x01"):
        await send_and_confirm(FakeLamp(answer_reads=False), *CHECKS["power"])


@pytest.mark.parametrize(
    ("payload", "mode"),
    [
        (WHITE_4000, ColorMode(Kelvin(4000))),
        (COLOR_MODE, ColorMode(None)),
        (bytes((SubMode.SCENE, 0x34, 0x12)), SceneMode(SceneCode(0x1234))),
        (bytes((0x0A, 0, 0)), None),  # undecodable: power and brightness are still reported
    ],
)
async def test_the_state_is_read_in_three_requests(payload: bytes, mode: object) -> None:
    lamp = FakeLamp(power=True, brightness=40, mode=payload)
    async with open_session(lamp) as session:
        assert await read_state(session) == LampState(True, Percent(40), mode)
    assert lamp.frames == [read(Command.POWER), read(Command.BRIGHTNESS), read(Command.MODE)]


async def test_an_undecodable_brightness_fails_the_read_of_the_state() -> None:
    async with open_session(FakeLamp(brightness=200)) as session:
        with pytest.raises(NotConfirmedError, match="brightness: unreadable reply"):
            await read_state(session)
