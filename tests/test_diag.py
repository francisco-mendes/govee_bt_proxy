"""Diagnostics: subcommand parsing and the frames each builds, round A planning and per-lamp isolation, and the GATT
listing. Every lamp is a FakeLamp; no test can reach an adapter. Round A's real holds are seconds long, so the tests
drive round_a with short custom plans and only call run_round_a where nothing runs before the open or planning fails."""

import contextlib
import io
import unittest
from unittest import mock

import support  # noqa: F401
from support import TABLE, FakeCharacteristic, FakeLamp, FakeService, connector_for, fast_session, fast_timing
from govee_h601e import console, diag, frames
from govee_h601e.config import LampTable, Light, ScanAll
from govee_h601e.errors import NotConfirmedError, SceneError
from govee_h601e.frames import Command, ZoneFlags, power, read, zone_baseline, zone_flags_frame
from govee_h601e.programs import Program, color_submode_check, static
from govee_h601e.runner import open_sessions
from govee_h601e.scenes import bundled_library
from govee_h601e.session import Session
from govee_h601e.values import Rgb, Segments

MODE_READ = read(Command.MODE)
POWER_READ = read(Command.POWER)
RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)
L1, L2, L3, L4 = TABLE.lights
LAMPS = {light.name: light for light in TABLE.lights}


def parse(*argv: str):  # type: ignore[no-untyped-def]
    with contextlib.redirect_stderr(io.StringIO()):
        return diag.build_parser(TABLE).parse_args(list(argv))


async def _run(program: Program, lamp: FakeLamp) -> None:
    async with fast_session(lamp) as session:
        await program(session)


class Parsing(unittest.TestCase):
    def test_ident_takes_one_color(self) -> None:
        self.assertEqual(parse("L1", "ident", "1", "2", "3").rgb, Rgb(1, 2, 3))

    def test_zonetest_takes_center_then_ring(self) -> None:
        args = parse("L1", "zonetest", "255", "0", "0", "0", "0", "255")
        self.assertEqual((args.center, args.ring), (RED, BLUE))

    def test_zones_takes_three_binary_flags_into_a_zone_frame(self) -> None:
        args = parse("L1", "zones", "1", "0", "1")
        self.assertTrue(callable(args.make(args)))
        for bad in (("1", "2", "0"), ("1", "0")):
            with self.subTest(flags=bad), self.assertRaises(SystemExit):
                parse("L1", "zones", *bad)

    def test_two_frame_subcommands_take_kelvin_then_color(self) -> None:
        args = parse("L1", "center-then-ring", "2700", "255", "128", "0")
        self.assertEqual((args.kelvin.value, args.rgb), (2700, Rgb(255, 128, 0)))
        with self.assertRaises(SystemExit):
            parse("L1", "ring-then-center", "1000", "1", "2", "3")

    def test_round_a_needs_exactly_the_four_named_lamps(self) -> None:
        parser = diag.build_parser(TABLE)
        self.assertEqual(len(diag.round_a_lights(TABLE.lights, parser)), 4)
        for targets in (TABLE.lights[:2], ScanAll()):
            with self.subTest(targets=targets), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    diag.round_a_lights(targets, parser)

    def test_round_a_takes_lamp_names_in_any_case(self) -> None:
        lower = LampTable(tuple(Light(light.name.lower(), light.address) for light in TABLE.lights))
        parser = diag.build_parser(lower)
        args = parser.parse_args(["l1,l2,l3,l4", "round-a"])
        self.assertEqual(len(diag.round_a_lights(args.targets, parser)), 4)

    def test_help_exits_cleanly_and_lists_the_subcommands(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            diag.main(["--help"], table=TABLE)
        self.assertEqual(caught.exception.code, 0)
        for name in ("ident", "segtest", "zonetest", "zonecycle", "zones", "gatt", "round-a"):
            self.assertIn(name, out.getvalue())


class FramesPerSubcommand(unittest.IsolatedAsyncioTestCase):
    async def test_ident_powers_on_then_colors_every_segment_and_reads_the_mode(self) -> None:
        lamp = FakeLamp()
        await _run(diag.ident(RED), lamp)
        self.assertEqual(lamp.frames, [power(True), frames.color(RED, Segments.ALL), MODE_READ])

    async def test_zonetest_resets_then_colors_center_and_ring(self) -> None:
        lamp = FakeLamp()
        await _run(diag.zonetest(RED, BLUE), lamp)
        self.assertEqual(
            lamp.frames,
            [
                power(True),
                zone_baseline(),
                frames.color(RED, Segments.CENTER),
                frames.color(BLUE, Segments.RING),
                MODE_READ,
            ],
        )

    async def test_segtest_sends_one_distinct_frame_per_ring_segment(self) -> None:
        lamp = FakeLamp()
        await _run(diag.segtest(), lamp)
        self.assertEqual(lamp.frames[0], power(True))
        self.assertEqual(lamp.frames[-1], MODE_READ)
        segment_frames = lamp.frames[1:-1]
        self.assertEqual(len(segment_frames), 6)
        self.assertEqual(len(set(segment_frames)), 6, "each segment gets its own frame")

    async def test_raw_zones_send_the_flags_and_check_only_power(self) -> None:
        lamp = FakeLamp()
        await _run(diag.raw_zones(ZoneFlags(True, False, True)), lamp)
        self.assertEqual(lamp.frames, [zone_flags_frame(ZoneFlags(True, False, True)), POWER_READ])

    async def test_zonecycle_sends_several_zone_combinations(self) -> None:
        lamp = FakeLamp()
        await _run(diag.zonecycle(hold=0.0), lamp)
        zone_frames = [plain for plain in lamp.frames if plain[1] == Command.ZONE]
        self.assertGreater(len(zone_frames), 2)


class RoundAPlan(unittest.TestCase):
    def test_plan_covers_the_four_named_lamps(self) -> None:
        plan = diag.round_a_plan(LAMPS, bundled_library())
        self.assertEqual(sorted(light.name for light in plan), ["L1", "L2", "L3", "L4"])
        self.assertTrue(all(plan[light] for light in plan))

    def test_a_missing_scene_is_refused_when_the_plan_is_built(self) -> None:
        with self.assertRaises(SceneError):
            diag.round_a_plan(LAMPS, [])


class RoundAExecution(unittest.IsolatedAsyncioTestCase):
    async def test_a_failing_lamp_does_not_stop_the_others(self) -> None:
        lamps = {L1.address: FakeLamp(), L2.address: FakeLamp()}

        async def fail(_session: Session) -> None:
            raise NotConfirmedError("power on: the lamp reports False")

        plan = {
            L1: (diag.Step("fails at once", fail),),
            L2: (
                diag.Step("blue", static([frames.color(BLUE)], color_submode_check()), 0.05),
                diag.Step("red", static([frames.color(RED)], color_submode_check())),
            ),
        }
        with contextlib.redirect_stdout(io.StringIO()):
            async with open_sessions(TABLE.lights[:2], connector_for(lamps)) as sessions:
                results = await diag.round_a(sessions, plan)
                self.assertEqual(lamps[L2.address].disconnects, 0, "sessions stay open until the round ends")
        by_name = {result.light.name: result for result in results}
        self.assertEqual(by_name["L1"].reason, "power on: the lamp reports False")
        self.assertTrue(by_name["L2"].ok)
        self.assertIn(frames.color(RED), lamps[L2.address].frames, "the second step still ran after L1 failed")

    async def test_a_step_that_does_not_confirm_fails_only_that_lamp(self) -> None:
        lamps = {L1.address: FakeLamp(ignore_commands={Command.MODE}), L2.address: FakeLamp()}
        plan = {
            L1: (diag.Step("color", static([frames.color(RED)], color_submode_check())),),
            L2: (diag.Step("color", static([frames.color(BLUE)], color_submode_check())),),
        }
        with contextlib.redirect_stdout(io.StringIO()):
            async with open_sessions(TABLE.lights[:2], connector_for(lamps)) as sessions:
                results = await diag.round_a(sessions, plan)
        by_name = {result.light.name: result for result in results}
        self.assertIn("color mode: the lamp reports SceneMode", by_name["L1"].reason)
        self.assertTrue(by_name["L2"].ok)

    async def test_a_lamp_that_cannot_open_fails_alone_and_the_others_play(self) -> None:
        lamps = {L1.address: FakeLamp(), L2.address: FakeLamp(answer_hs2=False)}
        plan = {
            L1: (diag.Step("red", static([frames.color(RED)], color_submode_check())),),
            L2: (diag.Step("blue", static([frames.color(BLUE)], color_submode_check())),),
        }
        connector = connector_for(lamps, timing=fast_timing(handshake_timeout=0.05))
        with contextlib.redirect_stdout(io.StringIO()):
            results = await diag.play_round(plan, connector)
        by_name = {result.light.name: result for result in results}
        self.assertEqual(by_name["L2"].reason, "no reply to handshake step 2 within 0.05 s")
        self.assertTrue(by_name["L1"].ok)
        self.assertIn(frames.color(RED), lamps[L1.address].frames)
        self.assertEqual(lamps[L1.address].disconnects, 1)

    async def test_an_empty_scene_library_connects_nothing_and_fails(self) -> None:
        lamps = {light.address: FakeLamp() for light in TABLE.lights}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diag.run_round_a(TABLE.lights, opener=connector_for(lamps), library=[])
        self.assertEqual(code, 1)
        self.assertTrue(out.getvalue().startswith("FAIL: "), out.getvalue())
        self.assertEqual(sum(lamp.connects for lamp in lamps.values()), 0)


class Gatt(unittest.IsolatedAsyncioTestCase):
    async def test_lists_services_and_sends_nothing(self) -> None:
        lamp = FakeLamp(services=[FakeService("svc-1", [FakeCharacteristic("char-a", ["write"])])])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await diag.run_gatt((L1,), TABLE, opener=connector_for({L1.address: lamp}))
        self.assertEqual(code, 0)
        self.assertIn("svc-1", out.getvalue())
        self.assertIn("char-a", out.getvalue())
        self.assertEqual(lamp.writes, [])

    async def test_scan_that_finds_no_lamp_is_a_failure(self) -> None:
        out = io.StringIO()
        with mock.patch.object(console, "discover", mock.AsyncMock(return_value=[])):
            with contextlib.redirect_stdout(out):
                code = await diag.run_gatt(ScanAll(), TABLE)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue().strip(), "FAIL: no GVH601E lights found")

    async def test_a_bluetooth_failure_during_the_scan_is_a_fail_line(self) -> None:
        out = io.StringIO()
        with mock.patch.object(console, "discover", mock.AsyncMock(side_effect=OSError("adapter is off"))):
            with contextlib.redirect_stdout(out):
                code = await diag.run_gatt(ScanAll(), TABLE)
        self.assertEqual(code, 1)
        self.assertRegex(out.getvalue().strip(), r"^FAIL: cannot scan for lights: .*adapter is off")


if __name__ == "__main__":
    unittest.main()
