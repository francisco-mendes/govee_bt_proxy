"""Programs against FakeLamp: frame order, the verified pacing, what each confirmation proves, and the animation
frame builders at fixed times.

Each confirmation is tested twice where it can be: once where the frames are applied (must pass), and once from a
start state that the check does not already match, with the frames dropped (must raise NotConfirmedError). A few
tests pin the limits: a check whose state was already reached passes even with the frames dropped.
"""

import asyncio
import unittest

import support  # noqa: F401
from support import SCENE_AT_START, FakeLamp, fast_session, fast_timing
from govee_h601e import frames, programs
from govee_h601e.errors import NoReplyError, NotConfirmedError, ReplyError, SceneError
from govee_h601e.frames import ColorMode, Command, RingEffect, SceneMode, SubMode, power, read
from govee_h601e.programs import (
    BASELINE_SETTLE,
    POWER_SETTLE,
    SELECT_SETTLE,
    UPLOAD_GAP,
    breathe_frames,
    breathe_program,
    center_temperature_then_ring_color_program,
    chase_frames,
    rainbow_frames,
    ring_temperature_then_center_color_program,
)
from govee_h601e.scenes import bundled_library, find, scene_frames
from govee_h601e.values import Kelvin, Percent, Rgb, SceneCode, Seconds, Segments, SpeedByte, SpeedLevel, ZoneState

TOLERANCE = 0.02
OFF = ZoneState(center=False, ring=False)
CENTER_ONLY = ZoneState(center=True, ring=False)
MODE_READ = read(Command.MODE)
POWER_READ = read(Command.POWER)
BRIGHTNESS_READ = read(Command.BRIGHTNESS)


def _gaps(lamp: FakeLamp) -> list[float]:
    return [later[0] - earlier[0] for earlier, later in zip(lamp.writes, lamp.writes[1:])]


def _scene(name: str):  # type: ignore[no-untyped-def]
    return find(bundled_library(), name)


def _scene_payload(name: str) -> bytes:
    """The MODE payload the lamp reports after `name` is selected (observed layout: 04 code little-endian)."""
    return bytes((SubMode.SCENE,)) + _scene(name).code.value.to_bytes(2, "little")


async def _run(program: programs.Program, lamp: FakeLamp, timing=None) -> None:  # type: ignore[no-untyped-def]
    async with fast_session(lamp, timing=timing) as session:
        await program(session)


class ScenePacing(unittest.IsolatedAsyncioTestCase):
    async def test_upload_sequence_and_verified_pauses(self) -> None:
        wave = _scene("Wave")
        sent = scene_frames(wave)
        lamp = FakeLamp()
        await _run(programs.scene_program(wave), lamp)
        self.assertEqual(lamp.frames, [power(True), frames.zone_baseline(), *sent.packets, sent.select, MODE_READ])

        times = [t for t, _ in lamp.writes]
        power_to_baseline = times[1] - times[0]
        baseline_to_first_packet = times[2] - times[1]
        packets = times[2 : 2 + len(sent.packets)]
        packet_gaps = [b - a for a, b in zip(packets, packets[1:])]
        last_packet = 1 + len(sent.packets)
        last_packet_to_select = times[last_packet + 1] - times[last_packet]

        self.assertGreaterEqual(power_to_baseline, POWER_SETTLE - TOLERANCE)
        self.assertGreaterEqual(baseline_to_first_packet, BASELINE_SETTLE - TOLERANCE)
        self.assertTrue(all(gap >= UPLOAD_GAP - TOLERANCE for gap in packet_gaps), packet_gaps)
        self.assertGreaterEqual(last_packet_to_select, UPLOAD_GAP + SELECT_SETTLE - TOLERANCE)

    async def test_scene_switch_is_confirmed_by_the_selected_code(self) -> None:
        lamp = FakeLamp(mode=_scene_payload("Rainbow"))
        await _run(programs.scene_program(_scene("Aurora")), lamp)
        self.assertEqual(lamp.mode, _scene_payload("Aurora"))

    async def test_a_dropped_scene_select_leaves_the_previous_scene_and_fails(self) -> None:
        # Rainbow is playing; the Aurora select is dropped. The old check (scene submode) would pass here.
        lamp = FakeLamp(mode=_scene_payload("Rainbow"), ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "scene Aurora: the lamp reports SceneMode"):
            await _run(programs.scene_program(_scene("Aurora")), lamp)

    async def test_a_scene_reply_with_a_color_submode_fails(self) -> None:
        lamp = FakeLamp(read_payloads={Command.MODE: bytes((SubMode.COLOR, 0, 0))})
        with self.assertRaisesRegex(NotConfirmedError, "scene Wave"):
            await _run(programs.scene_program(_scene("Wave")), lamp)

    def test_unsupported_speed_is_refused_when_the_program_is_built(self) -> None:
        with self.assertRaisesRegex(SceneError, "does not support speed"):
            programs.scene_program(_scene("Deep sea"), SpeedLevel.FAST)


class PoweredSequences(unittest.IsolatedAsyncioTestCase):
    async def test_zone_program_settles_after_power_on(self) -> None:
        state = ZoneState(center=True, ring=False)
        lamp = FakeLamp()
        await _run(programs.zone_program(state), lamp)
        self.assertEqual(lamp.frames, [power(True), *frames.zone_flag_frames(state), POWER_READ])
        gaps = _gaps(lamp)
        self.assertGreaterEqual(gaps[0], POWER_SETTLE - TOLERANCE)
        self.assertLess(gaps[1], TOLERANCE)  # baseline and flags back to back (PROTOCOL.md "Zones")

    async def test_zone_program_both_off_is_power_off_and_confirmed(self) -> None:
        lamp = FakeLamp(power=True)
        await _run(programs.zone_program(OFF), lamp)
        self.assertEqual(lamp.frames, [power(False), POWER_READ])
        self.assertFalse(lamp.power)

    async def test_a_dropped_power_frame_fails_the_zone_program(self) -> None:
        lamp = FakeLamp(ignore_commands={Command.POWER})
        with self.assertRaisesRegex(NotConfirmedError, "power on: the lamp reports False"):
            await _run(programs.zone_program(CENTER_ONLY), lamp)

    async def test_pinned_limit_dropped_zone_flags_still_pass(self) -> None:
        # The zone flags have no reading. The power frame is applied, so the program passes whatever the zone is.
        lamp = FakeLamp(ignore_commands={Command.ZONE})
        await _run(programs.zone_program(CENTER_ONLY), lamp)
        self.assertTrue(lamp.power)

    async def test_powered_sequence_settles_then_confirms_color(self) -> None:
        lamp = FakeLamp()
        await _run(programs.powered([frames.color(Rgb(1, 2, 3))], programs.color_check(Segments.ALL)), lamp)
        self.assertEqual(lamp.frames, [power(True), frames.color(Rgb(1, 2, 3)), MODE_READ])
        self.assertGreaterEqual(_gaps(lamp)[0], POWER_SETTLE - TOLERANCE)


class ConfirmationRules(unittest.IsolatedAsyncioTestCase):
    async def test_power_read_that_disagrees_with_the_frame_fails(self) -> None:
        lamp = FakeLamp(read_payloads={Command.POWER: bytes((0,))})
        with self.assertRaisesRegex(NotConfirmedError, "power on: the lamp reports False"):
            await _run(programs.power_program(True), lamp)

    async def test_dropped_power_frame_is_not_confirmed(self) -> None:
        lamp = FakeLamp(ignore_commands={Command.POWER})
        with self.assertRaisesRegex(NotConfirmedError, "power on"):
            await _run(programs.power_program(True), lamp)

    async def test_dropped_brightness_frame_is_not_confirmed(self) -> None:
        lamp = FakeLamp(brightness=77, ignore_commands={Command.BRIGHTNESS})
        with self.assertRaisesRegex(NotConfirmedError, "brightness 20%: the lamp reports Percent"):
            await _run(programs.brightness_program(Percent(20)), lamp)

    async def test_applied_brightness_is_confirmed(self) -> None:
        lamp = FakeLamp(brightness=77)
        await _run(programs.brightness_program(Percent(20)), lamp)
        self.assertEqual(lamp.frames, [frames.brightness(Percent(20)), BRIGHTNESS_READ])

    async def test_dropped_color_frame_from_scene_mode_is_not_confirmed(self) -> None:
        lamp = FakeLamp(ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "color: the lamp reports SceneMode"):
            await _run(programs.color_program(Rgb(255, 0, 0)), lamp)

    async def test_pinned_limit_color_from_a_color_state_passes_even_if_dropped(self) -> None:
        # The lamp already reports a zero temperature field. The check cannot tell the frame was dropped.
        lamp = FakeLamp(mode=bytes((SubMode.COLOR, 0, 0)), ignore_commands={Command.MODE})
        await _run(programs.color_program(Rgb(0, 0, 255)), lamp)

    async def test_pinned_limit_one_color_reads_the_same_as_another(self) -> None:
        first, second = FakeLamp(), FakeLamp()
        await _run(programs.color_program(Rgb(1, 2, 3)), first)
        await _run(programs.color_program(Rgb(250, 0, 0)), second)
        self.assertEqual(first.mode, second.mode, "the color reply carries no color; the check cannot tell them apart")

    async def test_temperature_reports_the_exact_kelvin_sent(self) -> None:
        lamp = FakeLamp()
        await _run(programs.temperature_program(Kelvin(2700)), lamp)
        self.assertEqual(lamp.mode, bytes((SubMode.COLOR, 0x0A, 0x8C)))

    async def test_temperature_is_rounded_before_it_is_checked(self) -> None:
        lamp = FakeLamp()
        await _run(programs.temperature_program(Kelvin(2749)), lamp)
        self.assertEqual(lamp.mode, bytes((SubMode.COLOR, 0x0A, 0x8C)))  # 2749 K rounds to 2700 K on the wire

    async def test_dropped_temperature_frame_is_not_confirmed(self) -> None:
        lamp = FakeLamp(ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "temperature 2700 K"):
            await _run(programs.temperature_program(Kelvin(2700)), lamp)

    async def test_pinned_limit_the_same_temperature_already_set_passes_even_if_dropped(self) -> None:
        lamp = FakeLamp(mode=bytes((SubMode.COLOR, 0x0F, 0xA0)), ignore_commands={Command.MODE})
        await _run(programs.temperature_program(Kelvin(4000)), lamp)

    async def test_a_different_temperature_from_the_same_state_is_not_confirmed(self) -> None:
        lamp = FakeLamp(mode=bytes((SubMode.COLOR, 0x0F, 0xA0)), ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "temperature 2700 K"):
            await _run(programs.temperature_program(Kelvin(2700)), lamp)

    async def test_two_frame_sequence_is_confirmed_only_as_color_submode(self) -> None:
        lamp = FakeLamp()
        await _run(center_temperature_then_ring_color_program(Kelvin(2700), Rgb(255, 128, 0)), lamp)
        self.assertEqual(lamp.frames[-1], MODE_READ)
        dropped = FakeLamp(ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "color mode: the lamp reports SceneMode"):
            await _run(ring_temperature_then_center_color_program(Kelvin(2700), Rgb(255, 0, 255)), dropped)

    async def test_pinned_limit_a_temperature_submode_also_passes_the_color_submode_check(self) -> None:
        # Temperature frames report the same submode, so the sequence check cannot tell them apart.
        lamp = FakeLamp(mode=bytes((SubMode.COLOR, 0x0A, 0x8C)), ignore_commands={Command.MODE})
        await _run(center_temperature_then_ring_color_program(Kelvin(4000), Rgb(1, 2, 3)), lamp)

    async def test_undecodable_reply_is_a_not_confirmed_error_with_the_payload(self) -> None:
        lamp = FakeLamp(read_payloads={Command.MODE: bytes((0x0A, 0, 0))})
        with self.assertRaises(NotConfirmedError) as caught:
            await _run(programs.color_program(Rgb(1, 2, 3)), lamp)
        self.assertIn("unreadable reply 0a0000", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, ReplyError)

    async def test_undecodable_power_reply_is_a_not_confirmed_error(self) -> None:
        lamp = FakeLamp(read_payloads={Command.POWER: bytes((7,))})
        with self.assertRaisesRegex(NotConfirmedError, "unreadable reply 07"):
            await _run(programs.power_program(True), lamp)

    async def test_no_answer_to_the_confirming_read_fails_the_program(self) -> None:
        lamp = FakeLamp(answer_reads=False)
        with self.assertRaisesRegex(NoReplyError, "no reply to READ 0x01"):
            await _run(programs.power_program(True), lamp, timing=fast_timing(request_timeout=0.05))

    async def test_an_answer_within_the_request_timeout_confirms(self) -> None:
        lamp = FakeLamp(echo_delay=0.3)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await _run(programs.power_program(True), lamp)
        self.assertGreaterEqual(loop.time() - started, 0.25, "the program waited for the read's answer")

    async def test_ring_effects_are_confirmed_only_as_answered(self) -> None:
        lamp = FakeLamp()
        await _run(programs.solid_program(Rgb(1, 2, 3)), lamp)
        await _run(programs.ring_effect_program(RingEffect.CHASE, Rgb(1, 2, 3), SpeedByte(7)), lamp)
        self.assertEqual(
            lamp.frames,
            [
                frames.solid(Rgb(1, 2, 3)),
                POWER_READ,
                frames.ring_effect(RingEffect.CHASE, Rgb(1, 2, 3), SpeedByte(7)),
                POWER_READ,
            ],
        )

    async def test_pinned_limit_a_dropped_ring_effect_still_passes(self) -> None:
        # No reading shows the effect. The program passes; the effect is checked by eye.
        lamp = FakeLamp(ignore_commands={Command.DIY})
        await _run(programs.solid_program(Rgb(1, 2, 3)), lamp)

    async def test_animation_whose_frames_are_dropped_is_not_confirmed(self) -> None:
        # The mode frames are dropped: neither applied nor echoed. Other echoes arriving late cannot confirm them,
        # so the color-mode read still reports scene mode.
        lamp = FakeLamp(echo_delay=0.3, ignore_commands={Command.MODE})
        with self.assertRaisesRegex(NotConfirmedError, "color mode: the lamp reports SceneMode"):
            await _run(breathe_program(Rgb(0, 0, 255), Seconds(0.1), Seconds(1)), lamp)
        self.assertGreater(len(lamp.writes), 2, "the frames were sent; the lamp did not take them")

    async def test_animation_that_the_lamp_takes_is_confirmed(self) -> None:
        lamp = FakeLamp()
        await _run(programs.chase_program(Rgb(0, 0, 255), Seconds(0.15), Seconds(1)), lamp)
        self.assertGreater(len(lamp.writes), 6)
        self.assertEqual(lamp.frames[0], frames.color(Rgb(0, 0, 0), Segments.CENTER))
        self.assertEqual(lamp.frames[-1], MODE_READ)

    async def test_every_program_ends_with_one_read_and_sends_no_other(self) -> None:
        # The confirming read's key cannot be answered by an earlier frame: no earlier frame is a read.
        cases = {
            "power": programs.power_program(True),
            "brightness": programs.brightness_program(Percent(5)),
            "temperature": programs.temperature_program(Kelvin(4000)),
            "color": programs.color_program(Rgb(1, 2, 3), Segments.RING),
            "solid": programs.solid_program(Rgb(1, 2, 3)),
            "ring effect": programs.ring_effect_program(RingEffect.BREATHE, Rgb(1, 2, 3), SpeedByte(1)),
            "zone": programs.zone_program(CENTER_ONLY),
            "zone off": programs.zone_program(OFF),
            "scene": programs.scene_program(_scene("Wave"), SpeedLevel.FAST),
            "center then ring": center_temperature_then_ring_color_program(Kelvin(2700), Rgb(1, 2, 3)),
            "ring then center": ring_temperature_then_center_color_program(Kelvin(2700), Rgb(1, 2, 3)),
            "breathe": breathe_program(Rgb(1, 2, 3), Seconds(0.05), Seconds(1)),
        }
        for label, program in cases.items():
            lamp = FakeLamp()
            await _run(program, lamp)
            reads = [plain for plain in lamp.frames if plain[0] == 0xAA]
            with self.subTest(program=label):
                self.assertEqual(len(reads), 1)
                self.assertEqual(lamp.frames[-1], reads[0])


class TwoFrameSequences(unittest.IsolatedAsyncioTestCase):
    async def test_center_temperature_then_ring_color(self) -> None:
        lamp = FakeLamp()
        await _run(center_temperature_then_ring_color_program(Kelvin(2700), Rgb(255, 128, 0)), lamp)
        self.assertEqual(
            lamp.frames,
            [
                frames.temperature(Kelvin(2700), Segments.CENTER),
                frames.color(Rgb(255, 128, 0), Segments.RING),
                MODE_READ,
            ],
        )

    async def test_ring_temperature_then_center_color(self) -> None:
        lamp = FakeLamp()
        await _run(ring_temperature_then_center_color_program(Kelvin(2700), Rgb(255, 0, 255)), lamp)
        self.assertEqual(
            lamp.frames,
            [
                frames.temperature(Kelvin(2700), Segments.RING),
                frames.color(Rgb(255, 0, 255), Segments.CENTER),
                MODE_READ,
            ],
        )


class AnimationFramesAtFixedTimes(unittest.TestCase):
    def test_breathe_floor_and_peak(self) -> None:
        full = Rgb(200, 100, 50)
        (at_zero,) = breathe_frames(full, 0.0, 4.0)
        (at_peak,) = breathe_frames(full, 2.0, 4.0)
        self.assertEqual(at_zero, frames.color(full.scaled(0.03), Segments.RING))
        self.assertEqual(at_peak, frames.color(full, Segments.RING))

    def test_chase_head_moves_one_segment_per_sixth_of_the_period(self) -> None:
        rgb = Rgb(200, 200, 200)
        head_frames = chase_frames(rgb, 0.0, 6.0)
        self.assertEqual(head_frames[0], frames.color(rgb, Segments.ring_segment(0)))
        self.assertEqual(head_frames[1], frames.color(rgb.scaled(0.02), Segments.ring_segment(1)))
        later = chase_frames(rgb, 1.0, 6.0)
        self.assertEqual(later[1], frames.color(rgb, Segments.ring_segment(1)))

    def test_rainbow_at_time_zero_is_red_then_green_then_blue_around_the_ring(self) -> None:
        first = rainbow_frames(0.0, 4.0)
        self.assertEqual(first[0], frames.color(Rgb(255, 0, 0), Segments.ring_segment(0)))
        self.assertEqual(first[2], frames.color(Rgb(0, 255, 0), Segments.ring_segment(2)))
        self.assertEqual(first[4], frames.color(Rgb(0, 0, 255), Segments.ring_segment(4)))

    def test_rainbow_hue_advances_with_time(self) -> None:
        shifted = rainbow_frames(1.0, 4.0)
        self.assertEqual(shifted[0], frames.color(Rgb(127, 255, 0), Segments.ring_segment(0)))


class PlainCommands(unittest.IsolatedAsyncioTestCase):
    async def test_temperature_and_brightness_programs(self) -> None:
        lamp = FakeLamp()
        await _run(programs.temperature_program(Kelvin(4000)), lamp)
        await _run(programs.brightness_program(Percent(10)), lamp)
        self.assertEqual(
            lamp.frames,
            [
                frames.temperature(Kelvin(4000)),
                MODE_READ,
                frames.brightness(Percent(10)),
                BRIGHTNESS_READ,
            ],
        )


class VerifiedPauses(unittest.TestCase):
    def test_scene_pauses_are_pinned_to_the_verified_values(self) -> None:
        self.assertEqual((programs.POWER_SETTLE, programs.BASELINE_SETTLE), (0.3, 0.3))
        self.assertEqual((programs.UPLOAD_GAP, programs.SELECT_SETTLE), (0.05, 0.3))



class ReadState(unittest.IsolatedAsyncioTestCase):
    async def test_three_reads_in_order_decode_into_the_lamp_state(self) -> None:
        lamp = FakeLamp(power=True, brightness=40, mode=bytes((SubMode.COLOR, 0x0F, 0xA0)))
        state = await _read_state(lamp)
        self.assertEqual(state, programs.LampState(True, Percent(40), ColorMode(Kelvin(4000))))
        self.assertEqual(lamp.frames, [read(Command.POWER), read(Command.BRIGHTNESS), read(Command.MODE)])

    async def test_a_scene_mode_and_a_zero_color_field_decode(self) -> None:
        scene = await _read_state(FakeLamp(mode=SCENE_AT_START))
        self.assertEqual(scene.mode, SceneMode(SceneCode(0x1234)))
        color = await _read_state(FakeLamp(mode=bytes((SubMode.COLOR, 0, 0))))
        self.assertEqual(color.mode, ColorMode(None))

    async def test_an_undecodable_power_reply_is_a_not_confirmed_error(self) -> None:
        with self.assertRaisesRegex(NotConfirmedError, "power: unreadable reply"):
            await _read_state(FakeLamp(read_payloads={Command.POWER: bytes((7,))}))

    async def test_an_undecodable_mode_reply_keeps_power_and_brightness_with_no_mode(self) -> None:
        lamp = FakeLamp(power=True, brightness=40, read_payloads={Command.MODE: bytes((0x0A, 0, 0))})
        state = await _read_state(lamp)
        self.assertEqual(state, programs.LampState(True, Percent(40), None))

    async def test_a_silent_lamp_raises_the_request_error(self) -> None:
        with self.assertRaisesRegex(NoReplyError, "no reply to READ 0x01"):
            await _read_state(FakeLamp(answer_reads=False), timing=fast_timing(request_timeout=0.05))


async def _read_state(lamp: FakeLamp, timing=None):  # type: ignore[no-untyped-def]
    async with fast_session(lamp, timing=timing) as session:
        return await programs.read_state(session)



if __name__ == "__main__":
    unittest.main()
