"""Runner: one result per lamp with isolated failures, and the failure text.

Every test uses a fake transport or a fake opener. None of them can reach a real adapter.
"""

import asyncio
import logging
import unittest
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import support  # noqa: F401
from support import FakeLamp, connector_for, fast_session, fast_timing
from govee_h601e.config import Light
from govee_h601e.errors import HandshakeError, NoReplyError, NotConfirmedError
from govee_h601e.frames import power
from govee_h601e.programs import Program, power_program
from govee_h601e.runner import LampResult, failure_reason, run_on_lights
from govee_h601e.session import Session

L1 = Light("L1", "AA")
L2 = Light("L2", "BB")


class RecordingOpener:
    """A fake opener: records every session it opens and closes. Implements SessionOpener structurally."""

    def __init__(self, lamps: dict[str, FakeLamp]) -> None:
        self._lamps = lamps
        self.events: list[str] = []

    def session(self, target: object, name: str | None = None) -> AbstractAsyncContextManager[Session]:
        assert isinstance(target, str)
        return self._open(target, name or target)

    @asynccontextmanager
    async def _open(self, address: str, name: str) -> AsyncIterator[Session]:
        self.events.append(f"open {name}")
        try:
            async with fast_session(self._lamps[address], name) as session:
                yield session
        finally:
            self.events.append(f"close {name}")


def _raising(error: BaseException) -> Program:
    async def program(_session: Session) -> None:
        raise error

    return program


class FailureText(unittest.TestCase):
    def test_empty_message_falls_back_to_the_type(self) -> None:
        self.assertEqual(failure_reason(TimeoutError()), "TimeoutError")
        self.assertEqual(LampResult(L1, TimeoutError()).reason, "TimeoutError")

    def test_message_is_used_when_present(self) -> None:
        self.assertEqual(failure_reason(HandshakeError("no reply")), "no reply")
        self.assertEqual(failure_reason(NotConfirmedError("power on: the lamp reports False")), "power on: the lamp reports False")

    def test_unexpected_errors_name_their_type(self) -> None:
        self.assertEqual(failure_reason(RuntimeError("boom")), "unexpected RuntimeError: boom")
        self.assertEqual(failure_reason(KeyError()), "unexpected KeyError")

    def test_success_has_no_reason(self) -> None:
        result = LampResult(L1)
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "")


class RunOnLights(unittest.IsolatedAsyncioTestCase):
    async def test_one_lamp_failing_to_handshake_does_not_affect_the_other(self) -> None:
        lamps = {"AA": FakeLamp(), "BB": FakeLamp(answer_hs1=False)}
        results = await run_on_lights(
            [L1, L2],
            power_program(True),
            connector_for(lamps, timing=fast_timing(handshake_timeout=0.05)),
        )
        self.assertTrue(results[0].ok)
        self.assertIsInstance(results[1].error, HandshakeError)
        self.assertEqual(lamps["AA"].frames[0], power(True))

    async def test_program_failing_on_one_lamp_leaves_the_other_result_intact(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp(), "BB": FakeLamp()})

        async def fails_for_second_lamp(session: Session) -> None:
            if session.name == "L2":
                raise NoReplyError("no reply to WRITE 0x01 within 2 s")
            await power_program(True)(session)

        results = await run_on_lights([L1, L2], fails_for_second_lamp, opener)
        self.assertEqual([result.ok for result in results], [True, False])
        self.assertIn("close L2", opener.events)
        self.assertIn("close L1", opener.events)

    async def test_unexpected_error_is_reported_and_logged_with_a_traceback(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp()})
        with self.assertLogs("govee_h601e.runner", logging.DEBUG) as logged:
            (result,) = await run_on_lights([L1], _raising(ValueError("bad state")), opener)
        self.assertEqual(result.reason, "unexpected ValueError: bad state")
        self.assertTrue(any(record.exc_info for record in logged.records))

    async def test_cancellation_is_not_swallowed(self) -> None:
        opener = RecordingOpener({"AA": FakeLamp()})
        with self.assertRaises(asyncio.CancelledError):
            await run_on_lights([L1], _raising(asyncio.CancelledError()), opener)


if __name__ == "__main__":
    unittest.main()
