"""Round T's logic against fake lamps. The hardware script is imported, never run as a program: its main() and
run() are not called, so no adapter is touched."""

import contextlib
import io
import unittest

import support  # noqa: F401
from support import TABLE, FakeLamp, connector_for
import hw_round_t
from govee_h601e.frames import Command
from govee_h601e.runner import open_sessions

NO_WAIT = hw_round_t.RoundTiming(settle=0.0, zone_hold=0.0)


async def _round(lamps: dict[str, FakeLamp]) -> list[hw_round_t.Check]:
    lights = TABLE.lights
    opener = connector_for({light.address: lamps[light.name] for light in lights})
    with contextlib.redirect_stdout(io.StringIO()):
        async with open_sessions(lights, opener) as sessions:
            return await hw_round_t.round_t(sessions, NO_WAIT)


def _lamps(**overrides: FakeLamp) -> dict[str, FakeLamp]:
    lamps = {light.name: FakeLamp() for light in TABLE.lights}
    lamps.update(overrides)
    return lamps


class RoundT(unittest.IsolatedAsyncioTestCase):
    async def test_every_check_passes_against_a_lamp_that_takes_every_frame(self) -> None:
        checks = await _round(_lamps())
        self.assertEqual(len(checks), 4 * (8 + 4 + 1))  # 8 broadcast steps, 4 zone steps, power off, per lamp
        self.assertEqual([check for check in checks if not check.ok], [])

    async def test_one_lamp_that_drops_mode_writes_fails_only_its_own_checks(self) -> None:
        checks = await _round(_lamps(L3=FakeLamp(ignore_commands={Command.MODE})))
        failed = [check for check in checks if not check.ok]
        self.assertTrue(failed)
        self.assertEqual({check.lamp for check in failed}, {"L3"})
        self.assertIn("scene Aurora", {check.label for check in failed})
        self.assertTrue(all(check.lamp == "L3" for check in checks if not check.ok))
        healthy = [check for check in checks if check.lamp != "L3"]
        self.assertTrue(all(check.ok for check in healthy))

    async def test_zone_steps_check_power_only(self) -> None:
        checks = await _round(_lamps())
        zone = [check for check in checks if check.label.startswith("zone ")]
        self.assertEqual(len(zone), 4 * 4)
        self.assertTrue(all("(power only)" in check.label for check in zone))

    async def test_observed_replies_are_logged_for_the_record(self) -> None:
        lamps = _lamps()
        out = io.StringIO()
        lights = TABLE.lights
        opener = connector_for({light.address: lamps[light.name] for light in lights})
        with contextlib.redirect_stdout(out):
            async with open_sessions(lights, opener) as sessions:
                await hw_round_t.observe(sessions)
        self.assertEqual(out.getvalue().count("OBSERVED"), 4 * 3)


if __name__ == "__main__":
    unittest.main()
