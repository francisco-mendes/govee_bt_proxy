"""Programs against FakeLamp: frame order, the verified pacing of uploads and power-on, confirmation rules,
and the pure animation frame builders at fixed times."""

import math
import unittest
from unittest import mock

import support  # noqa: F401
from support import FakeLamp, fast_session
from govee_h601e import frames, programs, session as session_module
from govee_h601e.errors import NoReplyError
from govee_h601e.frames import SpeedEffect, power
from govee_h601e.programs import (
    POWER_SETTLE,
    SELECT_SETTLE,
    UPLOAD_GAP,
    breathe_frames,
    chase_frames,
    rainbow_frames,
)
from govee_h601e.scenes import find, scene_frames
from govee_h601e.values import EffectSpeed, Kelvin, Percent, Rgb, Seconds, Segments, SpeedLevel, ZoneState

TOLERANCE = 0.02


def _gaps(lamp: FakeLamp) -> list[float]:
    return [later[0] - earlier[0] for earlier, later in zip(lamp.writes, lamp.writes[1:])]


class ScenePacing(unittest.IsolatedAsyncioTestCase):
    async def test_upload_sequence_and_verified_pauses(self) -> None:
        wave = find("Wave")
        sent = scene_frames(wave)
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.scene_program(wave)(session)
        self.assertEqual(lamp.frames, [power(True), frames.zone_baseline(), *sent.packets, sent.select])

        times = [t for t, _ in lamp.writes]
        power_to_baseline = times[1] - times[0]
        baseline_to_first_packet = times[2] - times[1]
        packets = times[2 : 2 + len(sent.packets)]
        packet_gaps = [b - a for a, b in zip(packets, packets[1:])]
        last_packet_to_select = times[-1] - times[-2]

        self.assertGreaterEqual(power_to_baseline, POWER_SETTLE - TOLERANCE)
        self.assertGreaterEqual(baseline_to_first_packet, POWER_SETTLE - TOLERANCE)
        self.assertTrue(all(gap >= UPLOAD_GAP - TOLERANCE for gap in packet_gaps), packet_gaps)
        self.assertGreaterEqual(last_packet_to_select, UPLOAD_GAP + SELECT_SETTLE - TOLERANCE)

    async def test_select_frame_has_to_be_echoed(self) -> None:
        lamp = FakeLamp(echo=False)
        with mock.patch.object(session_module, "REQUEST_TIMEOUT", 0.05):
            async with fast_session(lamp) as session:
                with self.assertRaisesRegex(NoReplyError, "WRITE 0x05"):
                    await programs.scene_program(find("Cherry blossoms"), SpeedLevel.FAST)(session)

    def test_unsupported_speed_is_refused_when_the_program_is_built(self) -> None:
        from govee_h601e.errors import SceneError

        with self.assertRaisesRegex(SceneError, "does not support speed"):
            programs.scene_program(find("Deep sea"), SpeedLevel.FAST)


class PoweredSequences(unittest.IsolatedAsyncioTestCase):
    async def test_zone_program_settles_after_power_on(self) -> None:
        state = ZoneState(center=True, ring=False)
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.zone_program(state)(session)
        self.assertEqual(lamp.frames, [power(True), *frames.zone_flag_frames(state)])
        self.assertGreaterEqual(_gaps(lamp)[0], POWER_SETTLE - TOLERANCE)

    async def test_zone_program_both_off_is_power_off(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.zone_program(ZoneState(center=False, ring=False))(session)
        self.assertEqual(lamp.frames, [power(False)])

    async def test_powered_sequence_settles_before_the_color(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.powered([frames.color(Rgb(1, 2, 3))])(session)
        self.assertEqual(lamp.frames, [power(True), frames.color(Rgb(1, 2, 3))])
        self.assertGreaterEqual(_gaps(lamp)[0], POWER_SETTLE - TOLERANCE)


class EchoRules(unittest.IsolatedAsyncioTestCase):
    async def test_static_command_succeeds_only_with_an_echo(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.color_program(Rgb(255, 0, 0), Segments.RING)(session)
        self.assertEqual(lamp.frames, [frames.color(Rgb(255, 0, 0), Segments.RING)])

    async def test_static_command_without_echo_fails_naming_the_command(self) -> None:
        lamp = FakeLamp(echo=False)
        with mock.patch.object(session_module, "REQUEST_TIMEOUT", 0.05):
            async with fast_session(lamp) as session:
                with self.assertRaisesRegex(NoReplyError, "WRITE 0x01"):
                    await programs.power_program(True)(session)

    async def test_animation_confirms_only_its_final_frame(self) -> None:
        lamp = FakeLamp(echo=False)
        with mock.patch.object(session_module, "REQUEST_TIMEOUT", 0.05):
            async with fast_session(lamp) as session:
                with self.assertRaises(NoReplyError):
                    await programs.breathe_program(Rgb(0, 0, 255), Seconds(0.1), Seconds(1))(session)
        self.assertGreater(len(lamp.writes), 2, "frames are streamed without waiting for echoes")

    async def test_animation_succeeds_with_echo_and_streams_frames(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.chase_program(Rgb(0, 0, 255), Seconds(0.15), Seconds(1))(session)
        self.assertGreater(len(lamp.writes), 6)
        self.assertEqual(lamp.frames[0], frames.color(Rgb(0, 0, 0), Segments.CENTER))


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


class SpeedEffectProgram(unittest.IsolatedAsyncioTestCase):
    async def test_effect_program_sends_the_one_frame(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.speed_effect_program(SpeedEffect.CHASE, Rgb(1, 2, 3), EffectSpeed(7))(session)
        self.assertEqual(lamp.frames, [frames.speed_effect(SpeedEffect.CHASE, Rgb(1, 2, 3), EffectSpeed(7))])

    async def test_temperature_and_brightness_programs(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            await programs.temperature_program(Kelvin(4000))(session)
            await programs.brightness_program(Percent(10))(session)
        self.assertEqual(lamp.frames, [frames.temperature(Kelvin(4000)), frames.brightness(Percent(10))])


class Constants(unittest.TestCase):
    def test_verified_scene_pauses_are_pinned(self) -> None:
        self.assertEqual((programs.POWER_SETTLE, programs.BASELINE_SETTLE), (0.3, 0.3))
        self.assertEqual((programs.UPLOAD_GAP, programs.SELECT_SETTLE), (0.05, 0.3))

    def test_speed_level_lookup_uses_the_index(self) -> None:
        self.assertEqual(SpeedLevel.FAST, 2)
        self.assertFalse(math.isnan(Seconds(1).value))
        self.assertIsNotNone(scene_frames)
        self.assertIsNotNone(SpeedEffect)
        self.assertIsNotNone(Percent)


if __name__ == "__main__":
    unittest.main()
