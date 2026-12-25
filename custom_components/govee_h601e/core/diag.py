"""Hardware diagnostics, outside the control CLI.

    python -m govee_h601e.diag TARGETS SUBCOMMAND [ARGS ...]

Every subcommand is a program: it runs on an open Session and reports ok or FAIL per lamp, like the control CLI. The
module composes frames and programs; it holds no protocol bytes.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

from .arguments import RgbAction, add_command, targets_type, verbose_parent, whole_number, zone_flag
from .config import LampTable, load_lamp_table
from .console import configure_logging, execute, print_fail
from .errors import ConfigError, H601EError
from .frames import ZoneFlags, color, zone_baseline, zone_flags_frame
from .programs import (
    Program,
    center_temperature_then_ring_color_program,
    color_check,
    color_submode_check,
    power_answer,
    powered,
    ring_temperature_then_center_color_program,
    static,
    zone_program,
)
from .session import Session
from .values import KELVIN_MAX, KELVIN_MIN, Kelvin, Rgb, Segments, ZoneState

ZONE_HOLD = 6.0
RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)
RING_PALETTE = (
    Rgb(255, 0, 0),
    Rgb(255, 200, 0),
    Rgb(0, 255, 0),
    Rgb(0, 255, 255),
    Rgb(0, 0, 255),
    Rgb(255, 0, 255),
)
ZONE_CYCLE = (
    ZoneState(center=True, ring=True),
    ZoneState(center=True, ring=False),
    ZoneState(center=False, ring=True),
    ZoneState(center=False, ring=False),
    ZoneState(center=True, ring=True),
)


def ident(rgb: Rgb) -> Program:
    """Power on, then one solid color on every segment, to tell lamps apart."""
    return powered([color(rgb)], color_check(Segments.ALL))


def segtest() -> Program:
    """Each ring segment in its own color."""
    frames = [color(RING_PALETTE[index], Segments.ring_segment(index)) for index in range(len(RING_PALETTE))]
    return powered(frames, color_submode_check())


def zonetest(center: Rgb, ring: Rgb) -> Program:
    """Reset the zones, then color the center and the ring separately."""
    frames = [zone_baseline(), color(center, Segments.CENTER), color(ring, Segments.RING)]
    return powered(frames, color_submode_check())


def zonecycle(hold: float = ZONE_HOLD) -> Program:
    """Center red and ring blue, then each zone combination in turn, `hold` seconds apiece."""

    async def program(session: Session) -> None:
        setup = [zone_baseline(), color(RED, Segments.CENTER), color(BLUE, Segments.RING)]
        await powered(setup, color_submode_check())(session)
        for state in ZONE_CYCLE:
            print(f"{session.name}: center={state.center} ring={state.ring}", flush=True)
            await zone_program(state)(session)
            await asyncio.sleep(hold)

    return program


def raw_zones(flags: ZoneFlags) -> Program:
    """One zone frame with the flags given, unchanged. Only the answer to a power read is checked: no read shows
    the zone state, so the effect is not confirmed."""
    return static([zone_flags_frame(flags)], power_answer())


async def gatt(session: Session) -> None:
    """Print the lamp's GATT services and characteristics, one line each. Sends no command. It never awaits, so the
    listings of lamps that run at once do not mix."""
    for service in session.gatt_services():
        print(f"{session.name} SVC {service.uuid}", flush=True)
        for characteristic in service.characteristics:
            print(f"{session.name}     {characteristic.uuid} {','.join(characteristic.properties)}", flush=True)


def build_parser(table: LampTable) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e.diag",
        usage="%(prog)s TARGETS SUBCOMMAND [ARGS ...]",
        description="Hardware diagnostics. Not part of the control CLI.",
        parents=[verbose_parent()],
    )
    parser.add_argument("targets", type=targets_type(table), metavar="TARGETS", help="'all', or lamp names / addresses")
    commands = parser.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    leaf = add_command(commands, "ident", "power on, then one solid color on every segment", lambda a: ident(a.rgb))
    leaf.add_argument("rgb", action=RgbAction)
    add_command(commands, "segtest", "each ring segment in its own color", lambda _a: segtest())
    leaf = add_command(
        commands, "zonetest", "reset the zones, then color center and ring", lambda a: zonetest(a.center, a.ring)
    )
    leaf.add_argument("center", action=RgbAction, help="center color")
    leaf.add_argument("ring", action=RgbAction, help="ring color")
    add_command(
        commands, "zonecycle", f"cycle the zone combinations, {ZONE_HOLD:g} seconds each", lambda _a: zonecycle()
    )
    leaf = add_command(
        commands,
        "zones",
        "send raw zone flags A B C (each 0 or 1)",
        lambda a: raw_zones(ZoneFlags(a.a, a.b, a.c)),
    )
    for flag in ("a", "b", "c"):
        leaf.add_argument(flag, type=whole_number(zone_flag), metavar=flag.upper(), help="0 or 1")
    leaf = add_command(
        commands,
        "center-then-ring",
        "center temperature K, then ring color R G B (two frames)",
        lambda a: center_temperature_then_ring_color_program(a.kelvin, a.rgb),
    )
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K", help=f"{KELVIN_MIN}..{KELVIN_MAX}")
    leaf.add_argument("rgb", action=RgbAction)
    leaf = add_command(
        commands,
        "ring-then-center",
        "ring temperature K, then center color R G B (two frames)",
        lambda a: ring_temperature_then_center_color_program(a.kelvin, a.rgb),
    )
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K", help=f"{KELVIN_MIN}..{KELVIN_MAX}")
    leaf.add_argument("rgb", action=RgbAction)
    add_command(commands, "gatt", "list GATT services and characteristics; sends no command", lambda _a: gatt)
    return parser


def main(argv: Sequence[str] | None = None, table: LampTable | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        lamp_table = load_lamp_table() if table is None else table
    except ConfigError as exc:
        return print_fail(str(exc))
    parser = build_parser(lamp_table)
    args = parser.parse_args(arguments)
    configure_logging(vars(args).get("verbose", False))
    try:
        program = args.make(args)
    except (ValueError, H601EError) as exc:
        parser.error(str(exc))
    try:
        return asyncio.run(execute(args.targets, program, lamp_table))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
