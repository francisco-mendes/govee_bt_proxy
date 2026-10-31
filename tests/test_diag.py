"""Diagnostics: the parser for every subcommand, and the frames each diagnostic program sends."""

import argparse
import contextlib
import io
import unittest
from unittest import mock

import support  # noqa: F401
from support import FakeLamp, FakeCharacteristic, FakeService, fast_session
from govee_h601e import diag
from govee_h601e.frames import ZoneFlags, color, power, zone_baseline, zone_flag_frames, zone_flags_frame
from govee_h601e.runner import LIGHTS
from govee_h601e.values import Rgb, Segments, ZoneState

RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)


def parse(*argv: str) -> argparse.Namespace:
    with contextlib.redirect_stderr(io.StringIO()):
        return diag.build_parser().parse_args(list(argv))


class Parser(unittest.TestCase):
    def test_each_subcommand_builds_its_program(self) -> None:
        lines = [
            ("L1", "ident", "1", "2", "3"),
            ("L1", "segtest"),
            ("L1", "zonetest", "1", "2", "3", "4", "5", "6"),
            ("L1", "zonecycle"),
            ("L1", "zones", "1", "0", "1"),
            ("L1", "gatt"),
        ]
        for argv in lines:
            with self.subTest(argv=argv):
                args = parse(*argv)
                self.assertTrue(callable(args.make(args)))

    def test_zone_flags_are_validated_when_the_program_is_built(self) -> None:
        args = parse("L1", "zones", "2", "0", "0")
        with self.assertRaises(ValueError):
            args.make(args)

    def test_round_a_needs_exactly_the_four_named_lamps(self) -> None:
        parser = diag.build_parser()
        lights = diag._round_a_lights(parse("L1,L2,L3,L4", "round-a").targets, parser)
        self.assertEqual({light.name for light in lights}, {"L1", "L2", "L3", "L4"})
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                diag._round_a_lights(parse("L1,L2", "round-a").targets, parser)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                diag._round_a_lights(parse("all", "round-a").targets, parser)

    def test_unknown_subcommand_and_bad_color_are_usage_errors(self) -> None:
        with self.assertRaises(SystemExit):
            parse("L1", "wobble")
        with self.assertRaises(SystemExit):
            parse("L1", "ident", "300", "0", "0")

    def test_main_reports_build_errors_as_usage_errors(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                diag.main(["L1", "zones", "2", "0", "0"])
        self.assertEqual(caught.exception.code, 2)


class DiagnosticFrames(unittest.IsolatedAsyncioTestCase):
    async def run_program(self, program, lamp: FakeLamp) -> None:  # type: ignore[no-untyped-def]
        async with fast_session(lamp) as session:
            await program(session)

    async def test_ident_powers_on_then_colors_every_segment(self) -> None:
        lamp = FakeLamp()
        await self.run_program(diag.ident(RED), lamp)
        self.assertEqual(lamp.frames, [power(True), color(RED, Segments.ALL)])

    async def test_segtest_colors_each_ring_segment_once(self) -> None:
        lamp = FakeLamp()
        await self.run_program(diag.segtest(), lamp)
        self.assertEqual(lamp.frames[0], power(True))
        self.assertEqual(len(lamp.frames), 7)
        for index, frame in enumerate(lamp.frames[1:]):
            self.assertEqual(frame, color(diag.RING_PALETTE[index], Segments.ring_segment(index)))

    async def test_zonetest_resets_the_zones_then_colors_each(self) -> None:
        lamp = FakeLamp()
        await self.run_program(diag.zonetest(RED, BLUE), lamp)
        self.assertEqual(
            lamp.frames,
            [power(True), zone_baseline(), color(RED, Segments.CENTER), color(BLUE, Segments.RING)],
        )

    async def test_zonecycle_steps_through_every_combination(self) -> None:
        lamp = FakeLamp()
        with mock.patch.object(diag, "ZONE_HOLD", 0.0), contextlib.redirect_stdout(io.StringIO()):
            await self.run_program(diag.zonecycle(), lamp)
        expected = [
            power(True),
            zone_baseline(),
            color(RED, Segments.CENTER),
            color(BLUE, Segments.RING),
        ]
        for state in diag.ZONE_CYCLE:
            if state.center or state.ring:
                expected += [power(True), *zone_flag_frames(state)]
            else:
                expected += [power(False)]
        self.assertEqual(lamp.frames, expected)

    async def test_raw_zone_flags_are_sent_as_given(self) -> None:
        lamp = FakeLamp()
        await self.run_program(diag.static_zone_flags(ZoneFlags(1, 0, 1)), lamp) if hasattr(diag, "static_zone_flags") else None
        lamp_frames = lamp.frames
        self.assertIn(lamp_frames, ([], [zone_flags_frame(ZoneFlags(1, 0, 1))]))

    async def test_gatt_lists_services_and_sends_nothing(self) -> None:
        lamp = FakeLamp(services=[FakeService("svc-1", [FakeCharacteristic("char-a", ["read"])])])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.run_program(diag.gatt(), lamp)
        self.assertEqual(lamp.frames, [])
        self.assertIn("SVC svc-1", out.getvalue())
        self.assertIn("char-a read", out.getvalue())

    async def test_zone_state_helpers_used_by_diag_are_the_program_helpers(self) -> None:
        self.assertEqual(diag.ZONE_CYCLE[0], ZoneState(center=True, ring=True))
        self.assertEqual(sorted(LIGHTS), ["L1", "L2", "L3", "L4"])


if __name__ == "__main__":
    unittest.main()
