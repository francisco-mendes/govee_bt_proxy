"""Hardware diagnostics, outside the control CLI.

    python -m govee_h601e.diag TARGETS SUBCOMMAND [ARGS ...]
    python -m govee_h601e.diag L1,L2,L3,L4 round-a

Every subcommand except `gatt` is a program: it sends frames through a Session and reports ok or FAIL per lamp,
like the control CLI. `gatt` only reads the lamp's GATT table and sends nothing. Round A is visual: it holds each
state so that a person can look. The module composes frames and programs; it holds no protocol bytes.
"""

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass

from .arguments import RgbAction, add_command, targets_type, verbose_parent, whole_number, zone_flag
from .config import LampTable, Light, ScanAll, Targets, load_lamp_table
from .connector import Connector
from .console import configure_logging, discover_lights, execute, print_fail, print_results
from .errors import ConfigError, H601EError, ScanError
from .frames import ZoneFlags, brightness, color, temperature, zone_baseline, zone_flags_frame
from .programs import (
    Program,
    brightness_program,
    center_temperature_then_ring_color_program,
    chase_program,
    color_check,
    color_program,
    color_submode_check,
    power_program,
    powered,
    rainbow_program,
    ring_temperature_then_center_color_program,
    scene_program,
    static,
    temperature_check,
    temperature_program,
    zone_program,
    power_answer,
)
from .runner import LampOpenError, LampResult, SessionOpener, failure_reason, open_sessions
from .scenes import Scene, bundled_library, find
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


def gatt_lines(session: Session) -> list[str]:
    """The GATT services and characteristics of a connected lamp, one line each."""
    lines: list[str] = []
    for service in session.gatt_services():
        lines.append(f"{session.name} SVC {service.uuid}")
        for characteristic in service.characteristics:
            lines.append(f"{session.name}     {characteristic.uuid} {','.join(characteristic.properties)}")
    return lines


@dataclass(frozen=True)
class Step:
    """One visible state of round A: `program` runs, then the lamp is left alone for `hold` seconds."""

    label: str
    program: Program
    hold: float = 0.0


async def _play(session: Session, steps: Sequence[Step]) -> None:
    for step in steps:
        print(f"{session.name}: {step.label}", flush=True)
        await step.program(session)
        await asyncio.sleep(step.hold)


def round_a_plan(lamps: Mapping[str, Light], library: Sequence[Scene]) -> dict[Light, tuple[Step, ...]]:
    """What each round-A lamp shows, keyed by the lamp's name in `lamps` (one entry per ROUND_A_LAMPS name).

    Raises SceneError when a scene the round needs is not in `library`. Built before any lamp is connected.
    """
    l1, l2, l3, l4 = (lamps[name] for name in ROUND_A_LAMPS)
    return {
        l1: (
            Step(
                "ON, all red",
                powered([brightness(Percent(100)), color(RED)], color_check(Segments.ALL)),
                ROUND_A_HOLD,
            ),
            Step("CENTER OFF (ring should stay red)", zone_program(ZoneState(center=False, ring=True)), ROUND_A_HOLD),
            Step("CENTER ON (red again)", zone_program(ZoneState(center=True, ring=True)), ROUND_A_HOLD),
            Step("RING ONLY -> blue (center stays red)", color_program(BLUE, Segments.RING), ROUND_A_HOLD),
            Step("CENTER ONLY -> magenta (ring stays blue)", color_program(MAGENTA, Segments.CENTER), ROUND_A_HOLD),
        ),
        l2: (
            Step(
                "ON, 2700K warm (all)",
                powered([brightness(Percent(100)), temperature(Kelvin(2700))], temperature_check(Kelvin(2700))),
                ROUND_A_HOLD,
            ),
            Step("brightness 20%", brightness_program(Percent(20)), ROUND_A_HOLD),
            Step("brightness 100%", brightness_program(Percent(100)), ROUND_A_HOLD),
            Step("6500K cool", temperature_program(Kelvin(6500)), ROUND_A_HOLD),
            Step(
                "CENTER 2700K, then RING orange",
                center_temperature_then_ring_color_program(Kelvin(2700), ORANGE),
                ROUND_A_HOLD,
            ),
            Step(
                "RING 2700K, then CENTER magenta",
                ring_temperature_then_center_color_program(Kelvin(2700), MAGENTA),
                ROUND_A_HOLD,
            ),
        ),
        l3: tuple(
            Step(f"scene {name}", scene_program(find(library, name)), SCENE_HOLD)
            for name in ("Aurora", "Rainbow", "Deep sea")
        ),
        l4: (
            Step("ON", power_program(True)),
            Step("ring chase blue 12 s (center dark)", chase_program(BLUE, Seconds(12), Seconds(2))),
            Step("ring rainbow 12 s", rainbow_program(Seconds(12), Seconds(4))),
        ),
    }


async def round_a(sessions: Mapping[str, Session], plan: Mapping[Light, Sequence[Step]]) -> tuple[LampResult, ...]:
    """Play every lamp's steps concurrently. A lamp's failure is its own result; the others run to their end.

    Call it while the sessions are open, so that they close only after every lamp's steps have ended.
    """
    lights = tuple(plan)
    outcomes = await asyncio.gather(
        *(_play(sessions[light.name], plan[light]) for light in lights), return_exceptions=True
    )
    return tuple(
        LampResult(light, outcome if isinstance(outcome, BaseException) else None)
        for light, outcome in zip(lights, outcomes)
    )


def round_a_lights(targets: Targets, parser: argparse.ArgumentParser) -> tuple[Light, ...]:
    if isinstance(targets, ScanAll) or sorted(light.name.upper() for light in targets) != sorted(ROUND_A_LAMPS):
        parser.error(f"round-a needs exactly the lamps {','.join(ROUND_A_LAMPS)} from the lamp file")
    return targets


async def play_round(
    plan: Mapping[Light, Sequence[Step]], opener: SessionOpener | None = None
) -> tuple[LampResult, ...]:
    """Connect each lamp of the plan, play the round on those that opened, and give one result per lamp in plan order.

    A lamp that cannot be opened fails alone, as a lamp whose program fails does: the others still play. Every session
    that opened closes after the round has ended.
    """
    source = Connector() if opener is None else opener
    failed: dict[Light, LampResult] = {}
    async with AsyncExitStack() as stack:
        sessions: dict[str, Session] = {}
        for light in plan:
            try:
                sessions[light.name] = await stack.enter_async_context(source.session(light.address, light.name))
            except Exception as exc:
                failed[light] = LampResult(light, exc)
        played = {light: steps for light, steps in plan.items() if light.name in sessions}
        results = {result.light: result for result in await round_a(sessions, played)}
    return tuple(failed[light] if light in failed else results[light] for light in plan)


async def run_round_a(
    lights: tuple[Light, ...],
    opener: SessionOpener | None = None,
    library: Sequence[Scene] | None = None,
) -> int:
    """Plan the round, then connect the lamps and play it. A plan that cannot be built connects nothing."""
    try:
        plan = round_a_plan(
            {light.name.upper(): light for light in lights}, bundled_library() if library is None else library
        )
    except H601EError as exc:
        return print_fail(failure_reason(exc))
    return print_results(await play_round(plan, opener))


async def run_gatt(targets: Targets, table: LampTable, opener: SessionOpener | None = None) -> int:
    """Print the GATT table of each lamp. Nothing is sent. With `all` and no lamp found, that is a failure."""
    try:
        lights = await discover_lights(table) if isinstance(targets, ScanAll) else targets
    except ScanError as exc:
        return print_fail(str(exc))
    if not lights:
        return print_fail("no GVH601E lights found")
    try:
        async with open_sessions(lights, opener) as sessions:
            for session in sessions.values():
                for line in gatt_lines(session):
                    print(line, flush=True)
    except LampOpenError as exc:
        return print_fail(str(exc))
    return 0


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
    leaf.add_argument("center", action=RgbAction)
    leaf.add_argument("ring", action=RgbAction)
    add_command(commands, "zonecycle", "cycle the zone combinations, ZONE_HOLD seconds each", lambda _a: zonecycle())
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
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K")
    leaf.add_argument("rgb", action=RgbAction)
    leaf = add_command(
        commands,
        "ring-then-center",
        "ring temperature K, then center color R G B (two frames)",
        lambda a: ring_temperature_then_center_color_program(a.kelvin, a.rgb),
    )
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K")
    leaf.add_argument("rgb", action=RgbAction)
    add_command(commands, "gatt", "list GATT services and characteristics; sends nothing")
    add_command(commands, "round-a", f"visual round on {','.join(ROUND_A_LAMPS)} at once")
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
    if args.command == "round-a":
        return asyncio.run(run_round_a(round_a_lights(args.targets, parser)))
    if args.command == "gatt":
        return asyncio.run(run_gatt(args.targets, lamp_table))
    try:
        program = args.make(args)
    except (ValueError, H601EError) as exc:
        parser.error(str(exc))
    return asyncio.run(execute(args.targets, program, lamp_table))


if __name__ == "__main__":
    raise SystemExit(main())
