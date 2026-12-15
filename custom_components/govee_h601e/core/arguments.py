"""argparse pieces shared by the control CLI and the diagnostics: value parsers, actions, targets and --verbose.

Imports only the pure layers (config, values), so importing it never loads Bluetooth.
"""

import argparse
from collections.abc import Callable, Sequence
from typing import Any

from .config import Light, LampTable, ScanAll, Targets, resolve_light
from .values import Rgb, Seconds, SpeedLevel

ALL_KEYWORD = "all"
Factory = Callable[[argparse.Namespace], Any]


def parse_targets(text: str, table: LampTable) -> Targets:
    text = text.strip()
    if text.lower() == ALL_KEYWORD:
        return ScanAll()
    lights: list[Light] = []
    for token in (part.strip() for part in text.split(",")):
        if token.lower() == ALL_KEYWORD:
            raise argparse.ArgumentTypeError(f"'{ALL_KEYWORD}' cannot be combined with other targets")
        try:
            light = resolve_light(token, table)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
        if light in lights:
            raise argparse.ArgumentTypeError(f"lamp {light.name} is listed twice")
        lights.append(light)
    return tuple(lights)


def targets_type(table: LampTable) -> Callable[[str], Targets]:
    """An argparse type that resolves TARGETS against the user's lamp table."""

    def parse(text: str) -> Targets:
        return parse_targets(text, table)

    return parse


def whole_number(build: Callable[[int], Any]) -> Callable[[str], Any]:
    """argparse type: an integer passed through `build`, whose ValueError becomes a usage error."""

    def parse(text: str) -> Any:
        try:
            return build(int(text))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    return parse


def speed_level(value: int) -> SpeedLevel:
    try:
        return SpeedLevel(value)
    except ValueError:
        names = ", ".join(f"{level.value} ({level.name.lower()})" for level in SpeedLevel)
        raise ValueError(f"speed must be one of {names}, got {value}") from None


def zone_flag(value: int) -> bool:
    if value not in (0, 1):
        raise ValueError(f"zone flag must be 0 or 1, got {value}")
    return bool(value)


def seconds(text: str) -> Seconds:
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


class JoinWords(argparse.Action):
    """Words joined by single spaces, so `scene Cherry blossoms` names the scene 'Cherry blossoms'."""

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        setattr(namespace, self.dest, " ".join(values))


def verbose_parent() -> argparse.ArgumentParser:
    """Parent parser that adds --verbose. Its default is suppressed, so a subcommand never overrides a value
    given before it."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="log debug detail, including tracebacks of unexpected errors",
    )
    return parent


def add_command(subcommands: Any, name: str, help_text: str, make: Factory | None = None) -> argparse.ArgumentParser:
    """Add a subcommand that accepts --verbose. `make` builds its program from the parsed arguments."""
    leaf: argparse.ArgumentParser = subcommands.add_parser(
        name, help=help_text, description=help_text, parents=[verbose_parent()]
    )
    if make is not None:
        leaf.set_defaults(make=make)
    return leaf
