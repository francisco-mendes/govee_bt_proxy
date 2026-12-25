"""Diagnostics: subcommand parsing, the frames each builds, the GATT listing, and Ctrl-C. Every lamp is a FakeLamp; no
test can reach an adapter."""

import asyncio
import contextlib
import io
import signal
import unittest
from unittest import mock

import support  # noqa: F401
from support import TABLE, FakeCharacteristic, FakeLamp, FakeService, connector_for, fast_session
from govee_h601e import diag, frames, runner
from govee_h601e.frames import Command, ZoneFlags, power, read, zone_baseline, zone_flags_frame
from govee_h601e.programs import Program
from govee_h601e.values import Rgb, Segments

MODE_READ = read(Command.MODE)
POWER_READ = read(Command.POWER)
RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)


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

    def test_help_exits_cleanly_and_lists_the_subcommands(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            diag.main(["--help"], table=TABLE)
        self.assertEqual(caught.exception.code, 0)
        for name in ("ident", "segtest", "zonetest", "zonecycle", "zones", "gatt"):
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


class Main(unittest.TestCase):
    def test_gatt_lists_the_reachable_lamps_when_one_is_unreachable_and_sends_nothing(self) -> None:
        l1, l2, l3 = TABLE.lights[:3]
        services = [FakeService("svc-1", [FakeCharacteristic("char-a", ["read", "write"])])]
        lamps = {
            l1.address: FakeLamp(services=services),
            l2.address: FakeLamp(fail_connect=TimeoutError("gone")),
            l3.address: FakeLamp(services=services),
        }
        out = io.StringIO()
        with mock.patch.object(runner, "Connector", return_value=connector_for(lamps)):
            with contextlib.redirect_stdout(out):
                code = diag.main(["L1,L2,L3", "gatt"], table=TABLE)
        self.assertEqual(code, 1)
        listing = [line for name in ("L1", "L3") for line in (f"{name} SVC svc-1", f"{name}     char-a read,write")]
        lines = out.getvalue().splitlines()
        self.assertEqual(sorted(lines[:4]), sorted(listing))
        self.assertEqual(lines[4:], ["ok L1", "FAIL L2: gone", "ok L3"])
        self.assertEqual([lamp.writes for lamp in lamps.values()], [[], [], []])

    def test_ctrl_c_ends_with_exit_code_130(self) -> None:
        async def interrupted(*_arguments: object) -> int:
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(60)
            return 0

        with mock.patch.object(diag, "execute", interrupted):
            self.assertEqual(diag.main(["L1", "segtest"], table=TABLE), 130)


if __name__ == "__main__":
    unittest.main()
