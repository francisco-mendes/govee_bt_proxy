"""Command-line interface: parse arguments into domain values, choose a program, print one line per lamp.

    python -m govee_h601e TARGETS COMMAND [ARGS ...]
    python -m govee_h601e scenes

This module holds no protocol bytes and no timing. Those live in frames, programs and session.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import H601EError
from .frames import SpeedEffect
from .programs import (
    Program,
    breathe_program,
    brightness_program,
    chase_program,
    color_program,
    power_program,
    rainbow_program,
    scene_program,
    solid_program,
    speed_effect_program,
    temperature_program,
    zone_program,
)
from .runner import LampResult, Light, SessionOpener, discover_lights, resolve_light, run_on_lights
from .scenes import find, load_library
from .values import (
    DEFAULT_EFFECT_SPEED,
    EffectSpeed,
    Kelvin,
    Percent,
    Rgb,
    Seconds,
    Segments,
    SpeedLevel,
    ZoneState,
)

ALL_KEYWORD = "all"


@dataclass(frozen=True)
class ScanAll:
    """Every lamp that advertises in range."""


Targets = ScanAll | tuple[Light, ...]
Factory = Callable[[argparse.Namespace], Program]


def parse_targets(text: str) -> Targets:
    if text.lower() == ALL_KEYWORD:
        return ScanAll()
    lights: list[Light] = []
    for token in (part.strip() for part in text.split(",")):
        if token.lower() == ALL_KEYWORD:
            raise argparse.ArgumentTypeError(f"'{ALL_KEYWORD}' cannot be combined with other targets")
        try:
            light = resolve_light(token)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
        if light in lights:
            raise argparse.ArgumentTypeError(f"lamp {light.name} is listed twice")
        lights.append(light)
    return tuple(lights)


def whole_number(build: Callable[[int], Any]) -> Callable[[str], Any]:
    """argparse type: an integer passed through `build`, whose ValueError becomes a usage error."""

    def parse(text: str) -> Any:
        try:
            return build(int(text))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    return parse


def _speed_level(value: int) -> SpeedLevel:
    if value not in tuple(SpeedLevel):
        raise ValueError(f"speed must be 0 (slow), 1 (default) or 2 (fast), got {value}")
    return SpeedLevel(value)


def _zone_flag(value: int) -> bool:
    if value not in (0, 1):
        raise ValueError(f"zone flag must be 0 or 1, got {value}")
    return bool(value)


def _seconds(text: str) -> Seconds:
    try:
        return Seconds(float(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


class RgbAction(argparse.Action):
    """Three integers become one validated Rgb."""

    def __init__(self, option_strings: Sequence[str], dest: str, **kwargs: Any) -> None:
        super().__init__(option_strings, dest, nargs=3, type=int, metavar=("R", "G", "B"), **kwargs)

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        try:
            setattr(namespace, self.dest, Rgb(*values))
        except ValueError as exc:
            raise argparse.ArgumentError(self, str(exc)) from None


class _JoinWords(argparse.Action):
    """Words joined by single spaces, so `scene Cherry blossoms` names the scene 'Cherry blossoms'."""

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        setattr(namespace, self.dest, " ".join(values))


def _leaf(subcommands: Any, name: str, help_text: str, make: Factory) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = subcommands.add_parser(name, help=help_text, description=help_text)
    parser.set_defaults(make=make)
    return parser


def _color_command(commands: Any, name: str, help_text: str, segments: Segments) -> None:
    leaf = _leaf(commands, name, help_text, lambda a: color_program(a.rgb, segments))
    leaf.add_argument("rgb", action=RgbAction)


def _fx_command(commands: Any) -> None:
    fx = commands.add_parser("fx", help="built-in ring effect", description="built-in ring effect")
    kinds = fx.add_subparsers(dest="effect", metavar="EFFECT", required=True)
    solid = _leaf(kinds, "solid", "solid color (no speed)", lambda a: solid_program(a.rgb))
    solid.add_argument("rgb", action=RgbAction)
    for kind in SpeedEffect:
        leaf = _leaf(
            kinds,
            kind.value,
            f"{kind.value} ring effect",
            lambda a, k=kind: speed_effect_program(k, a.rgb, a.speed),
        )
        leaf.add_argument("rgb", action=RgbAction)
        leaf.add_argument("--speed", type=whole_number(EffectSpeed), default=DEFAULT_EFFECT_SPEED, help="0..255")


def _anim_command(commands: Any) -> None:
    anim = commands.add_parser("anim", help="software animation on the ring", description="software animation")
    kinds = anim.add_subparsers(dest="animation", metavar="MODE", required=True)
    breathe = _leaf(kinds, "breathe", "breathe in one color", lambda a: breathe_program(a.rgb, a.secs, a.period))
    breathe.add_argument("rgb", action=RgbAction)
    breathe.add_argument("secs", type=_seconds, metavar="SECS")
    breathe.add_argument("period", type=_seconds, metavar="PERIOD")
    chase = _leaf(kinds, "chase", "chase one color around the ring", lambda a: chase_program(a.rgb, a.secs, a.period))
    chase.add_argument("rgb", action=RgbAction)
    chase.add_argument("secs", type=_seconds, metavar="SECS")
    chase.add_argument("period", type=_seconds, metavar="PERIOD")
    rainbow = _leaf(kinds, "rainbow", "rainbow that rotates around the ring", lambda a: rainbow_program(a.secs, a.period))
    rainbow.add_argument("secs", type=_seconds, metavar="SECS")
    rainbow.add_argument("period", type=_seconds, metavar="PERIOD")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e",
        usage="%(prog)s TARGETS COMMAND [ARGS ...]",
        description="Control Govee H601E ceiling lights over local Bluetooth LE.",
        epilog=(
            f"TARGETS is '{ALL_KEYWORD}' (scan for every GVH601E) or a comma-separated list of "
            "L1, L2, L3, L4 and/or device addresses.\n"
            "'python -m govee_h601e scenes' lists the bundled scenes; it needs no target and does not connect."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("targets", type=parse_targets, metavar="TARGETS", help="'all', or L1..L4 / addresses")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    _leaf(commands, "on", "power on", lambda _a: power_program(True))
    _leaf(commands, "off", "power off", lambda _a: power_program(False))

    leaf = _leaf(commands, "bright", "set brightness", lambda a: brightness_program(a.percent))
    leaf.add_argument("percent", type=whole_number(Percent), metavar="PCT", help="0..100")

    leaf = _leaf(commands, "temp", "set white color temperature", lambda a: temperature_program(a.kelvin))
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K", help="2200..6500")

    _color_command(commands, "color", "set a color on the whole lamp", Segments.ALL)
    _color_command(commands, "ring", "set a color on the ring zone", Segments.RING)
    _color_command(commands, "center", "set a color on the center zone", Segments.CENTER)

    leaf = _leaf(
        commands,
        "zone",
        "switch the center and ring zones on (1) or off (0)",
        lambda a: zone_program(ZoneState(center=a.center, ring=a.ring)),
    )
    leaf.add_argument("center", type=whole_number(_zone_flag), metavar="CENTER", help="0 or 1")
    leaf.add_argument("ring", type=whole_number(_zone_flag), metavar="RING", help="0 or 1")

    _fx_command(commands)

    leaf = _leaf(commands, "scene", "play a library scene by name", lambda a: scene_program(find(a.name), a.speed))
    leaf.add_argument("name", nargs="+", action=_JoinWords, metavar="NAME", help="scene name; may contain spaces")
    leaf.add_argument(
        "--speed",
        type=whole_number(_speed_level),
        default=None,
        help="0 slow, 1 default, 2 fast (only for scenes that list 'speed' in `scenes`)",
    )

    _anim_command(commands)
    return parser


def _report(results: Sequence[LampResult]) -> int:
    for result in results:
        print(f"ok {result.light.name}" if result.ok else f"FAIL {result.light.name}: {result.reason}", flush=True)
    return 0 if all(result.ok for result in results) else 1


async def execute(targets: Targets, program: Program, opener: SessionOpener | None = None) -> int:
    """Run `program` on the targets, print one line per lamp, and return 1 if any lamp failed."""
    if isinstance(targets, ScanAll):
        lights = await discover_lights()
        if not lights:
            print("FAIL: no GVH601E lights found", file=sys.stderr, flush=True)
            return 1
        print(f"found {len(lights)} lights: {', '.join(light.name for light in lights)}", flush=True)
    else:
        lights = targets
    return _report(await run_on_lights(lights, program, opener))


def _list_scenes() -> None:
    for scene in load_library():
        speed = "speed" if scene.speed_usable else ""
        print(
            f"{scene.category:<14} {scene.label:<26} code={scene.code.value:<6} "
            f"type={scene.scene_type.name} layout=0x{scene.layout:02x} {speed}".rstrip()
        )


def _scenes_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e scenes",
        description="List the bundled scenes. Needs no target and does not connect.",
    )
    parser.parse_args(list(arguments))
    _list_scenes()
    return 0


def main(argv: Sequence[str] | None = None, opener: SessionOpener | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["scenes"]:
        return _scenes_main(arguments[1:])
    parser = build_parser()
    args = parser.parse_args(arguments)
    try:
        program = args.make(args)
    except (ValueError, H601EError) as exc:
        parser.error(str(exc))
    return asyncio.run(execute(args.targets, program, opener))
