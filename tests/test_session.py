"""Session against FakeLamp: handshake on a connected transport, reply correlation, timeouts, lifecycle,
heartbeat and pacing. A Session never connects or disconnects; connector tests cover that."""

import asyncio
import logging
import time
import unittest

import support  # noqa: F401
from support import SESSION_KEY, FakeLamp, fast_session, fast_timing
from govee_h601e.errors import HandshakeError, NoReplyError
from govee_h601e.frames import Command, brightness, heartbeat, power, power_state, read
from govee_h601e.protocol import ProType, decrypt, encrypt, frame
from govee_h601e.session import Session
from govee_h601e.values import Percent


def _echo_of(pro: ProType, cmd: int, payload: bytes = b"") -> bytes:
    return frame(pro, cmd, payload)


class _CountingLamp(FakeLamp):
    def __init__(self) -> None:
        super().__init__()
        self.stop_notify_calls = 0

    async def stop_notify(self, char_specifier: str) -> None:
        self.stop_notify_calls += 1
        await super().stop_notify(char_specifier)


class _StuckHeartbeatLamp(FakeLamp):
    """Holds each heartbeat write until released, then fails it, as a radio that drops mid-write does."""

    def __init__(self) -> None:
        super().__init__()
        self.heartbeat_in_flight = asyncio.Event()
        self.release_heartbeat = asyncio.Event()

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        if self._keyed and decrypt(data, SESSION_KEY) == heartbeat():
            self.heartbeat_in_flight.set()
            await self.release_heartbeat.wait()
            raise OSError("write failed mid-flight")
        await super().write_gatt_char(char_specifier, data, response)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_then_request_round_trip(self) -> None:
        lamp = FakeLamp(power=True)
        async with fast_session(lamp) as session:
            reply = await session.request(read(Command.POWER))
            self.assertTrue(power_state(reply))
        self.assertEqual(lamp.frames, [read(Command.POWER)])
        self.assertFalse(lamp.notifying, "notifications are stopped when the session closes")

    async def test_session_neither_connects_nor_disconnects_its_transport(self) -> None:
        lamp = FakeLamp(connected=True)
        async with fast_session(lamp) as session:
            await session.send(power(True))
        self.assertEqual((lamp.connects, lamp.disconnects), (0, 0))
        self.assertTrue(lamp.connected)

    async def test_missing_hs1_reply_is_a_handshake_error_and_notifications_stop(self) -> None:
        lamp = FakeLamp(answer_hs1=False)
        session = fast_session(lamp, timing=fast_timing(handshake_timeout=0.05))
        with self.assertRaisesRegex(HandshakeError, "step 1"):
            await session.open()
        self.assertFalse(lamp.notifying)

    async def test_missing_hs2_reply_is_a_handshake_error(self) -> None:
        lamp = FakeLamp(answer_hs2=False)
        session = fast_session(lamp, timing=fast_timing(handshake_timeout=0.05))
        with self.assertRaisesRegex(HandshakeError, "step 2"):
            await session.open()

    async def test_open_twice_is_refused(self) -> None:
        session = fast_session(FakeLamp())
        await session.open()
        with self.assertRaisesRegex(RuntimeError, "open\\(\\) called twice"):
            await session.open()
        await session.close()

    async def test_close_twice_is_a_no_op(self) -> None:
        lamp = FakeLamp()
        session = fast_session(lamp)
        await session.open()
        await session.close()
        await session.close()
        self.assertFalse(lamp.notifying)

    async def test_send_and_request_after_close_are_refused(self) -> None:
        session = fast_session(FakeLamp())
        await session.open()
        await session.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await session.send(power(True))
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await session.request(power(True))

    async def test_send_before_open_is_refused(self) -> None:
        session = fast_session(FakeLamp())
        with self.assertRaisesRegex(RuntimeError, "not open"):
            await session.send(power(True))

    async def test_stop_notify_failure_is_logged_not_raised(self) -> None:
        session = fast_session(FakeLamp(fail_stop_notify=True))
        await session.open()
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            await session.close()

    async def test_close_after_failed_open_keeps_the_original_error(self) -> None:
        lamp = FakeLamp(answer_hs1=False, fail_stop_notify=True)
        session = fast_session(lamp, timing=fast_timing(handshake_timeout=0.05))
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            with self.assertRaises(HandshakeError):
                await session.open()

    async def test_closing_after_a_link_failure_does_not_stop_notifications_on_the_dead_link(self) -> None:
        lamp = _CountingLamp()
        session = fast_session(lamp)
        await session.open()
        session.fail_link(ConnectionError("the link dropped"))
        with self.assertNoLogs("govee_h601e.session", logging.WARNING):
            await session.close()
        self.assertEqual(lamp.stop_notify_calls, 0)


class Correlation(unittest.IsolatedAsyncioTestCase):
    async def test_no_reply_names_the_command_and_the_bound(self) -> None:
        lamp = FakeLamp(echo=False, answer_reads=False)
        async with fast_session(lamp, timing=fast_timing(request_timeout=0.05)) as session:
            with self.assertRaisesRegex(NoReplyError, "no reply to WRITE 0x01 within 0.05 s"):
                await session.request(power(True))

    async def test_reply_with_another_key_is_not_delivered_to_the_request(self) -> None:
        lamp = FakeLamp(echo=False, answer_reads=False)
        async with fast_session(lamp, timing=fast_timing(request_timeout=0.3)) as session:
            pending = asyncio.create_task(session.request(power(True)))
            await asyncio.sleep(0.01)
            lamp.notify_plain(_echo_of(ProType.WRITE, Command.BRIGHTNESS, b"\x05"), SESSION_KEY)
            await asyncio.sleep(0.01)
            self.assertFalse(pending.done())
            lamp.notify_plain(_echo_of(ProType.WRITE, Command.POWER, b"\x01"), SESSION_KEY)
            reply = await pending
            self.assertEqual(reply.key, (ProType.WRITE, Command.POWER))

    async def test_same_key_reply_during_the_quarantine_is_not_taken_by_the_next_request(self) -> None:
        # Request A times out. Its late reply (7) arrives while request B (same key) waits out the late-reply
        # window. B must receive the lamp's own answer to B (power off: 0), not the late one.
        lamp = FakeLamp(echo=False, answer_reads=False)
        timing = fast_timing(request_timeout=0.02, late_reply_window=0.2)
        async with fast_session(lamp, timing=timing) as session:
            with self.assertRaises(NoReplyError):
                await session.request(read(Command.POWER))
            second = asyncio.create_task(session.request(read(Command.POWER)))
            await asyncio.sleep(0.02)
            lamp.notify_plain(_echo_of(ProType.READ, Command.POWER, b"\x07"), SESSION_KEY)
            lamp.answer_reads = True
            reply = await second
            self.assertEqual(reply.payload[0], 0)

    async def test_same_key_reply_after_the_window_is_taken_by_the_next_request(self) -> None:
        # Documented limit: the window is bounded. A reply that arrives after it is indistinguishable from the
        # next request's own reply, so the next request takes it.
        lamp = FakeLamp(echo=False, answer_reads=False)
        timing = fast_timing(request_timeout=0.02, late_reply_window=0.05)
        async with fast_session(lamp, timing=timing) as session:
            with self.assertRaises(NoReplyError):
                await session.request(read(Command.POWER))
            await asyncio.sleep(0.08)
            nxt = asyncio.create_task(session.request(read(Command.POWER)))
            await asyncio.sleep(0.01)
            lamp.notify_plain(_echo_of(ProType.READ, Command.POWER, b"\x07"), SESSION_KEY)
            reply = await nxt
            self.assertEqual(reply.payload[0], 7)

    async def test_reply_arriving_after_its_future_was_cancelled_does_not_raise(self) -> None:
        # Reproduces the race: the timeout cancelled the future, but its registration was still in place when
        # the reply was handled. set_result on a cancelled future would raise InvalidStateError.
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            cancelled = asyncio.get_running_loop().create_future()
            cancelled.cancel()
            session._pending[(ProType.READ, Command.POWER)] = cancelled  # white-box: the race window
            raw = encrypt(_echo_of(ProType.READ, Command.POWER, b"\x01"), SESSION_KEY)
            session._on_notify(None, bytearray(raw))  # must not raise
            self.assertTrue(cancelled.cancelled())

    async def test_unknown_and_undecodable_notifications_are_not_fatal(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp) as session:
            lamp.notify_plain(_echo_of(ProType.READ, 0x77), SESSION_KEY)  # nobody asked
            lamp.notify_raw(b"\x00\x01\x02")  # shorter than an AES block
            lamp.notify_raw(bytes(20))  # decrypts to bytes that are not a frame
            await asyncio.sleep(0.01)
            reply = await session.request(power(False))
            self.assertEqual(reply.key, (ProType.WRITE, Command.POWER))

    async def test_fail_link_fails_a_request_waiting_for_its_reply_at_once(self) -> None:
        lamp = FakeLamp(echo=False, answer_reads=False)
        async with fast_session(lamp, timing=fast_timing(request_timeout=5.0)) as session:
            pending = asyncio.create_task(session.request(power(True)))
            await asyncio.sleep(0.01)
            lost = ConnectionError("the link dropped")
            session.fail_link(lost)
            with self.assertRaises(ConnectionError) as raised:
                await asyncio.wait_for(pending, 1)
            self.assertIs(raised.exception, lost)

    async def test_reply_that_lands_in_the_same_loop_pass_as_the_deadline_is_returned(self) -> None:
        # Blocking the loop past the deadline right after the reply is scheduled makes the reply and the timeout
        # fire in one pass, reply first. The request must return that reply, not a bare TimeoutError.
        lamp = FakeLamp(echo=False, answer_reads=False)
        async with fast_session(lamp, timing=fast_timing(request_timeout=0.05)) as session:
            pending = asyncio.create_task(session.request(power(True)))
            await asyncio.sleep(0.01)
            lamp.notify_plain(_echo_of(ProType.WRITE, Command.POWER, b"\x01"), SESSION_KEY)
            time.sleep(0.1)
            reply = await pending
            self.assertEqual(reply.key, (ProType.WRITE, Command.POWER))
            self.assertEqual(reply.payload[0], 1)


class Heartbeat(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_waits_for_idle_time(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp, timing=fast_timing(heartbeat_interval=0.05)) as session:
            for _ in range(8):
                await session.send(brightness(Percent(50)))
                await asyncio.sleep(0.02)  # writes keep the link busy: no heartbeat may interleave
            await asyncio.sleep(0.12)  # now idle: a heartbeat must appear
        beats = [t for t, plain in lamp.writes if plain == heartbeat()]
        self.assertGreaterEqual(len(beats), 1)
        first_beat = beats[0]
        earlier_writes = [t for t, plain in lamp.writes if t < first_beat and plain != heartbeat()]
        self.assertGreaterEqual(first_beat - max(earlier_writes), 0.045)

    async def test_heartbeat_failure_is_reported_by_the_next_write(self) -> None:
        lamp = FakeLamp()
        session = fast_session(lamp, timing=fast_timing(heartbeat_interval=0.02))
        await session.open()
        lamp.fail_writes = True
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            await asyncio.sleep(0.06)
        with self.assertRaises(OSError):
            await session.send(power(True))
        await session.close()

    async def test_a_link_reported_lost_stops_the_heartbeat_and_fails_the_next_write(self) -> None:
        lamp = FakeLamp()
        lost = ConnectionError("the link dropped")
        async with fast_session(lamp, timing=fast_timing(heartbeat_interval=0.02)) as session:
            session.fail_link(lost)
            await asyncio.sleep(0.08)
            with self.assertRaises(ConnectionError):
                await session.send(power(True))
        self.assertNotIn(heartbeat(), lamp.frames)

    async def test_link_failure_recorded_during_an_in_flight_heartbeat_write_is_kept(self) -> None:
        lamp = _StuckHeartbeatLamp()
        session = fast_session(lamp, timing=fast_timing(heartbeat_interval=0.02))
        await session.open()
        await asyncio.wait_for(lamp.heartbeat_in_flight.wait(), 1)
        lost = ConnectionError("the link dropped")
        session.fail_link(lost)
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            lamp.release_heartbeat.set()
            await asyncio.sleep(0.01)  # the failed heartbeat write is handled
        self.assertIs(session.link_failure, lost)
        with self.assertRaises(ConnectionError) as raised:
            await session.send(power(True))
        self.assertIs(raised.exception, lost)
        await session.close()


class Pacing(unittest.IsolatedAsyncioTestCase):
    async def test_send_all_pauses_after_every_frame(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp) as session:
            await session.send_all([power(True), power(False), power(True)], gap=0.05)
        gaps = [b[0] - a[0] for a, b in zip(lamp.writes, lamp.writes[1:])]
        self.assertTrue(all(gap >= 0.045 for gap in gaps), gaps)
        self.assertEqual(len(lamp.writes), 3)


class _HungWriteLamp(FakeLamp):
    """A write that never completes, as a proxy that stops answering mid-write does, once `hang_writes` is set."""

    hang_writes = False

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        if self.hang_writes:
            await asyncio.Event().wait()
        await super().write_gatt_char(char_specifier, data, response)


class Deadlines(unittest.IsolatedAsyncioTestCase):
    async def test_a_request_whose_write_never_completes_fails_within_its_timeout(self) -> None:
        lamp = _HungWriteLamp()
        async with fast_session(lamp, timing=fast_timing(request_timeout=0.05)) as session:
            lamp.hang_writes = True
            with self.assertRaisesRegex(NoReplyError, "no reply to WRITE 0x01"):
                await asyncio.wait_for(session.request(power(True)), 1)

    async def test_a_handshake_whose_write_never_completes_fails_within_its_timeout(self) -> None:
        lamp = _HungWriteLamp()
        lamp.hang_writes = True
        with self.assertRaisesRegex(HandshakeError, "handshake step 1"):
            await asyncio.wait_for(fast_session(lamp).open(), 1)


class LinkFailures(unittest.IsolatedAsyncioTestCase):
    async def test_a_heartbeat_write_that_fails_fails_the_request_waiting_for_its_reply_at_once(self) -> None:
        lamp = FakeLamp(echo=False, answer_reads=False)
        timing = fast_timing(request_timeout=5.0, heartbeat_interval=0.02)
        async with fast_session(lamp, timing=timing) as session:
            pending = asyncio.create_task(session.request(power(True)))
            await asyncio.sleep(0.01)
            lamp.fail_writes = True
            with self.assertLogs("govee_h601e.session", "WARNING"), self.assertRaisesRegex(OSError, "write failed"):
                await asyncio.wait_for(pending, 1)

    async def test_a_request_cancelled_while_waiting_keeps_its_late_reply_from_the_next_request(self) -> None:
        # Request A is cancelled before its reply. Its late reply (7) arrives while request B (same key) waits out the
        # late-reply window, so B must receive the lamp's own answer to B (power off: 0).
        lamp = FakeLamp(echo=False, answer_reads=False)
        timing = fast_timing(request_timeout=5.0, late_reply_window=0.2)
        async with fast_session(lamp, timing=timing) as session:
            first = asyncio.create_task(session.request(read(Command.POWER)))
            await asyncio.sleep(0.01)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(session.request(read(Command.POWER)))
            await asyncio.sleep(0.02)
            lamp.notify_plain(_echo_of(ProType.READ, Command.POWER, b"\x07"), SESSION_KEY)
            lamp.answer_reads = True
            reply = await second
            self.assertEqual(reply.payload[0], 0)

    async def test_a_link_lost_during_the_handshake_fails_the_open_at_once(self) -> None:
        hung = _HungWriteLamp()
        hung.hang_writes = True
        for lamp in (FakeLamp(answer_hs1=False), FakeLamp(answer_hs2=False), hung):
            with self.subTest(lamp=lamp):
                session = fast_session(lamp, timing=fast_timing(handshake_timeout=5.0))
                opening = asyncio.create_task(session.open())
                await asyncio.sleep(0.01)
                lost = ConnectionError("the link dropped")
                session.fail_link(lost)
                with self.assertRaises(ConnectionError) as raised:
                    await asyncio.wait_for(opening, 1)
                self.assertIs(raised.exception, lost)

    async def test_a_failed_command_write_marks_the_link_down(self) -> None:
        lamp = _CountingLamp()
        session = fast_session(lamp)
        await session.open()
        lamp.fail_writes = True
        with self.assertRaises(OSError) as raised:
            await session.send(power(True))
        self.assertIs(session.link_failure, raised.exception)
        await session.close()
        self.assertEqual(lamp.stop_notify_calls, 0)

    async def test_a_failed_heartbeat_is_one_warning_line_and_its_traceback_is_debug(self) -> None:
        lamp = FakeLamp()
        async with fast_session(lamp, timing=fast_timing(heartbeat_interval=0.02)):
            lamp.fail_writes = True
            with self.assertLogs("govee_h601e.session", logging.DEBUG) as logs:
                await asyncio.sleep(0.06)
        (warning,) = [record for record in logs.records if record.levelno == logging.WARNING]
        self.assertIsNone(warning.exc_info)
        self.assertTrue(any(record.levelno == logging.DEBUG and record.exc_info for record in logs.records))


if __name__ == "__main__":
    unittest.main()
