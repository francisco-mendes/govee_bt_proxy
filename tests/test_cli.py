"""CLI: argument parsing, usage errors, every command against FakeLamp (frames sent), reporting, README examples."""

import argparse
import contextlib
import io
import logging
import shlex
import unittest
from unittest import mock

import support  # noqa: F401
from support import ADDRESSES, L1, L2, TABLE, FakeLamp, connector_for, readme_lamp_file
from govee_h601e import cli, console
from govee_h601e.config import Light, LampTable, ScanAll, parse_lamp_table
from govee_h601e.errors import ConfigError, SceneError
from govee_h601e.frames import Command, RingEffect, ZoneFlags, power, read, zone_baseline, zone_flags_frame
from govee_h601e import frames
from govee_h601e.scenes import bundled_library, find, scene_frames
from govee_h601e.values import DEFAULT_SPEED_BYTE, Kelvin, Percent, Rgb, Segments, SpeedByte, SpeedLevel, ZoneState

PACKAGE_LOGGER = logging.getLogger("govee_h601e")
L3 = TABLE.lights[2]
MODE_READ = read(Command.MODE)
POWER_READ = read(Command.POWER)


def parse(*argv: str) -> argparse.Namespace:
    with contextlib.redirect_stderr(io.StringIO()):
        return cli.build_parser(TABLE).parse_args(list(argv))


def run_cli(argv: list[str], lamps: dict[str, FakeLamp], timing: dict[str, float] | None = None) -> tuple[int, str]:
    from govee_h601e.session import SessionTiming  # local: only the timing override needs it

    out = io.StringIO()
    opener = connector_for(lamps, timing=None if timing is None else SessionTiming(**_timing_kwargs(timing)))
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, opener=opener, table=TABLE)
    return code, out.getvalue()


def _timing_kwargs(overrides: dict[str, float]) -> dict[str, float]:
    base = {"handshake_timeout": 0.2, "request_timeout": 1.0, "late_reply_window": 0.1, "heartbeat_interval": 30.0}
    base.update(overrides)
    return base


class EveryCommandAgainstFakeLamp(unittest.TestCase):
    """Each command sends exactly these frames, then one confirming read, and reports `ok` only when it agrees."""

    def check(self, argv: list[str], expected: list[bytes], confirm: bytes) -> None:
        lamp = FakeLamp()
        code, out = run_cli(["L1", *argv], {L1.address: lamp})
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip(), "ok L1")
        self.assertEqual(lamp.frames, [*expected, confirm], argv)

    def test_on_and_off(self) -> None:
        self.check(["on"], [power(True)], POWER_READ)
        self.check(["off"], [power(False)], POWER_READ)

    def test_bright_and_temp(self) -> None:
        self.check(["bright", "50"], [frames.brightness(Percent(50))], read(Command.BRIGHTNESS))
        self.check(["temp", "4000"], [frames.temperature(Kelvin(4000))], MODE_READ)

    def test_color_zones(self) -> None:
        self.check(["color", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.ALL)], MODE_READ)
        self.check(["ring", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.RING)], MODE_READ)
        self.check(["center", "1", "2", "3"], [frames.color(Rgb(1, 2, 3), Segments.CENTER)], MODE_READ)

    def test_zone_on_settles_then_sets_flags(self) -> None:
        flags = zone_flags_frame(ZoneFlags(flag0=True, flag1=False, flag2=False))
        self.check(["zone", "1", "0"], [power(True), zone_baseline(), flags], POWER_READ)

    def test_zone_both_off_is_power_off(self) -> None:
        self.check(["zone", "0", "0"], [power(False)], POWER_READ)

    def test_fx_solid_and_ring_effects(self) -> None:
        self.check(["fx", "solid", "1", "2", "3"], [frames.solid(Rgb(1, 2, 3))], POWER_READ)
        self.check(
            ["fx", "breathe", "255", "0", "0", "--speed", "9"],
            [frames.ring_effect(RingEffect.BREATHE, Rgb(255, 0, 0), SpeedByte(9))],
            POWER_READ,
        )
        self.check(
            ["fx", "gradient", "1", "2", "3"],
            [frames.ring_effect(RingEffect.GRADIENT, Rgb(1, 2, 3), DEFAULT_SPEED_BYTE)],
            POWER_READ,
        )

    def test_scenes_send_their_upload_and_select(self) -> None:
        sent = scene_frames(find(bundled_library(), "Cherry blossoms"), SpeedLevel.MEDIUM)
        lamp = FakeLamp()
        code, out = run_cli(["L1", "scene", "Cherry", "blossoms", "--speed", "1"], {L1.address: lamp})
        self.assertEqual((code, out.strip()), (0, "ok L1"))
        self.assertEqual(lamp.frames, [power(True), zone_baseline(), *sent.packets, sent.select, MODE_READ])

    def test_plain_scene_without_speed(self) -> None:
        sent = scene_frames(find(bundled_library(), "Wave"))
        lamp = FakeLamp()
        code, _ = run_cli(["L1", "scene", "Wave"], {L1.address: lamp})
        self.assertEqual(code, 0)
        self.assertEqual(lamp.frames, [power(True), zone_baseline(), *sent.packets, sent.select, MODE_READ])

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
        silent = FakeLamp(echo=False, answer_reads=False)
        code, out = run_cli(
            ["L1,L2", "on"], {L1.address: good, L2.address: silent}, timing={"request_timeout": 0.05}
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["ok L1", "FAIL L2: no reply to READ 0x01 within 0.05 s"])
        self.assertEqual(good.frames, [power(True), POWER_READ])

    def test_a_lamp_that_does_not_show_the_commanded_state_fails_with_both_values(self) -> None:
        lamp = FakeLamp(read_payloads={Command.POWER: bytes((0,))})
        code, out = run_cli(["L1", "on"], {L1.address: lamp})
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "FAIL L1: power on: the lamp reports False")

    def test_multiple_lamps_report_each_line(self) -> None:
        code, out = run_cli(["L1,L2", "off"], {L1.address: FakeLamp(), L2.address: FakeLamp()})
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["ok L1", "ok L2"])

    def test_scan_names_lamps_from_the_table(self) -> None:
        unknown = "AA:BB:CC:DD:EE:FF"
        lamps = {L1.address: FakeLamp(), unknown: FakeLamp()}
        discovered = mock.AsyncMock(return_value=[L1.address, unknown])
        with mock.patch.object(console, "discover", discovered):
            code, out = run_cli(["all", "on"], lamps)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "found 2 lights: L1, AA:BB:CC:DD:EE:FF")
        self.assertEqual(out.splitlines()[1:], ["ok L1", f"ok {unknown}"])

    def test_scan_that_finds_nothing_is_an_error_on_stdout(self) -> None:
        out = io.StringIO()
        with mock.patch.object(console, "discover", mock.AsyncMock(return_value=[])):
            with contextlib.redirect_stdout(out):
                code = cli.main(["all", "on"], opener=connector_for({}), table=TABLE)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue().strip(), "FAIL: no GVH601E lights found")

    def test_a_bluetooth_failure_during_the_scan_is_a_fail_line_not_a_traceback(self) -> None:
        out = io.StringIO()
        with mock.patch.object(console, "discover", mock.AsyncMock(side_effect=OSError("adapter is off"))):
            with contextlib.redirect_stdout(out):
                code = cli.main(["all", "on"], opener=connector_for({}), table=TABLE)
        self.assertEqual(code, 1)
        self.assertRegex(out.getvalue().strip(), r"^FAIL: cannot scan for lights: .*adapter is off")

    def test_an_unreadable_lamp_file_is_reported_as_a_failure(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "load_lamp_table", side_effect=ConfigError("bad lamp file")):
            with contextlib.redirect_stdout(out):
                code = cli.main(["L1", "on"], opener=connector_for({}))
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue().strip(), "FAIL: bad lamp file")


class Verbose(unittest.TestCase):
    def setUp(self) -> None:
        self.level = PACKAGE_LOGGER.level

    def tearDown(self) -> None:
        PACKAGE_LOGGER.setLevel(self.level)

    def test_verbose_is_accepted_before_and_after_the_command(self) -> None:
        self.assertTrue(parse("-v", "L1", "on").verbose)
        self.assertTrue(parse("L1", "on", "--verbose").verbose)
        self.assertNotIn("verbose", vars(parse("L1", "on")))

    def test_verbose_turns_on_debug_logging_for_the_package(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["-v", "L1", "on"], opener=connector_for({L1.address: FakeLamp()}), table=TABLE)
        self.assertEqual(PACKAGE_LOGGER.level, logging.DEBUG)

    def test_without_verbose_only_warnings_are_shown(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["L1", "on"], opener=connector_for({L1.address: FakeLamp()}), table=TABLE)
        self.assertEqual(PACKAGE_LOGGER.level, logging.WARNING)

    def test_scenes_listing_takes_verbose_before_or_after_the_word(self) -> None:
        for argv in (["-v", "scenes"], ["scenes", "--verbose"]):
            with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(argv), 0)
                self.assertEqual(len(out.getvalue().splitlines()), 76)


class ParsingAndUsage(unittest.TestCase):
    def test_scene_name_with_spaces_and_speed_builds_the_program(self) -> None:
        args = parse("L2,L3", "scene", "Cherry", "blossoms", "--speed", "1")
        self.assertEqual(args.name, "Cherry blossoms")
        self.assertEqual(args.speed, SpeedLevel.MEDIUM)
        self.assertEqual(args.targets, (L2, L3))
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

    def test_targets_accept_names_any_case_and_addresses(self) -> None:
        self.assertEqual(parse("l1", "on").targets, (L1,))
        self.assertEqual(parse(ADDRESSES["L1"].lower(), "on").targets, (L1,))
        unknown = parse("BB:CC:DD:EE:FF:00", "on").targets
        self.assertEqual(unknown, (Light("BB:CC:DD:EE:FF:00", "BB:CC:DD:EE:FF:00"),))
        self.assertIsInstance(parse("all", "on").targets, ScanAll)

    def test_all_ignores_surrounding_spaces(self) -> None:
        self.assertIsInstance(parse(" all ", "on").targets, ScanAll)

    def test_zone_flags_are_booleans_for_the_program(self) -> None:
        args = parse("L1", "zone", "1", "0")
        self.assertEqual(ZoneState(center=args.center, ring=args.ring), ZoneState(center=True, ring=False))

    def test_help_for_main_and_every_subcommand_exits_cleanly(self) -> None:
        commands = ["", "on", "off", "bright", "temp", "color", "ring", "center", "zone", "fx", "scene", "anim"]
        for command in commands:
            argv = [command, "--help"] if command else ["--help"]
            with self.subTest(command=command), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(["L1", *argv] if command else argv, table=TABLE)
                self.assertEqual(caught.exception.code, 0)

    def test_help_lists_the_configured_lamp_names(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["--help"], table=TABLE)
        self.assertIn("(L1, L2, L3, L4)", out.getvalue())

    def test_help_without_a_lamp_file_says_none_are_configured(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["--help"], table=LampTable())
        self.assertIn("none configured", out.getvalue())

    def test_scenes_listing_needs_no_target(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["scenes"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 76)
        speed_lines = [line for line in lines if line.endswith(" speed")]
        self.assertEqual(len(speed_lines), 37)
        self.assertTrue(any(" Wave " in line for line in speed_lines))


class ReadmeExamples(unittest.TestCase):
    """Every command line in README.md must parse and build its program, with the lamp file the README gives."""

    def test_each_documented_command_builds(self) -> None:
        prefix = ".venv/bin/python -m govee_h601e "
        lines = [
            line.strip()[len(prefix) :]
            for line in support.ROOT.joinpath("README.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("    " + prefix)
        ]
        self.assertGreater(len(lines), 5)
        table = parse_lamp_table(readme_lamp_file())
        for line in lines:
            if line == "scenes" or line.endswith("--help") or "TARGETS" in line or "COMMAND" in line:
                continue
            with self.subTest(line=line):
                args = cli.build_parser(table).parse_args(shlex.split(line))
                self.assertTrue(callable(args.make(args)))


if __name__ == "__main__":
    unittest.main()
