"""Command-line interface: parse arguments into domain values, choose a program, print one line per lamp.

    python -m govee_h601e TARGETS COMMAND [ARGS ...]
    python -m govee_h601e scenes

This module holds no protocol bytes and no timing. Those live in frames, programs and session.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import Any

from .arguments import (
    ALL_KEYWORD,
    Factory,
    JoinWords,
    RgbAction,
    add_command,
    seconds,
    speed_level,
    targets_type,
    verbose_parent,
    whole_number,
    zone_flag,
)
from .config import LampTable, load_lamp_table
from .console import configure_logging, execute, print_fail
from .errors import ConfigError, H601EError, SceneError
from .frames import RingEffect
from .programs import (
    breathe_program,
    brightness_program,
    chase_program,
    color_program,
    power_program,
    rainbow_program,
    ring_effect_program,
    scene_program,
    solid_program,
    temperature_program,
    zone_program,
)
from .runner import SessionOpener
from .scenes import bundled_library, find
from .values import DEFAULT_SPEED_BYTE, Kelvin, Percent, Segments, SpeedByte, ZoneState


def _color_command(commands: Any, name: str, help_text: str, segments: Segments) -> None:
    leaf = add_command(commands, name, help_text, lambda a: color_program(a.rgb, segments))
    leaf.add_argument("rgb", action=RgbAction)


def _fx_command(commands: Any) -> None:
    fx = add_command(commands, "fx", "built-in ring effect")
    kinds = fx.add_subparsers(dest="effect", metavar="EFFECT", required=True)
    solid = add_command(kinds, "solid", "solid color (no speed)", lambda a: solid_program(a.rgb))
    solid.add_argument("rgb", action=RgbAction)
    for kind in RingEffect:
        leaf = add_command(
            kinds,
            kind.value,
            f"{kind.value} ring effect",
            lambda a, k=kind: ring_effect_program(k, a.rgb, a.speed),
        )
        leaf.add_argument("rgb", action=RgbAction)
        leaf.add_argument("--speed", type=whole_number(SpeedByte), default=DEFAULT_SPEED_BYTE, help="0..255")


def _timed_leaf(kinds: Any, name: str, help_text: str, make: Factory, *, takes_color: bool) -> None:
    leaf = add_command(kinds, name, help_text, make)
    if takes_color:
        leaf.add_argument("rgb", action=RgbAction)
    leaf.add_argument("secs", type=seconds, metavar="SECS")
    leaf.add_argument("period", type=seconds, metavar="PERIOD")


def _anim_command(commands: Any) -> None:
    anim = add_command(commands, "anim", "software animation on the ring")
    kinds = anim.add_subparsers(dest="animation", metavar="MODE", required=True)
    _timed_leaf(
        kinds, "breathe", "breathe in one color", lambda a: breathe_program(a.rgb, a.secs, a.period), takes_color=True
    )
    _timed_leaf(
        kinds,
        "chase",
        "chase one color around the ring",
        lambda a: chase_program(a.rgb, a.secs, a.period),
        takes_color=True,
    )
    _timed_leaf(
        kinds,
        "rainbow",
        "rainbow that rotates around the ring",
        lambda a: rainbow_program(a.secs, a.period),
        takes_color=False,
    )


def build_parser(table: LampTable) -> argparse.ArgumentParser:
    names = ", ".join(table.names) or "none configured (see the lamp file in the README)"
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e",
        usage="%(prog)s TARGETS COMMAND [ARGS ...]",
        description="Control Govee H601E ceiling lights over local Bluetooth LE.",
        epilog=(
            f"TARGETS is '{ALL_KEYWORD}' (scan for every GVH601E) or a comma-separated list of lamp names "
            f"from the lamp file ({names}) and/or device addresses.\n"
            "'python -m govee_h601e scenes' lists the bundled scenes; it needs no target and does not connect."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[verbose_parent()],
    )
    parser.add_argument("targets", type=targets_type(table), metavar="TARGETS", help="'all', or lamp names / addresses")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    add_command(commands, "on", "power on", lambda _a: power_program(True))
    add_command(commands, "off", "power off", lambda _a: power_program(False))

    leaf = add_command(commands, "bright", "set brightness", lambda a: brightness_program(a.percent))
    leaf.add_argument("percent", type=whole_number(Percent), metavar="PCT", help="0..100")

    leaf = add_command(commands, "temp", "set white color temperature", lambda a: temperature_program(a.kelvin))
    leaf.add_argument("kelvin", type=whole_number(Kelvin), metavar="K", help="2200..6500")

    _color_command(commands, "color", "set a color on the whole lamp", Segments.ALL)
    _color_command(commands, "ring", "set a color on the ring zone", Segments.RING)
    _color_command(commands, "center", "set a color on the center zone", Segments.CENTER)

    leaf = add_command(
        commands,
        "zone",
        "switch the center and ring zones on (1) or off (0)",
        lambda a: zone_program(ZoneState(center=a.center, ring=a.ring)),
    )
    leaf.add_argument("center", type=whole_number(zone_flag), metavar="CENTER", help="0 or 1")
    leaf.add_argument("ring", type=whole_number(zone_flag), metavar="RING", help="0 or 1")

    _fx_command(commands)

    leaf = add_command(
        commands,
        "scene",
        "play a library scene by name",
        lambda a: scene_program(find(bundled_library(), a.name), a.speed),
    )
    leaf.add_argument("name", nargs="+", action=JoinWords, metavar="NAME", help="scene name; may contain spaces")
    leaf.add_argument(
        "--speed",
        type=whole_number(speed_level),
        default=None,
        help="0 slow, 1 default, 2 fast (only for scenes that list 'speed' in `scenes`)",
    )

    _anim_command(commands)
    return parser


def _scenes_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e scenes",
        description="List the bundled scenes. Needs no target and does not connect.",
    )
    parser.parse_args(list(arguments))
    try:
        library = bundled_library()
    except SceneError as exc:
        return print_fail(str(exc))
    for scene in library:
        speed = "speed" if scene.speed_usable else ""
        print(
            f"{scene.category:<14} {scene.label:<26} code={scene.code.value:<6} "
            f"type={scene.scene_type.name} layout=0x{scene.layout:02x} {speed}".rstrip()
        )
    return 0


def main(
    argv: Sequence[str] | None = None,
    opener: SessionOpener | None = None,
    table: LampTable | None = None,
) -> int:
    """Run the CLI. `table` and `opener` are injected by tests; by default the user's lamp file and bleak are used."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["scenes"]:
        return _scenes_main(arguments[1:])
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
    return asyncio.run(execute(args.targets, program, lamp_table, opener))
