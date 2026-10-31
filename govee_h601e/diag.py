"""Hardware diagnostics, outside the control CLI.

    python -m govee_h601e.diag TARGETS SUBCOMMAND [ARGS ...]
    python -m govee_h601e.diag L1,L2,L3,L4 round-a

Every subcommand is a program: it sends frames through a Session and reports ok or FAIL per lamp, like the
control CLI. The module holds no protocol bytes; it composes frames and programs from the lower layers.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence

from .cli import RgbAction, ScanAll, Targets, execute, parse_targets, whole_number
from .errors import H601EError
from .frames import ZoneFlags, brightness, color, power, temperature, zone_baseline, zone_flags_frame
from .programs import (
    Program,
    brightness_program,
    chase_program,
    color_program,
    power_program,
    powered,
    rainbow_program,
    scene_program,
    static,
    temperature_program,
    zone_program,
)
from .scenes import find
from .runner import EXPECTED_ERRORS, Light, open_sessions
from .session import Session
from .values import Kelvin, Percent, Rgb, Seconds, Segments, ZoneState

ROUND_A_LAMPS = ("L1", "L2", "L3", "L4")
ROUND_A_HOLD = 6.0
SCENE_HOLD = 9.0
ZONE_HOLD = 6.0
RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)
MAGENTA = Rgb(255, 0, 255)
ORANGE = Rgb(255, 128, 0)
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
    return powered([color(rgb)])


def segtest() -> Program:
    """Each ring segment in its own color."""
    return powered([color(RING_PALETTE[index], Segments.ring_segment(index)) for index in range(len(RING_PALETTE))])


def zonetest(center: Rgb, ring: Rgb) -> Program:
    """Reset the zones, then color the center and the ring separately."""
    return powered([zone_baseline(), color(center, Segments.CENTER), color(ring, Segments.RING)])


def zonecycle() -> Program:
    """Center red and ring blue, then each zone combination in turn, ZONE_HOLD seconds apiece."""

    async def program(session: Session) -> None:
        await powered([zone_baseline(), color(RED, Segments.CENTER), color(BLUE, Segments.RING)])(session)
        for state in ZONE_CYCLE:
            print(f"{session.name}: center={state.center} ring={state.ring}", flush=True)
            await zone_program(state)(session)
            await session.pause(ZONE_HOLD)

    return program


def gatt() -> Program:
    """List the GATT services and characteristics of the connected lamp. Sends nothing."""

    async def program(session: Session) -> None:
        for service in session.gatt_services():
            print(f"SVC {service.uuid}", flush=True)
            for characteristic in service.characteristics:
                print(f"    {characteristic.uuid} {','.join(characteristic.properties)}", flush=True)

    return program


async def _step(session: Session, label: str, program: Program, hold: float) -> None:
    print(f"{session.name}: {label}", flush=True)
    await program(session)
    await session.pause(hold)


async def round_a(sessions: dict[str, Session]) -> None:
    """Visual round on four lamps at once: zones, color temperature, scenes and animations."""
    l1, l2, l3, l4 = (sessions[name] for name in ROUND_A_LAMPS)

    async def lamp1() -> None:
        await _step(l1, "ON, all red", static([power(True), brightness(Percent(100)), color(RED)]), ROUND_A_HOLD)
        await _step(l1, "CENTRE OFF (ring should stay red)", zone_program(ZoneState(center=False, ring=True)), ROUND_A_HOLD)
        await _step(l1, "CENTRE ON (red again)", zone_program(ZoneState(center=True, ring=True)), ROUND_A_HOLD)
        await _step(l1, "RING ONLY -> blue (center stays red)", color_program(BLUE, Segments.RING), ROUND_A_HOLD)
        await _step(l1, "CENTRE ONLY -> magenta (ring stays blue)", color_program(MAGENTA, Segments.CENTER), ROUND_A_HOLD)

    async def lamp2() -> None:
        await _step(
            l2,
            "ON, 2700K warm (all)",
            static([power(True), brightness(Percent(100)), temperature(Kelvin(2700))]),
            ROUND_A_HOLD,
        )
        await _step(l2, "brightness 20%", brightness_program(Percent(20)), ROUND_A_HOLD)
        await _step(l2, "brightness 100%", brightness_program(Percent(100)), ROUND_A_HOLD)
        await _step(l2, "6500K cool", temperature_program(Kelvin(6500)), ROUND_A_HOLD)
        await _step(l2, "orange all", color_program(ORANGE), ROUND_A_HOLD)

    async def lamp3() -> None:
        for name in ("Aurora", "Rainbow", "Deep sea"):
            print(f"{l3.name}: scene {name}", flush=True)
            await scene_program(find(name))(l3)
            await l3.pause(SCENE_HOLD)

    async def lamp4() -> None:
        print(f"{l4.name}: ring chase blue 12s (center dark)", flush=True)
        await power_program(True)(l4)
        await chase_program(BLUE, Seconds(12), Seconds(2))(l4)
        print(f"{l4.name}: ring rainbow 12s", flush=True)
        await rainbow_program(Seconds(12), Seconds(4))(l4)

    await asyncio.gather(lamp1(), lamp2(), lamp3(), lamp4())


def _round_a_lights(targets: Targets, parser: argparse.ArgumentParser) -> tuple[Light, ...]:
    if isinstance(targets, ScanAll) or sorted(light.name for light in targets) != sorted(ROUND_A_LAMPS):
        parser.error(f"round-a needs exactly the targets {','.join(ROUND_A_LAMPS)}")
    return targets


async def _run_round_a(lights: tuple[Light, ...]) -> int:
    try:
        async with open_sessions(lights) as sessions:
            await round_a(sessions)
    except EXPECTED_ERRORS as exc:
        print(f"FAIL: {exc or type(exc).__name__}", flush=True)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e.diag",
        usage="%(prog)s TARGETS SUBCOMMAND [ARGS ...]",
        description="Hardware diagnostics. Not part of the control CLI.",
    )
    parser.add_argument("targets", type=parse_targets, metavar="TARGETS", help="'all', or L1..L4 / addresses")
    commands = parser.add_subparsers(dest="command", metavar="SUBCOMMAND", required=True)

    def leaf(name: str, help_text: str, make: Callable[[argparse.Namespace], Program] | None) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text)
        if make is not None:
            sub.set_defaults(make=make)
        return sub

    leaf("ident", "power on, then one solid color on every segment", lambda a: ident(a.rgb)).add_argument(
        "rgb", action=RgbAction
    )
    leaf("segtest", "each ring segment in its own color", lambda _a: segtest())
    sub = leaf("zonetest", "reset the zones, then color center and ring", lambda a: zonetest(a.center, a.ring))
    sub.add_argument("center", action=RgbAction)
    sub.add_argument("ring", action=RgbAction)
    leaf("zonecycle", "cycle the zone combinations, ZONE_HOLD seconds each", lambda _a: zonecycle())
    sub = leaf(
        "zones",
        "send raw zone flags A B C (each 0 or 1)",
        lambda a: static([zone_flags_frame(ZoneFlags(a.a, a.b, a.c))]),
    )
    for flag in ("a", "b", "c"):
        sub.add_argument(flag, type=whole_number(int), metavar=flag.upper())
    leaf("gatt", "list GATT services and characteristics", lambda _a: gatt())
    leaf("round-a", f"visual round on {','.join(ROUND_A_LAMPS)} at once", None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.command == "round-a":
        return asyncio.run(_run_round_a(_round_a_lights(args.targets, parser)))
    try:
        program = args.make(args)
    except (ValueError, H601EError) as exc:
        parser.error(str(exc))
    return asyncio.run(execute(args.targets, program))


if __name__ == "__main__":
    raise SystemExit(main())
