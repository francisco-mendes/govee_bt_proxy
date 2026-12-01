"""Terminal output and discovery for the command-line entry points: one `ok` or `FAIL` line per lamp, on stdout.

Usage errors are argparse's and go to stderr. Everything the commands report goes to stdout, in the same form.
"""

import logging
from collections.abc import Sequence

from .config import Light, LampTable, ScanAll, Targets, light_for_address
from .connector import discover
from .errors import ScanError
from .programs import Program
from .runner import LampResult, SessionOpener, failure_reason, run_on_lights
from .session import TRANSPORT_ERRORS
from .wire import LampReply, Rejected, ServerReply

PACKAGE_LOGGER = "govee_h601e"


def configure_logging(verbose: bool) -> None:
    """Warnings always reach stderr; debug detail, including tracebacks of unexpected errors, only with --verbose."""
    package = logging.getLogger(PACKAGE_LOGGER)
    if not package.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        package.addHandler(handler)
    package.setLevel(logging.DEBUG if verbose else logging.WARNING)


async def discover_lights(table: LampTable) -> tuple[Light, ...]:
    """Every advertising lamp, named from the table where the table knows its address. Raises ScanError."""
    try:
        addresses = await discover()
    except TRANSPORT_ERRORS as exc:
        raise ScanError(f"cannot scan for lights: {failure_reason(exc)}") from exc
    return tuple(light_for_address(address, table) for address in addresses)


def print_fail(message: str) -> int:
    print(f"FAIL: {message}", flush=True)
    return 1


def print_replies(replies: Sequence[ServerReply]) -> int:
    """Print one line per lamp, or the server's rejection, and return the exit code: 0 only if every lamp is ok."""
    code = 0
    for reply in replies:
        if isinstance(reply, Rejected):
            code = print_fail(reply.message)
        elif reply.ok:
            print(f"ok {reply.lamp}", flush=True)
        else:
            print(f"FAIL {reply.lamp}: {reply.reason}", flush=True)
            code = 1
    return code


def lamp_replies(results: Sequence[LampResult]) -> list[LampReply]:
    """One reply per lamp, the wire form of its result."""
    return [LampReply(result.light.name, None if result.ok else result.reason) for result in results]


def print_results(results: Sequence[LampResult]) -> int:
    """Print one line per lamp and return the exit code: 0 only if every lamp is ok."""
    return print_replies(lamp_replies(results))


async def execute(
    targets: Targets, program: Program, table: LampTable, opener: SessionOpener | None = None
) -> int:
    """Run `program` on the targets, print one line per lamp, and return 1 if any lamp failed."""
    if isinstance(targets, ScanAll):
        try:
            lights = await discover_lights(table)
        except ScanError as exc:
            return print_fail(str(exc))
        if not lights:
            return print_fail("no GVH601E lights found")
        print(f"found {len(lights)} lights: {', '.join(light.name for light in lights)}", flush=True)
    else:
        lights = targets
    return print_results(await run_on_lights(lights, program, opener))
