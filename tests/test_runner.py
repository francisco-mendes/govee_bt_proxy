"""Runner: the lamp name table, one result per lamp with isolated failures, reasons, and open_sessions cleanup.

Every test uses a fake transport or a fake opener. None of them can reach a real adapter.
"""

import asyncio
import logging
import unittest
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from unittest import mock

import support  # noqa: F401
from support import FakeLamp, connector_for, fast_session
from govee_h601e import runner, session as session_module
from govee_h601e.errors import HandshakeError, NoReplyError
from govee_h601e.frames import power
from govee_h601e.programs import Program, power_program
from govee_h601e.runner import LIGHTS, LampResult, Light, light_for_address, open_sessions, resolve_light, run_on_lights
from govee_h601e.session import Session


class RecordingOpener:
    """A fake connector: records every session it opens and closes. Implements SessionOpener structurally."""

    def __init__(self, lamps: dict[str, FakeLamp]) -> None:
        self._lamps = lamps
        self.events: list[str] = []

    def session(self, address: str, name: str | None = None) -> AbstractAsyncContextManager[Session]:
        return self._open(address, name or address)

    @asynccontextmanager
    async def _open(self, address: str, name: str) -> AsyncIterator[Session]:
        self.events.append(f"open {name}")
        try:
            async with fast_session(self._lamps[address], name) as session:
                yield session
        finally:
            self.events.append(f"close {name}")


class _ShortHandshake(unittest.IsolatedAsyncioTestCase):
    """Handshake failures are awaited for their full timeout, so shorten it for these tests."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(session_module, "HANDSHAKE_TIMEOUT", 0.05))


def _raising(error: BaseException) -> Program:
    async def program(_session: Session) -> None:
        raise error

    return program


class NameTable(unittest.TestCase):
    def test_names_resolve_in_any_case(self) -> None:
        self.assertEqual(resolve_light("l3"), LIGHTS["L3"])
        self.assertEqual(resolve_light("L4"), LIGHTS["L4"])

    def test_known_mac_is_named_from_the_table(self) -> None:
        self.assertEqual(resolve_light("a8:46:74:2a:90:3e"), LIGHTS["L2"])
        self.assertEqual(light_for_address("0c:4e:a0:e1:68:4e").name, "L1")

    def test_unknown_mac_is_named_by_its_address(self) -> None:
        self.assertEqual(light_for_address("de:ad:be:ef:00:01"), Light("DE:AD:BE:EF:00:01", "DE:AD:BE:EF:00:01"))

    def test_typos_are_refused(self) -> None:
        for token in ("L5", "L", "L1x", "0C:4E:A0:E1:68", "", "lamp"):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "unknown lamp"):
                resolve_light(token)


class ReasonText(unittest.TestCase):
    def test_empty_message_falls_back_to_the_type(self) -> None:
        self.assertEqual(LampResult(LIGHTS["L1"], TimeoutError()).reason, "TimeoutError")

    def test_message_is_used_when_present(self) -> None:
        self.assertEqual(LampResult(LIGHTS["L1"], HandshakeError("no reply")).reason, "no reply")

    def test_unexpected_errors_name_their_type(self) -> None:
        self.assertEqual(LampResult(LIGHTS["L1"], RuntimeError("boom")).reason, "unexpected RuntimeError: boom")
        self.assertEqual(LampResult(LIGHTS["L1"], KeyError()).reason, "unexpected KeyError")

    def test_success_has_no_reason(self) -> None:
        result = LampResult(LIGHTS["L1"])
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "")


class RunOnLights(_ShortHandshake):
    async def test_one_lamp_failing_to_handshake_does_not_affect_the_other(self) -> None:
        lamps = {"AA": FakeLamp(), "BB": FakeLamp(answer_hs1=False)}
        results = await run_on_lights(
            [Light("L1", "AA"), Light("L2", "BB")],
            power_program(True),
            connector_for(lamps),
        )
        self.assertTrue(results[0].ok)
        self.assertIsInstance(results[1].error, HandshakeError)
        self.assertEqual(lamps["AA"].frames, [power(True)])

    async def test_program_failing_on_one_lamp_leaves_the_other_result_intact(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp(), "BB": FakeLamp()})

        async def fails_for_second_lamp(session: Session) -> None:
            if session.name == "L2":
                raise NoReplyError("no reply to WRITE 0x01 within 2 s")
            await power_program(True)(session)

        results = await run_on_lights([Light("L1", "AA"), Light("L2", "BB")], fails_for_second_lamp, opener)
        self.assertEqual([result.ok for result in results], [True, False])
        self.assertIn("close L2", opener.events)
        self.assertIn("close L1", opener.events)

    async def test_unexpected_error_is_reported_and_logged_with_a_traceback(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp()})
        with self.assertLogs("govee_h601e.runner", logging.DEBUG) as logged:
            (result,) = await run_on_lights([Light("L1", "AA")], _raising(ValueError("bad state")), opener)
        self.assertEqual(result.reason, "unexpected ValueError: bad state")
        self.assertTrue(any(record.exc_info for record in logged.records))

    async def test_cancellation_is_not_swallowed(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp()})
        with self.assertRaises(asyncio.CancelledError):
            await run_on_lights([Light("L1", "AA")], _raising(asyncio.CancelledError()), opener)


class OpenSessions(_ShortHandshake):
    async def test_yields_sessions_keyed_by_name_and_closes_in_reverse(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp(), "BB": FakeLamp()})
        async with open_sessions([Light("L1", "AA"), Light("L2", "BB")], opener) as sessions:
            self.assertEqual(sorted(sessions), ["L1", "L2"])
        self.assertEqual(opener.events, ["open L1", "open L2", "close L2", "close L1"])

    async def test_every_session_is_closed_when_the_body_fails(self) -> None:
        lamps = {"AA": FakeLamp(), "BB": FakeLamp()}
        with self.assertRaises(RuntimeError):
            async with open_sessions([Light("L1", "AA"), Light("L2", "BB")], connector_for(lamps)):
                raise RuntimeError("body failed")
        self.assertEqual((lamps["AA"].disconnects, lamps["BB"].disconnects), (1, 1))

    async def test_a_lamp_that_cannot_open_closes_the_ones_already_open(self) -> None:
        lamps = {"AA": FakeLamp(), "BB": FakeLamp(answer_hs2=False)}
        with self.assertRaises(HandshakeError):
            async with open_sessions([Light("L1", "AA"), Light("L2", "BB")], connector_for(lamps)):
                pass
        self.assertEqual(lamps["AA"].disconnects, 1)


class ScanNaming(unittest.IsolatedAsyncioTestCase):
    async def test_discovered_addresses_are_named_from_the_table(self) -> None:
        discover = mock.AsyncMock(return_value=["A8:46:74:2A:90:3E"])
        with mock.patch.object(runner, "discover", discover):
            lights = await runner.discover_lights()
        self.assertEqual(lights, (LIGHTS["L2"],))


if __name__ == "__main__":
    unittest.main()
