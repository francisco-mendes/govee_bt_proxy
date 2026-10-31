"""Hardware integration round: drive all four lamps at once and read each lamp's state back.

    python tests/hw_round_t.py [ROUND]        (ROUND: T, the only round)

Talks to real lamps over Bluetooth, so unittest discovery does not collect it. Exits 0 only when every
check passes, 1 when any check fails, and 2 for an unknown round name.
"""

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # running this file puts tests/ on the path, not the project root

from govee_h601e.errors import H601EError  # noqa: E402
from govee_h601e.frames import Command, brightness_of, mode_of, power_state, read  # noqa: E402
from govee_h601e.programs import Program, brightness_program, color_program, power_program  # noqa: E402
from govee_h601e.programs import scene_program, temperature_program  # noqa: E402
from govee_h601e.protocol import Reply  # noqa: E402
from govee_h601e.runner import LIGHTS, open_sessions  # noqa: E402
from govee_h601e.scenes import find  # noqa: E402
from govee_h601e.session import TRANSPORT_ERRORS, Session  # noqa: E402
from govee_h601e.frames import SubMode  # noqa: E402
from govee_h601e.values import Kelvin, Percent, Rgb, Segments  # noqa: E402

SETTLE = 1.0  # time for a lamp to apply a state change before it is read back
DISTINCT_BRIGHTNESS = (20, 40, 60, 80)  # one value per lamp, in LIGHTS order
START = time.monotonic()
T = TypeVar("T")


@dataclass(frozen=True)
class Check:
    lamp: str
    what: str
    passed: bool
    detail: str


def log(*parts: object) -> None:
    print(f"[{time.monotonic() - START:6.1f}s]", *parts, flush=True)


async def broadcast(sessions: Mapping[str, Session], make: Callable[[str], Program], what: str) -> list[Check]:
    """Run one program per lamp concurrently; each failure becomes a failed check."""
    outcomes = await asyncio.gather(
        *(make(name)(session) for name, session in sessions.items()), return_exceptions=True
    )
    await asyncio.sleep(SETTLE)
    return [
        Check(name, what, not isinstance(outcome, BaseException), _detail(outcome))
        for name, outcome in zip(sessions, outcomes)
    ]


def _detail(outcome: object) -> str:
    if isinstance(outcome, BaseException):
        return str(outcome) or type(outcome).__name__
    return ""


async def expect(
    sessions: Mapping[str, Session],
    cmd: Command,
    decode: Callable[[Reply], T],
    what: str,
    expected: Mapping[str, T],
) -> list[Check]:
    """Read `cmd` back from every lamp and compare with `expected`."""
    outcomes = await asyncio.gather(
        *(_read_back(session, cmd, decode) for session in sessions.values()), return_exceptions=True
    )
    checks = []
    for name, outcome in zip(sessions, outcomes):
        if isinstance(outcome, BaseException):
            checks.append(Check(name, what, False, _detail(outcome)))
        else:
            checks.append(Check(name, what, outcome == expected[name], f"expected={expected[name]} got={outcome}"))
    for check in checks:
        log("PASS" if check.passed else "FAIL", check.lamp, f"{check.what}: {check.detail}")
    return checks


async def _read_back(session: Session, cmd: Command, decode: Callable[[Reply], T]) -> T:
    return decode(await session.request(read(cmd)))


def _same(sessions: Mapping[str, Session], value: T) -> dict[str, T]:
    return {name: value for name in sessions}


async def round_t(sessions: dict[str, Session]) -> list[Check]:
    """Power, brightness (distinct per lamp, so a mix-up shows) and the mode byte, each read back."""
    checks: list[Check] = []
    wanted = dict(zip(sessions, (Percent(value) for value in DISTINCT_BRIGHTNESS)))

    checks += await broadcast(sessions, lambda _n: power_program(True), "power on command")
    checks += await expect(sessions, Command.POWER, power_state, "power on", _same(sessions, True))
    checks += await broadcast(sessions, lambda _n: power_program(False), "power off command")
    checks += await expect(sessions, Command.POWER, power_state, "power off", _same(sessions, False))
    checks += await broadcast(sessions, lambda _n: power_program(True), "power on command")

    checks += await broadcast(sessions, lambda n: brightness_program(wanted[n]), "brightness command")
    checks += await expect(sessions, Command.BRIGHTNESS, brightness_of, "brightness (distinct per lamp)", wanted)
    checks += await broadcast(sessions, lambda _n: brightness_program(Percent(100)), "brightness command")
    checks += await expect(sessions, Command.BRIGHTNESS, brightness_of, "brightness 100", _same(sessions, Percent(100)))

    checks += await broadcast(sessions, lambda _n: color_program(Rgb(255, 0, 0), Segments.ALL), "color command")
    checks += await expect(sessions, Command.MODE, mode_of, "mode after color command", _same(sessions, SubMode.COLOR))

    rainbow = scene_program(find("Rainbow"))
    checks += await broadcast(sessions, lambda _n: rainbow, "scene Rainbow command")
    checks += await expect(sessions, Command.MODE, mode_of, "mode after scene Rainbow", _same(sessions, SubMode.SCENE))

    checks += await broadcast(sessions, lambda _n: temperature_program(Kelvin(4000)), "temperature command")
    checks += await expect(sessions, Command.MODE, mode_of, "mode after temp 4000K", _same(sessions, SubMode.COLOR))

    # Leave the first lamp on and the others off.
    checks += await broadcast(sessions, lambda n: power_program(n == next(iter(sessions))), "final power state")
    return checks


ROUNDS: dict[str, Callable[[dict[str, Session]], Awaitable[list[Check]]]] = {"T": round_t}


async def run(name: str) -> int:
    async with open_sessions(list(LIGHTS.values())) as sessions:
        for lamp in sessions:
            log(f"{lamp} session open")
        checks = await ROUNDS[name](sessions)
    failed = [check for check in checks if not check.passed]
    log(f"SUMMARY: {len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Hardware integration round against all four lamps.")
    parser.add_argument("round", nargs="?", default="T", type=str.upper, choices=sorted(ROUNDS))
    try:
        return asyncio.run(run(parser.parse_args(argv).round))
    except (H601EError, *TRANSPORT_ERRORS) as exc:
        log("FAIL", str(exc) or type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
