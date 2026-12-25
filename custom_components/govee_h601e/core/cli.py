"""Command-line interface: parse the arguments, then run the command on a lamp server if one is running, or directly.

    python -m govee_h601e TARGETS COMMAND [ARGS ...]
    python -m govee_h601e scenes

The commands themselves are built in commands. This module holds no protocol bytes and no timing.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from .arguments import verbose_parent
from .client import send
from .commands import ControlCommand, build_parser, command_from
from .config import LampTable, load_lamp_table, socket_path
from .console import configure_logging, execute, print_fail, print_replies
from .errors import ConfigError, H601EError, SceneError, WireError
from .runner import SessionOpener
from .scenes import bundled_library

VERBOSE_FLAGS = ("-v", "--verbose")


def _scenes_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e scenes",
        description="List the bundled scenes. Needs no target and does not connect.",
        parents=[verbose_parent()],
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


async def _run(
    arguments: Sequence[str], command: ControlCommand, table: LampTable, opener: SessionOpener | None, socket: Path
) -> int:
    """Hand the command to a running lamp server. Without one (or with an injected opener), run it directly."""
    if opener is None:
        replies = await send(arguments, socket)
        if replies is not None:
            return print_replies(replies)
    return await execute(command.targets, command.program, table, opener)


def main(
    argv: Sequence[str] | None = None,
    opener: SessionOpener | None = None,
    table: LampTable | None = None,
    socket: Path | None = None,
) -> int:
    """Run the CLI. `table`, `opener` and `socket` are injected by tests; by default the user's lamp file, bleak and
    the lamp server's socket are used. An injected `opener` means the command runs directly, never on a server."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    position = next((index for index, argument in enumerate(arguments) if argument not in VERBOSE_FLAGS), None)
    if position is not None and arguments[position] == "scenes":
        return _scenes_main(arguments[:position] + arguments[position + 1 :])
    try:
        lamp_table = load_lamp_table() if table is None else table
    except ConfigError as exc:
        return print_fail(str(exc))
    parser = build_parser(lamp_table)
    args = parser.parse_args(arguments)
    configure_logging(vars(args).get("verbose", False))
    try:
        command = command_from(args)
    except (ValueError, H601EError) as exc:
        parser.error(str(exc))
    try:
        return asyncio.run(_run(arguments, command, lamp_table, opener, socket_path() if socket is None else socket))
    except WireError as exc:
        return print_fail(str(exc))
    except KeyboardInterrupt:
        return 130
