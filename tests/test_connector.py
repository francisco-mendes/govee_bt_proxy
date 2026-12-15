"""Connector: owns connect, disconnect and the connect lock. Uses fake transports only; BleakClient is never
constructed with a real adapter."""

import asyncio
import logging
import unittest
from unittest import mock

import support  # noqa: F401
from support import FakeLamp, connector_for, fast_timing
from govee_h601e import connector as connector_module
from govee_h601e.connector import Connector, target_label
from govee_h601e.errors import HandshakeError
from govee_h601e.frames import Command, read
from govee_h601e.frames import power_state


class _Device:
    """Stands in for a bleak BLEDevice: a target with an address."""

    def __init__(self, address: str) -> None:
        self.address = address


class Ownership(unittest.IsolatedAsyncioTestCase):
    async def test_connects_once_runs_the_session_and_disconnects(self) -> None:
        lamp = FakeLamp(power=True)
        async with connector_for({"AA": lamp}).session("AA", "L9") as session:
            self.assertEqual(session.name, "L9")
            self.assertTrue(power_state(await session.request(read(Command.POWER))))
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 1))
        self.assertFalse(lamp.connected)

    async def test_connect_failure_is_raised_and_nothing_is_disconnected(self) -> None:
        lamp = FakeLamp(fail_connect=TimeoutError())
        with self.assertRaises(TimeoutError):
            async with connector_for({"AA": lamp}).session("AA"):
                pass
        self.assertEqual(lamp.disconnects, 0)

    async def test_failed_handshake_disconnects_the_client(self) -> None:
        lamp = FakeLamp(answer_hs1=False)
        connector = connector_for({"AA": lamp}, timing=fast_timing(handshake_timeout=0.05))
        with self.assertRaises(HandshakeError):
            async with connector.session("AA"):
                pass
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 1))

    async def test_error_in_the_body_disconnects_the_client(self) -> None:
        lamp = FakeLamp()
        with self.assertRaises(RuntimeError):
            async with connector_for({"AA": lamp}).session("AA"):
                raise RuntimeError("body failed")
        self.assertEqual(lamp.disconnects, 1)

    async def test_disconnect_failure_is_logged_not_raised(self) -> None:
        lamp = FakeLamp(fail_disconnect=True)
        with self.assertLogs("govee_h601e.connector", logging.WARNING):
            async with connector_for({"AA": lamp}).session("AA"):
                pass
        self.assertEqual(lamp.disconnects, 1)

    async def test_connect_function_may_return_a_client_that_is_already_connected(self) -> None:
        # The Home Assistant path: a helper (bleak-retry-connector) has connected the client already. The
        # Connector must not connect it again, and it still owns the disconnect at the end.
        lamp = FakeLamp(connected=True)

        async def adopt(_target: object) -> FakeLamp:
            return lamp

        connector = Connector(connect=adopt, timing=fast_timing())
        async with connector.session("AA") as session:
            self.assertFalse(power_state(await session.request(read(Command.POWER))))
        self.assertEqual((lamp.connects, lamp.disconnects), (0, 1))

    async def test_devices_and_addresses_are_both_accepted_as_targets(self) -> None:
        lamp = FakeLamp()
        seen: list[object] = []

        async def connect(target: object) -> FakeLamp:
            seen.append(target)
            await lamp.connect()
            return lamp

        connector = Connector(connect=connect, timing=fast_timing())
        device = _Device("AA:BB:CC:DD:EE:FF")
        async with connector.session(device):  # type: ignore[arg-type]
            pass
        self.assertIs(seen[0], device)
        self.assertEqual(target_label(device), "AA:BB:CC:DD:EE:FF")  # type: ignore[arg-type]
        self.assertEqual(target_label("11:22:33:44:55:66"), "11:22:33:44:55:66")


class ConnectTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_default_connect_passes_connect_timeout_to_bleak(self) -> None:
        lamp = FakeLamp()
        made: list[tuple[object, float]] = []

        def fake_client(target: object, timeout: float) -> FakeLamp:
            made.append((target, timeout))
            return lamp

        with mock.patch.object(connector_module, "BleakClient", fake_client):
            async with Connector(connect_timeout=7.0, timing=fast_timing()).session("AA"):
                pass
        self.assertEqual(made, [("AA", 7.0)])

    async def test_default_connect_timeout_is_twenty_seconds(self) -> None:
        lamp = FakeLamp()
        made: list[float] = []

        def fake_client(target: object, timeout: float) -> FakeLamp:
            made.append(timeout)
            return lamp

        with mock.patch.object(connector_module, "BleakClient", fake_client):
            async with Connector(timing=fast_timing()).session("AA"):
                pass
        self.assertEqual(made, [connector_module.DEFAULT_CONNECT_TIMEOUT])
        self.assertEqual(made, [20.0])

    async def test_connect_timeout_with_a_custom_connect_is_refused(self) -> None:
        async def connect(_target: object) -> FakeLamp:
            return FakeLamp()

        with self.assertRaisesRegex(ValueError, "applies only to the default bleak connect"):
            Connector(connect=connect, connect_timeout=5.0)


class ConnectSerialization(unittest.IsolatedAsyncioTestCase):
    async def test_connects_never_overlap(self) -> None:
        in_flight = 0
        most = 0
        lamps = {"AA": FakeLamp(), "BB": FakeLamp()}

        async def slow_connect(target: object) -> FakeLamp:
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            lamp = lamps[str(target)]
            await lamp.connect()
            return lamp

        connector = Connector(connect=slow_connect, timing=fast_timing())

        async def use(address: str) -> None:
            async with connector.session(address):
                await asyncio.sleep(0.01)

        await asyncio.gather(use("AA"), use("BB"))
        self.assertEqual(most, 1, "BlueZ accepts one LE connect at a time")

    async def test_a_failed_connect_releases_the_lock_for_the_next_connect(self) -> None:
        good = FakeLamp()
        attempts: list[str] = []

        async def flaky(target: object) -> FakeLamp:
            attempts.append(str(target))
            if target == "AA":
                raise TimeoutError()
            await good.connect()
            return good

        connector = Connector(connect=flaky, timing=fast_timing())
        with self.assertRaises(TimeoutError):
            async with connector.session("AA"):
                pass
        # If the lock were still held, this would hang until the wait_for below expires.
        async with asyncio.timeout(1.0):
            async with connector.session("BB"):
                pass
        self.assertEqual(attempts, ["AA", "BB"])
        self.assertEqual(good.disconnects, 1)

    async def test_connects_to_different_lamps_overlap_when_serialization_is_off(self) -> None:
        in_flight = 0
        most = 0
        lamps = {"AA": FakeLamp(), "BB": FakeLamp()}

        async def slow_connect(target: object) -> FakeLamp:
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            lamp = lamps[str(target)]
            await lamp.connect()
            return lamp

        connector = Connector(connect=slow_connect, timing=fast_timing(), serialize_connects=False)

        async def use(address: str) -> None:
            async with connector.session(address):
                pass

        await asyncio.gather(use("AA"), use("BB"))
        self.assertEqual(most, 2)


class CancelledConnect(unittest.IsolatedAsyncioTestCase):
    async def test_a_default_connect_cancelled_midway_disconnects_the_client(self) -> None:
        class SlowConnect(FakeLamp):
            async def connect(self) -> object:
                await asyncio.sleep(10)
                return True

        lamp = SlowConnect()

        async def use() -> None:
            async with Connector(timing=fast_timing()).session("AA"):
                pass

        with mock.patch.object(connector_module, "BleakClient", lambda target, timeout: lamp):
            task = asyncio.create_task(use())
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(lamp.disconnects, 1)


class DisconnectLog(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_disconnect_is_one_warning_line_and_its_traceback_is_debug(self) -> None:
        lamp = FakeLamp(fail_disconnect=True)
        with self.assertLogs("govee_h601e.connector", logging.DEBUG) as logs:
            async with connector_for({"AA": lamp}).session("AA"):
                pass
        (warning,) = [record for record in logs.records if record.levelno == logging.WARNING]
        self.assertIsNone(warning.exc_info)
        self.assertTrue(any(record.levelno == logging.DEBUG and record.exc_info for record in logs.records))


if __name__ == "__main__":
    unittest.main()
