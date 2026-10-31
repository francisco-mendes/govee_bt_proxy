"""Terminal output and discovery for the command-line entry points: one `ok` or `FAIL` line per lamp, on stdout.

Usage errors are argparse's and go to stderr. Everything the commands report goes to stdout, in the same form.
"""

import logging
from collections.abc import Sequence

from .config import Light, LampTable, ScanAll, Targets, light_for_address
from .connector import discover
from .programs import Program
from .runner import LampResult, SessionOpener, run_on_lights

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
    """Every advertising lamp, named from the table where the table knows its address."""
    return tuple(light_for_address(address, table) for address in await discover())


def print_fail(message: str) -> int:
    print(f"FAIL: {message}", flush=True)
    return 1


def print_results(results: Sequence[LampResult]) -> int:
    """Print one line per lamp and return the exit code: 0 only if every lamp is ok."""
    for result in results:
        print(f"ok {result.light.name}" if result.ok else f"FAIL {result.light.name}: {result.reason}", flush=True)
    return 0 if all(result.ok for result in results) else 1


async def execute(
    targets: Targets, program: Program, table: LampTable, opener: SessionOpener | None = None
) -> int:
    """Run `program` on the targets, print one line per lamp, and return 1 if any lamp failed."""
    if isinstance(targets, ScanAll):
        lights = await discover_lights(table)
        if not lights:
            return print_fail("no GVH601E lights found")
        print(f"found {len(lights)} lights: {', '.join(light.name for light in lights)}", flush=True)
    else:
        lights = targets
    return print_results(await run_on_lights(lights, program, opener))
