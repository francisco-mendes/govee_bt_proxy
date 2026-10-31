"""Hardware integration round T: drive the four lamps of the lamp file at once, check each step by read-back, and
mark what can only be judged by eye.

Hardware only. Run it by hand (`python tests/hw_round_t.py`); the test suite never runs it. Its steps are ordered so
that each check can fail: a scene is selected before the color and temperature steps that must leave scene mode, and
the ring-after-temperature step follows a temperature step. A check that passes only because the lamp was already in
the state it checks would be a bug in this script, not a finding.
"""

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # running this file puts tests/ on the path, not the project root

from govee_h601e.config import load_lamp_table  # noqa: E402
from govee_h601e.frames import Command, RingEffect, read  # noqa: E402
from govee_h601e.programs import (  # noqa: E402
    Program,
    brightness_program,
    color_program,
    power_program,
    ring_effect_program,
    ring_temperature_then_center_color_program,
    scene_program,
    temperature_program,
    zone_program,
)
from govee_h601e.runner import failure_reason, open_sessions  # noqa: E402
from govee_h601e.scenes import bundled_library, find  # noqa: E402
from govee_h601e.session import Session  # noqa: E402
from govee_h601e.values import DEFAULT_SPEED_BYTE, Kelvin, Percent, Rgb, ZoneState  # noqa: E402

DISTINCT_BRIGHTNESS = (20, 40, 60, 80)  # one value per lamp, in lamp-file order
SCENES = ("Aurora", "Rainbow")
RED = Rgb(255, 0, 0)
BLUE = Rgb(0, 0, 255)
MAGENTA = Rgb(255, 0, 255)
ZONE_TARGETS = (
    ZoneState(center=True, ring=True),
    ZoneState(center=True, ring=False),
    ZoneState(center=False, ring=True),
    ZoneState(center=False, ring=False),
)
START = time.monotonic()


@dataclass(frozen=True)
class RoundTiming:
    settle: float = 1.0  # pause after each step, before the next one
    zone_hold: float = 3.0  # time to look at each zone state


@dataclass(frozen=True)
class Check:
    lamp: str
    label: str
    ok: bool
    detail: str


def log(*parts: object) -> None:
    print(f"[{time.monotonic() - START:6.1f}s]", *parts, flush=True)


async def broadcast(
    sessions: Mapping[str, Session], make: Callable[[str, int], Program], label: str
) -> list[Check]:
    """Run one program per lamp, concurrently. Each lamp's own outcome is one check."""
    names = list(sessions)
    programs = [make(name, index) for index, name in enumerate(names)]
    outcomes = await asyncio.gather(
        *(program(sessions[name]) for program, name in zip(programs, names)), return_exceptions=True
    )
    checks: list[Check] = []
    for name, outcome in zip(names, outcomes):
        ok = not isinstance(outcome, BaseException)
        detail = "" if ok else failure_reason(outcome)
        checks.append(Check(name, label, ok, detail))
        log("PASS" if ok else "FAIL", name, label, detail)
    return checks


async def observe(sessions: Mapping[str, Session]) -> None:
    """Log the raw POWER, BRIGHTNESS and MODE replies of every lamp, unjudged, for the record."""
    for name, session in sessions.items():
        for cmd, what in ((Command.POWER, "POWER"), (Command.BRIGHTNESS, "BRIGHTNESS"), (Command.MODE, "MODE")):
            reply = await session.request(read(cmd))
            log("OBSERVED", name, what, reply.payload.hex())


def visual(label: str) -> None:
    log("VISUAL (not checked by a read)", label, "- compare the lamps by eye")


async def round_t(sessions: Mapping[str, Session], timing: RoundTiming) -> list[Check]:
    library = bundled_library()
    steps: list[tuple[str, Callable[[str, int], Program]]] = [
        ("power on", lambda _name, _i: power_program(True)),
        ("brightness distinct", lambda _name, i: brightness_program(Percent(DISTINCT_BRIGHTNESS[i]))),
        *((f"scene {scene}", lambda _name, _i, scene=scene: scene_program(find(library, scene))) for scene in SCENES),
        ("color red, all segments", lambda _name, _i: color_program(RED)),
        ("temperature 2700 K", lambda _name, _i: temperature_program(Kelvin(2700))),
        (
            "ring 2700 K, then center magenta",
            lambda _name, _i: ring_temperature_then_center_color_program(Kelvin(2700), MAGENTA),
        ),
        (
            "fx breathe blue (answer only)",
            lambda _name, _i: ring_effect_program(RingEffect.BREATHE, BLUE, DEFAULT_SPEED_BYTE),
        ),
    ]
    checks: list[Check] = []
    for label, make in steps:
        checks += await broadcast(sessions, make, label)
        await asyncio.sleep(timing.settle)
    for state in ZONE_TARGETS:
        label = f"zone center={state.center} ring={state.ring} (power only)"
        checks += await broadcast(sessions, lambda _name, _i, state=state: zone_program(state), label)
        visual(label)
        await asyncio.sleep(timing.zone_hold)
    checks += await broadcast(sessions, lambda _name, _i: power_program(False), "power off")
    await observe(sessions)
    return checks


async def run(timing: RoundTiming) -> int:
    table = load_lamp_table()
    if len(table.lights) != 4:
        log("FAIL: round T needs exactly four lamps in the lamp file; found", len(table.lights))
        return 1
    async with open_sessions(table.lights) as sessions:
        checks = await round_t(sessions, timing)
    failed = [check for check in checks if not check.ok]
    log(f"{len(checks) - len(failed)} of {len(checks)} checks ok")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Hardware integration round T against the four lamps in the lamp file.")
    parser.parse_args(argv)
    return asyncio.run(run(RoundTiming()))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
