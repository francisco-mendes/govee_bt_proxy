"""LampPool: sessions that stay open between commands, and are replaced only when the link is known to be bad."""

import asyncio
import unittest

import support  # noqa: F401
from support import L1, L2, FakeLamp, connector_for, fast_timing
from govee_h601e.connector import Connector
from govee_h601e.errors import NoReplyError, NotConfirmedError
from govee_h601e.frames import power
from govee_h601e.pool import LampPool
from govee_h601e.session import TRANSPORT_ERRORS


def _pool(lamps: dict[str, FakeLamp], **timing: float) -> LampPool:
    return LampPool(connector_for(lamps, fast_timing(**timing)))


class Reuse(unittest.IsolatedAsyncioTestCase):
    async def test_commands_share_one_connection_and_leave_it_open(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        async with pool.session(L1.address, "L1") as first:
            pass
        async with pool.session(L1.address, "L1") as second:
            pass
        self.assertIs(first, second)
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 0))
        await pool.close()

    async def test_close_disconnects_every_lamp_and_a_later_command_reconnects(self) -> None:
        one, two = FakeLamp(), FakeLamp()
        pool = _pool({L1.address: one, L2.address: two})
        await pool.open(L1.address, "L1")
        await pool.open(L2.address, "L2")
        await pool.close()
        self.assertEqual((one.disconnects, two.disconnects), (1, 1))
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual(one.connects, 2)
        await pool.close()

    async def test_a_lamp_that_failed_to_connect_is_tried_again_by_the_next_command(self) -> None:
        lamp = FakeLamp(fail_connect=TimeoutError("no link"))
        pool = _pool({L1.address: lamp})
        with self.assertRaises(TimeoutError):
            await pool.open(L1.address, "L1")
        lamp.fail_connect = None
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual(lamp.connects, 1)
        await pool.close()


class Replacement(unittest.IsolatedAsyncioTestCase):
    async def test_a_link_the_heartbeat_found_down_is_replaced_before_the_next_command(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp}, heartbeat_interval=0.02)
        async with pool.session(L1.address, "L1") as first:
            pass
        lamp.fail_writes = True
        with self.assertLogs("govee_h601e.session", "WARNING"):
            await asyncio.sleep(0.08)
        lamp.fail_writes = False
        async with pool.session(L1.address, "L1") as second:
            pass
        self.assertIsNot(first, second)
        self.assertEqual((lamp.connects, lamp.disconnects), (2, 1))
        await pool.close()

    async def test_a_command_that_loses_the_link_fails_and_the_next_one_reconnects(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        with self.assertRaises(OSError):
            async with pool.session(L1.address, "L1"):
                raise OSError("link lost")
        self.assertEqual(lamp.disconnects, 1)
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual(lamp.connects, 2)
        await pool.close()

    async def test_a_lamp_that_answers_but_does_not_show_the_state_keeps_its_connection(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        with self.assertRaises(NotConfirmedError):
            async with pool.session(L1.address, "L1"):
                raise NotConfirmedError("brightness 5%: the lamp reports 77%")
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 0))
        await pool.close()

    async def test_an_unanswered_command_replaces_the_session_by_default(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        with self.assertRaises(NoReplyError):
            async with pool.session(L1.address, "L1"):
                raise NoReplyError("no reply to READ 0x01 within 1 s")
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual((lamp.connects, lamp.disconnects), (2, 1))
        await pool.close()

    async def test_a_pool_limited_to_transport_errors_keeps_the_session_after_an_unanswered_command(self) -> None:
        lamp = FakeLamp()
        pool = LampPool(connector_for({L1.address: lamp}, fast_timing()), link_errors=TRANSPORT_ERRORS)
        with self.assertRaises(NoReplyError):
            async with pool.session(L1.address, "L1"):
                raise NoReplyError("no reply to READ 0x01 within 1 s")
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 0))
        await pool.close()


class Concurrency(unittest.IsolatedAsyncioTestCase):
    async def test_commands_to_one_lamp_never_overlap_but_different_lamps_do(self) -> None:
        pool = _pool({L1.address: FakeLamp(), L2.address: FakeLamp()})
        active: dict[str, int] = {"L1": 0, "L2": 0}
        peak = {"L1": 0, "L2": 0}
        both_at_once = False

        async def command(address: str, name: str) -> None:
            nonlocal both_at_once
            async with pool.session(address, name):
                active[name] += 1
                peak[name] = max(peak[name], active[name])
                both_at_once = both_at_once or all(active.values())
                await asyncio.sleep(0.03)
                active[name] -= 1

        await asyncio.gather(
            command(L1.address, "L1"), command(L1.address, "L1"), command(L2.address, "L2"), command(L2.address, "L2")
        )
        self.assertEqual(peak, {"L1": 1, "L2": 1})
        self.assertTrue(both_at_once)
        await pool.close()


class LinkLost(unittest.IsolatedAsyncioTestCase):
    async def test_a_session_whose_link_was_reported_lost_is_replaced_by_the_next_command(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        async with pool.session(L1.address, "L1") as first:
            pass
        pool.link_lost(L1.address, ConnectionError("the link dropped"))
        async with pool.session(L1.address, "L1") as second:
            pass
        self.assertIsNot(first, second)
        self.assertEqual((lamp.connects, lamp.disconnects), (2, 1))
        await pool.close()

    async def test_a_command_running_when_its_link_is_reported_lost_fails_and_the_next_one_reconnects(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        with self.assertRaises(ConnectionError):
            async with pool.session(L1.address, "L1") as session:
                pool.link_lost(L1.address, ConnectionError("the link dropped"))
                await session.send(power(True))
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 1))
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual(lamp.connects, 2)
        await pool.close()

    async def test_a_report_while_the_lamp_has_no_session_spares_the_session_opened_after_it(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        pool.link_lost(L1.address, ConnectionError("the link dropped"))
        async with pool.session(L1.address, "L1") as first:
            pass
        async with pool.session(L1.address, "L1") as second:
            pass
        self.assertIs(first, second)
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 0))
        await pool.close()

    async def test_a_link_reported_lost_during_the_handshake_fails_the_open_at_once(self) -> None:
        lamp = FakeLamp(answer_hs1=False)
        pool = _pool({L1.address: lamp}, handshake_timeout=5.0)
        opening = asyncio.create_task(pool.open(L1.address, "L1"))
        await asyncio.sleep(0.01)
        lost = ConnectionError("the link dropped")
        pool.link_lost(L1.address, lost)
        with self.assertRaises(ConnectionError) as raised:
            await asyncio.wait_for(opening, 1)
        self.assertIs(raised.exception, lost)
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 1))
        lamp.answer_hs1 = True
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual(lamp.connects, 2)
        await pool.close()


class _SlowDisconnectLamp(FakeLamp):
    """Holds each disconnect until released, as BlueZ does for seconds."""

    def __init__(self) -> None:
        super().__init__()
        self.disconnecting = asyncio.Event()
        self.release_disconnect = asyncio.Event()

    async def disconnect(self) -> object:
        self.disconnecting.set()
        await self.release_disconnect.wait()
        return await super().disconnect()


class CancelledDisconnect(unittest.IsolatedAsyncioTestCase):
    async def test_a_command_cancelled_while_disconnecting_holds_the_lamp_until_the_link_is_gone(self) -> None:
        lamp = _SlowDisconnectLamp()
        pool = _pool({L1.address: lamp})

        async def command() -> None:
            async with pool.session(L1.address, "L1"):
                raise OSError("link lost")

        running = asyncio.create_task(command())
        await asyncio.wait_for(lamp.disconnecting.wait(), 1)
        queued = asyncio.create_task(pool.open(L1.address, "L1"))
        for _ in range(2):  # an impatient caller may cancel again
            running.cancel()
            await asyncio.sleep(0.01)
        self.assertFalse(running.done())
        self.assertFalse(queued.done())
        lamp.release_disconnect.set()
        with self.assertRaises(asyncio.CancelledError):
            await running
        await asyncio.wait_for(queued, 1)
        self.assertEqual((lamp.connects, lamp.disconnects), (2, 1))
        await pool.close()
        self.assertFalse(lamp.connected)


class Release(unittest.IsolatedAsyncioTestCase):
    async def test_release_closes_only_that_lamp_and_a_later_command_reconnects_it(self) -> None:
        one, two = FakeLamp(), FakeLamp()
        pool = _pool({L1.address: one, L2.address: two})
        await pool.open(L1.address, "L1")
        await pool.open(L2.address, "L2")
        await pool.release(L1.address)
        self.assertEqual((one.disconnects, two.disconnects), (1, 0))
        async with pool.session(L2.address, "L2"):
            pass
        self.assertEqual((two.connects, two.disconnects), (1, 0))
        async with pool.session(L1.address, "L1"):
            pass
        self.assertEqual((one.connects, one.disconnects), (2, 1))
        await pool.close()

    async def test_release_of_a_lamp_with_no_session_does_nothing(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        await pool.release(L1.address)
        self.assertEqual((lamp.connects, lamp.disconnects), (0, 0))
        await pool.close()

    async def test_release_waits_for_a_command_in_progress_on_that_lamp(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        async with pool.session(L1.address, "L1"):
            releasing = asyncio.create_task(pool.release(L1.address))
            await asyncio.sleep(0.05)
            self.assertFalse(releasing.done())
            self.assertEqual(lamp.disconnects, 0)
        await releasing
        self.assertEqual(lamp.disconnects, 1)
        await pool.close()

    async def test_a_command_queued_behind_a_release_reconnects_into_a_slot_close_still_reaches(self) -> None:
        lamp = FakeLamp()
        pool = _pool({L1.address: lamp})
        async with pool.session(L1.address, "L1"):
            releasing = asyncio.create_task(pool.release(L1.address))
            await asyncio.sleep(0)
            queued = asyncio.create_task(pool.open(L1.address, "L1"))
            await asyncio.sleep(0.01)
        await asyncio.gather(releasing, queued)
        self.assertEqual((lamp.connects, lamp.disconnects), (2, 1))
        await pool.close()
        self.assertEqual((lamp.disconnects, lamp.connected), (2, False))


class CloseWaits(unittest.IsolatedAsyncioTestCase):
    async def test_close_waits_for_a_connect_in_progress_and_then_disconnects_that_lamp(self) -> None:
        lamp = FakeLamp()
        gate = asyncio.Event()

        async def connect(_target: object) -> FakeLamp:
            await gate.wait()
            await lamp.connect()
            return lamp

        pool = LampPool(Connector(connect=connect, timing=fast_timing()))

        async def command() -> None:
            async with pool.session(L1.address, "L1"):
                pass

        command_task = asyncio.create_task(command())
        await asyncio.sleep(0.01)
        closing = asyncio.create_task(pool.close())
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.wait_for(closing, 1)
        await command_task
        self.assertEqual((lamp.connects, lamp.disconnects), (1, 1))


if __name__ == "__main__":
    unittest.main()
