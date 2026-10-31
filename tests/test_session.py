"""Session against FakeLamp: handshake, reply correlation, timeouts, lifecycle, heartbeat and pacing."""

import asyncio
import logging
import unittest
from unittest import mock

import support  # noqa: F401  (sets up the import path)
from support import SESSION_KEY, FakeCharacteristic, FakeLamp, FakeService, connector_for, fast_session
from govee_h601e import session as session_module
from govee_h601e.errors import HandshakeError, NoReplyError
from govee_h601e.frames import Command, brightness, heartbeat, power, power_state, read
from govee_h601e.protocol import ProType, encrypt, frame
from govee_h601e.session import TRANSPORT_ERRORS
from govee_h601e.values import Percent

ORIGINAL_REQUEST_TIMEOUT = session_module.REQUEST_TIMEOUT


def _echo_of(pro: ProType, cmd: int, payload: bytes = b"") -> bytes:
    return frame(pro, cmd, payload)


class Handshake(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_then_request_round_trip(self) -> None:
        lamp = FakeLamp(read_values={Command.POWER: 1})
        async with fast_session(lamp) as session:
            reply = await session.request(read(Command.POWER))
            self.assertTrue(power_state(reply))
        self.assertEqual(lamp.frames, [read(Command.POWER)])
        self.assertEqual(lamp.disconnects, 1)

    async def test_missing_hs1_reply_is_a_handshake_error(self) -> None:
        lamp = FakeLamp(answer_hs1=False)
        session = fast_session(lamp, handshake_timeout=0.05)
        with self.assertRaisesRegex(HandshakeError, "step 1"):
            await session.open()
        self.assertEqual(lamp.disconnects, 1, "a connected lamp is disconnected after a failed open")

    async def test_missing_hs2_reply_is_a_handshake_error(self) -> None:
        lamp = FakeLamp(answer_hs2=False)
        session = fast_session(lamp, handshake_timeout=0.05)
        with self.assertRaisesRegex(HandshakeError, "step 2"):
            await session.open()

    async def test_connect_failure_is_raised_and_nothing_is_disconnected(self) -> None:
        lamp = FakeLamp(fail_connect=TimeoutError())
        session = fast_session(lamp)
        with self.assertRaises(TimeoutError):
            await session.open()
        self.assertEqual(lamp.disconnects, 0)

    async def test_open_twice_is_refused(self) -> None:
        lamp = FakeLamp()
        session = fast_session(lamp)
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
        self.assertEqual(lamp.disconnects, 1)

    async def test_send_and_request_after_close_are_refused(self) -> None:
        lamp = FakeLamp()
        session = fast_session(lamp)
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

    async def test_disconnect_failure_is_logged_not_raised(self) -> None:
        lamp = FakeLamp(fail_disconnect=True)
        session = fast_session(lamp)
        await session.open()
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            await session.close()

    async def test_close_after_failed_open_keeps_the_original_error(self) -> None:
        lamp = FakeLamp(answer_hs1=False, fail_disconnect=True)
        session = fast_session(lamp, handshake_timeout=0.05)
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            with self.assertRaises(HandshakeError):
                await session.open()

    async def test_connector_yields_an_open_session_and_closes_it(self) -> None:
        lamp = FakeLamp(read_values={Command.BRIGHTNESS: 40})
        connector = connector_for({"AA": lamp})
        async with connector.session("AA", "L9") as session:
            self.assertEqual(session.name, "L9")
            reply = await session.request(read(Command.BRIGHTNESS))
            self.assertEqual(reply.payload[0], 40)
        self.assertEqual(lamp.disconnects, 1)


class Correlation(unittest.IsolatedAsyncioTestCase):
    async def test_no_reply_names_the_command(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp) as session:
            with self.assertRaisesRegex(NoReplyError, "no reply to WRITE 0x01 within 0.05 s"):
                await session.request(power(True), timeout=0.05)

    async def test_reply_with_another_key_is_not_delivered_to_the_request(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp) as session:
            pending = asyncio.create_task(session.request(power(True), timeout=0.3))
            await asyncio.sleep(0.01)
            lamp.notify_plain(_echo_of(ProType.WRITE, Command.BRIGHTNESS, b"\x05"), SESSION_KEY)
            await asyncio.sleep(0.01)
            self.assertFalse(pending.done())
            lamp.notify_plain(_echo_of(ProType.WRITE, Command.POWER, b"\x01"), SESSION_KEY)
            reply = await pending
            self.assertEqual(reply.key, (ProType.WRITE, Command.POWER))

    async def test_same_key_reply_during_the_quarantine_is_ignored(self) -> None:
        # Request A times out. Its reply arrives while request B (same key) waits out the late-reply
        # window, so B must receive its own reply, not the late one.
        lamp = FakeLamp(echo=False, read_values={Command.POWER: 1})
        async with fast_session(lamp, late_reply_window=0.2) as session:
            with self.assertRaises(NoReplyError):
                await session.request(read(Command.POWER), timeout=0.02)
            loop = asyncio.get_running_loop()
            started = loop.time()
            second = asyncio.create_task(session.request(read(Command.POWER), timeout=1.0))
            await asyncio.sleep(0.02)
            lamp.notify_plain(_echo_of(ProType.READ, Command.POWER, b"\x07"), SESSION_KEY)
            lamp.echo = True
            reply = await second
            self.assertEqual(reply.payload[0], 1, "the late reply (7) must not be taken by request B")
            self.assertGreaterEqual(loop.time() - started, 0.2 - 0.03)

    async def test_same_key_reply_after_the_window_is_taken_by_the_next_request(self) -> None:
        # Documented limit: the window is bounded. A reply that arrives after it is indistinguishable
        # from the next request's own reply, so the next request takes it.
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp, late_reply_window=0.05) as session:
            with self.assertRaises(NoReplyError):
                await session.request(read(Command.POWER), timeout=0.02)
            await asyncio.sleep(0.08)
            nxt = asyncio.create_task(session.request(read(Command.POWER), timeout=1.0))
            await asyncio.sleep(0.01)
            lamp.notify_plain(_echo_of(ProType.READ, Command.POWER, b"\x07"), SESSION_KEY)
            reply = await nxt
            self.assertEqual(reply.payload[0], 7)

    async def test_reply_arriving_after_its_future_was_cancelled_does_not_raise(self) -> None:
        # Reproduces the race: the timeout cancelled the future, but its registration was still in place
        # when the reply was handled. set_result on a cancelled future would raise InvalidStateError.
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


class Heartbeat(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_waits_for_idle_time(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp, heartbeat_interval=0.05) as session:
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
        session = fast_session(lamp, heartbeat_interval=0.02)
        await session.open()
        lamp.fail_writes = True
        with self.assertLogs("govee_h601e.session", logging.WARNING):
            await asyncio.sleep(0.06)
        with self.assertRaises(OSError):
            await session.send(power(True))
        await session.close()


class Pacing(unittest.IsolatedAsyncioTestCase):
    async def test_send_all_pauses_after_every_frame(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp) as session:
            await session.send_all([power(True), power(False), power(True)], gap=0.05)
        gaps = [b[0] - a[0] for a, b in zip(lamp.writes, lamp.writes[1:])]
        self.assertTrue(all(gap >= 0.045 for gap in gaps), gaps)
        self.assertEqual(len(lamp.writes), 3)

    async def test_default_gap_is_read_at_call_time(self) -> None:
        lamp = FakeLamp(echo=False)
        async with fast_session(lamp) as session:
            with mock.patch.object(session_module, "FRAME_GAP", 0.0):
                await session.send_all([power(True), power(False)])
        self.assertLess(lamp.writes[1][0] - lamp.writes[0][0], 0.05)


class GattInventory(unittest.IsolatedAsyncioTestCase):
    async def test_services_are_snapshotted_into_plain_values(self) -> None:
        lamp = FakeLamp(
            services=[FakeService("svc-1", [FakeCharacteristic("char-a", ["write", "notify"])])],
        )
        async with fast_session(lamp) as session:
            (service,) = session.gatt_services()
        self.assertEqual(service.uuid, "svc-1")
        self.assertEqual(service.characteristics[0].properties, ("write", "notify"))


class TransportErrorSet(unittest.TestCase):
    def test_transport_errors_are_the_expected_set(self) -> None:
        self.assertEqual(set(TRANSPORT_ERRORS), {session_module.BleakError, OSError, TimeoutError})


if __name__ == "__main__":
    unittest.main()
