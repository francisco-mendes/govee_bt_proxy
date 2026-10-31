"""CLI: argument parsing, usage errors, every command against FakeLamp (frames sent), reporting, README examples."""

import argparse
import contextlib
import io
import shlex
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401
from support import FakeLamp, connector_for
from govee_h601e import cli, frames, runner, session as session_module
from govee_h601e.errors import SceneError
from govee_h601e.frames import SpeedEffect, ZoneFlags, power, zone_baseline, zone_flags_frame
from govee_h601e.runner import LIGHTS, Light
from govee_h601e.scenes import find, scene_frames
from govee_h601e.values import DEFAULT_EFFECT_SPEED, EffectSpeed, Kelvin, Percent, Rgb, Segments, SpeedLevel, ZoneState

ROOT = Path(__file__).resolve().parent.parent
L1, L2 = LIGHTS["L1"], LIGHTS["L2"]


def parse(*argv: str) -> argparse.Namespace:
    with contextlib.redirect_stderr(io.StringIO()):
        return cli.build_parser().parse_args(list(argv))


def run_cli(argv: list[str], lamps: dict[str, FakeLamp]) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, opener=connector_for({address: lamp for address, lamp in lamps.items()}))
    return code, out.getvalue()


class EveryCommandAgainstFakeLamp(unittest.TestCase):
    """Each command must send exactly these frames, in this order, and report `ok` only after the echo."""

    def check(self, argv: list[str], expected: list[bytes]) -> None:
        lamp = FakeLamp()
        code, out = run_cli(["L1", *argv], {L1.address: lamp})
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip(), "ok L1")
        self.assertEqual(lamp.frames, expected, argv)

    def test_on_and_off(self) -> None:
        self.check(["on"], [power(True)])
        self.check(["off"], [power(False)])

    def test_bright_and_temp(self) -> None:
        self.check(["bright", "50"], [frames.brightness(Percent(50))])
        self.check(["temp", "4000"], [frames.temperature(Kelvin(4000))])

    def test_color_zones(self) -> None:
        self.check(["color", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.ALL)])
        self.check(["ring", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.RING)])
        self.check(["center", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.CENTER)])

    def test_zone_on_settles_then_sets_flags(self) -> None:
        self.check(["zone", "1", "0"], [power(True), zone_baseline(), zone_flags_frame(ZoneFlags(1, 0, 0))])

    def test_zone_both_off_is_power_off(self) -> None:
        self.check(["zone", "0", "0"], [power(False)])

    def test_fx_solid_and_speed_effects(self) -> None:
        self.check(["fx", "solid", "1", "2", "3"], [frames.solid(Rgb(1, 2, 3))])
        self.check(
            ["fx", "breathe", "255", "0", "0", "--speed", "9"],
            [frames.speed_effect(SpeedEffect.BREATHE, Rgb(255, 0, 0), EffectSpeed(9))],
        )
        self.check(
            ["fx", "gradient", "1", "2", "3"],
            [frames.speed_effect(SpeedEffect.GRADIENT, Rgb(1, 2, 3), DEFAULT_EFFECT_SPEED)],
        )

    def test_scenes_send_their_upload_and_select(self) -> None:
        sent = scene_frames(find("Cherry blossoms"), SpeedLevel.DEFAULT)
        lamp = FakeLamp()
        code, out = run_cli(["L1", "scene", "Cherry", "blossoms", "--speed", "1"], {L1.address: lamp})
        self.assertEqual((code, out.strip()), (0, "ok L1"))
        self.assertEqual(lamp.frames, [power(True), zone_baseline(), *sent.packets, sent.select])

    def test_plain_scene_without_speed(self) -> None:
        sent = scene_frames(find("Wave"))
        lamp = FakeLamp()
        code, _ = run_cli(["L1", "scene", "Wave"], {L1.address: lamp})
        self.assertEqual(code, 0)
        self.assertEqual(lamp.frames, [power(True), zone_baseline(), *sent.packets, sent.select])

    def test_animations_stream_and_confirm(self) -> None:
        for argv in (
            ["anim", "breathe", "0", "0", "255", "0.1", "1"],
            ["anim", "chase", "0", "0", "255", "0.1", "1"],
            ["anim", "rainbow", "0.1", "1"],
        ):
            lamp = FakeLamp()
            code, out = run_cli(["L1", *argv], {L1.address: lamp})
            self.assertEqual((code, out.strip()), (0, "ok L1"), argv)
            self.assertEqual(lamp.frames[0], frames.color(Rgb(0, 0, 0), Segments.CENTER), argv)
            self.assertGreater(len(lamp.frames), 2, argv)


class ReportingAndFailures(unittest.TestCase):
    def test_timeout_with_empty_message_prints_its_type(self) -> None:
        lamp = FakeLamp(fail_connect=TimeoutError())
        code, out = run_cli(["L1", "on"], {L1.address: lamp})
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "FAIL L1: TimeoutError")

    def test_one_failing_lamp_does_not_change_the_others(self) -> None:
        good = FakeLamp()
        bad = FakeLamp(echo=False)
        with mock.patch.object(session_module, "REQUEST_TIMEOUT", 0.05):
            code, out = run_cli(["L1,L2", "on"], {L1.address: good, L2.address: bad})
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["ok L1", "FAIL L2: no reply to WRITE 0x01 within 0.05 s"])
        self.assertEqual(good.frames, [power(True)])

    def test_multiple_lamps_report_each_line(self) -> None:
        code, out = run_cli(
            ["L1,L2", "off"],
            {L1.address: FakeLamp(), L2.address: FakeLamp()},
        )
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["ok L1", "ok L2"])

    def test_scan_names_lamps_from_the_table(self) -> None:
        lamps = {L1.address: FakeLamp(), "AA:BB:CC:DD:EE:FF": FakeLamp()}
        discovered = [L1.address, "AA:BB:CC:DD:EE:FF"]
        with mock.patch.object(runner, "discover", mock.AsyncMock(return_value=discovered)):
            code, out = run_cli(["all", "on"], lamps)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "found 2 lights: L1, AA:BB:CC:DD:EE:FF")
        self.assertEqual(out.splitlines()[1:], ["ok L1", "ok AA:BB:CC:DD:EE:FF"])

    def test_scan_that_finds_nothing_is_an_error(self) -> None:
        err = io.StringIO()
        with mock.patch.object(runner, "discover", mock.AsyncMock(return_value=[])):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = cli.main(["all", "on"], opener=connector_for({}))
        self.assertEqual(code, 1)
        self.assertIn("no GVH601E lights found", err.getvalue())


class ParsingAndUsage(unittest.TestCase):
    def test_scene_name_with_spaces_and_speed_builds_the_program(self) -> None:
        args = parse("L2,L3", "scene", "Cherry", "blossoms", "--speed", "1")
        self.assertEqual(args.name, "Cherry blossoms")
        self.assertEqual(args.speed, SpeedLevel.DEFAULT)
        self.assertEqual(args.targets, (LIGHTS["L2"], LIGHTS["L3"]))
        self.assertTrue(callable(args.make(args)))

    def test_unsupported_speed_example_fails_when_built(self) -> None:
        args = parse("L2", "scene", "Deep", "sea", "--speed", "1")
        with self.assertRaisesRegex(SceneError, "does not support speed"):
            args.make(args)

    def test_fx_solid_rejects_speed(self) -> None:
        with self.assertRaises(SystemExit):
            parse("L1", "fx", "solid", "1", "2", "3", "--speed", "5")

    def test_anim_rainbow_takes_no_color(self) -> None:
        args = parse("L1", "anim", "rainbow", "5", "2")
        self.assertEqual((args.secs.value, args.period.value), (5, 2))
        with self.assertRaises(SystemExit):
            parse("L1", "anim", "rainbow", "1", "2", "3", "5", "2")

    def test_invalid_commands_are_usage_errors(self) -> None:
        bad = [
            ("L1", "fx", "breathe", "255", "0"),
            ("L1", "fx", "breathe", "255", "0", "0", "--speed", "300"),
            ("L1", "fx", "wobble", "1", "2", "3"),
            ("L1", "scene", "Wave", "--speed", "5"),
            ("L1", "color", "300", "0", "0"),
            ("L1", "color", "1", "2"),
            ("L1", "bright", "101"),
            ("L1", "temp", "1000"),
            ("L1", "zone", "2", "1"),
            ("L1", "anim", "chase", "1", "2", "3", "0", "2"),
            ("L1", "anim", "spin", "1", "2", "3", "5", "2"),
            ("L5", "on"),
            ("L1,L1", "on"),
            ("all,L1", "on"),
            ("L1",),
        ]
        for argv in bad:
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                parse(*argv)

    def test_targets_accept_names_any_case_and_mac_addresses(self) -> None:
        self.assertEqual(parse("l1", "on").targets, (L1,))
        self.assertEqual(parse("0c:4e:a0:e1:68:4e", "on").targets, (L1,))
        unknown = parse("AA:BB:CC:DD:EE:FF", "on").targets
        self.assertEqual(unknown, (Light("AA:BB:CC:DD:EE:FF", "AA:BB:CC:DD:EE:FF"),))
        self.assertIsInstance(parse("all", "on").targets, cli.ScanAll)

    def test_zone_flag_values_are_booleans_for_the_program(self) -> None:
        args = parse("L1", "zone", "1", "0")
        self.assertEqual(ZoneState(center=args.center, ring=args.ring), ZoneState(center=True, ring=False))

    def test_help_for_main_and_every_subcommand_exits_cleanly(self) -> None:
        commands = ["", "on", "off", "bright", "temp", "color", "ring", "center", "zone", "fx", "scene", "anim"]
        for command in commands:
            argv = [command, "--help"] if command else ["--help"]
            with self.subTest(command=command), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(["L1", *argv] if command else argv)
                self.assertEqual(caught.exception.code, 0)

    def test_scenes_listing_needs_no_target(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["scenes"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 76)
        speed_lines = [line for line in lines if line.endswith(" speed")]
        self.assertEqual(len(speed_lines), 7)
        self.assertTrue(any(" Wave " in line for line in speed_lines))


class ReadmeExamples(unittest.TestCase):
    """Every command line in README.md must parse and build its program."""

    def test_each_documented_command_builds(self) -> None:
        prefix = ".venv/bin/python -m govee_h601e "
        lines = [
            line.strip()[len(prefix):]
            for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("    " + prefix)
        ]
        self.assertGreater(len(lines), 5)
        for line in lines:
            if line == "scenes" or line.endswith("--help") or "TARGETS" in line or "COMMAND" in line:
                continue
            with self.subTest(line=line):
                args = cli.build_parser().parse_args(shlex.split(line))
                self.assertTrue(callable(args.make(args)))


if __name__ == "__main__":
    unittest.main()
