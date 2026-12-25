"""LampPool: sessions that stay open between commands, and are replaced only when the link is known to be bad."""

import asyncio
import logging

import pytest

from custom_components.govee_h601e.core.errors import HandshakeError, NoReplyError, NotConfirmedError
from custom_components.govee_h601e.core.frames import power
from custom_components.govee_h601e.core.pool import LampPool
from tests.support import FakeLamp, fast_timing


def pool_of(*lamps: FakeLamp, **timing: float) -> LampPool:
    """A pool that reaches the lamps at the addresses "0", "1" and so on."""

    async def connect(address: str) -> FakeLamp:
        lamp = lamps[int(address)]
        await lamp.connect()
        return lamp

    return LampPool(connect, fast_timing(**timing))


def counts(lamp: FakeLamp) -> tuple[int, int]:
    return lamp.connects, lamp.disconnects


async def use(pool: LampPool, address: str = "0", error: Exception | None = None) -> None:
    async with pool.session(address, "L"):
        if error is not None:
            raise error


async def test_commands_share_one_connection_until_close_and_a_later_one_reconnects() -> None:
    one, two = FakeLamp(), FakeLamp()
    pool = pool_of(one, two)
    await pool.open("0", "L")
    await use(pool)
    await pool.open("1", "L")
    assert (counts(one), counts(two)) == ((1, 0), (1, 0))
    await pool.close()
    assert (counts(one), counts(two)) == ((1, 1), (1, 1))
    await use(pool)
    assert counts(one) == (2, 1)
    await pool.close()


async def test_a_lamp_that_failed_to_connect_is_tried_again_by_the_next_command() -> None:
    lamp = FakeLamp()
    lamp.fail_connect = TimeoutError("no link")
    pool = pool_of(lamp)
    with pytest.raises(TimeoutError):
        await pool.open("0", "L")
    assert counts(lamp) == (0, 0)
    lamp.fail_connect = None
    await use(pool)
    assert counts(lamp) == (1, 0)
    await pool.close()


async def test_a_failed_handshake_disconnects_the_client() -> None:
    lamp = FakeLamp(answer_hs1=False)
    with pytest.raises(HandshakeError):
        await pool_of(lamp, handshake_timeout=0.05).open("0", "L")
    assert counts(lamp) == (1, 1)


async def test_a_failed_disconnect_is_one_warning_line_and_its_traceback_is_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lamp = FakeLamp()
    lamp.fail_disconnect = True
    pool = pool_of(lamp)
    await use(pool)
    await pool.release("0")
    assert [bool(r.exc_info) for r in caplog.records if r.levelno == logging.WARNING] == [False]
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in caplog.records)


async def test_a_link_the_heartbeat_found_down_is_replaced_before_the_next_command() -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp, heartbeat_interval=0.02)
    await use(pool)
    lamp.fail_writes = True
    await asyncio.sleep(0.08)
    lamp.fail_writes = False
    await use(pool)
    assert counts(lamp) == (2, 1)
    await pool.close()


@pytest.mark.parametrize(
    ("error", "replaced"),
    [
        (OSError("link lost"), True),
        (NotConfirmedError("brightness 5%: the lamp reports 77%"), False),
        (NoReplyError("no reply to READ 0x01 within 1 s"), False),
    ],
)
async def test_only_a_transport_error_replaces_the_session(error: Exception, replaced: bool) -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp)
    with pytest.raises(type(error)):
        await use(pool, error=error)
    await use(pool)
    assert counts(lamp) == ((2, 1) if replaced else (1, 0))
    await pool.close()


async def test_commands_to_one_lamp_never_overlap_but_different_lamps_do() -> None:
    pool = pool_of(FakeLamp(), FakeLamp())
    active = {"0": 0, "1": 0}
    peak = {"0": 0, "1": 0}
    both_at_once = False

    async def command(address: str) -> None:
        nonlocal both_at_once
        async with pool.session(address, "L"):
            active[address] += 1
            peak[address] = max(peak[address], active[address])
            both_at_once = both_at_once or all(active.values())
            await asyncio.sleep(0.03)
            active[address] -= 1

    await asyncio.gather(*map(command, ("0", "0", "1", "1")))
    assert peak == {"0": 1, "1": 1}
    assert both_at_once
    await pool.close()


async def test_a_lamp_that_is_slow_to_connect_does_not_hold_up_another() -> None:
    lamp = FakeLamp()

    async def connect(address: str) -> FakeLamp:
        if address == "off":
            await asyncio.sleep(3600)
        await lamp.connect()
        return lamp

    pool = LampPool(connect, fast_timing())
    stuck = asyncio.create_task(pool.open("off", "L"))
    await asyncio.sleep(0.01)
    await asyncio.wait_for(pool.open("on", "L"), 1)
    stuck.cancel()
    await asyncio.gather(stuck, return_exceptions=True)
    await pool.close()


async def test_a_session_whose_link_was_reported_lost_is_replaced_by_the_next_command() -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp)
    await use(pool)
    pool.link_lost("0", ConnectionError("the link dropped"))
    await use(pool)
    assert counts(lamp) == (2, 1)
    await pool.close()


async def test_a_command_running_when_its_link_is_reported_lost_fails_and_the_next_one_reconnects() -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp)
    with pytest.raises(ConnectionError):
        async with pool.session("0", "L") as session:
            pool.link_lost("0", ConnectionError("the link dropped"))
            await session.send(power(True))
    assert counts(lamp) == (1, 1)
    await use(pool)
    assert counts(lamp) == (2, 1)
    await pool.close()


async def test_a_report_while_the_lamp_has_no_session_spares_the_session_opened_after_it() -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp)
    pool.link_lost("0", ConnectionError("the link dropped"))
    await use(pool)
    await use(pool)
    assert counts(lamp) == (1, 0)
    await pool.close()


async def test_a_link_reported_lost_during_the_handshake_fails_the_open_at_once() -> None:
    lamp = FakeLamp(answer_hs1=False)
    pool = pool_of(lamp, handshake_timeout=5.0)
    opening = asyncio.create_task(pool.open("0", "L"))
    await asyncio.sleep(0.01)
    lost = ConnectionError("the link dropped")
    pool.link_lost("0", lost)
    with pytest.raises(ConnectionError) as raised:
        await asyncio.wait_for(opening, 1)
    assert raised.value is lost
    assert counts(lamp) == (1, 1)
    lamp.answer_hs1 = True
    await use(pool)
    assert counts(lamp) == (2, 1)
    await pool.close()


class SlowDisconnectLamp(FakeLamp):
    """Holds each disconnect until released, as BlueZ does for seconds."""

    def __init__(self) -> None:
        super().__init__()
        self.disconnecting = asyncio.Event()
        self.release_disconnect = asyncio.Event()

    async def disconnect(self) -> object:
        self.disconnecting.set()
        await self.release_disconnect.wait()
        return await super().disconnect()


async def test_a_command_cancelled_while_disconnecting_holds_the_lamp_until_the_link_is_gone() -> None:
    lamp = SlowDisconnectLamp()
    pool = pool_of(lamp)
    running = asyncio.create_task(use(pool, error=OSError("link lost")))
    await asyncio.wait_for(lamp.disconnecting.wait(), 1)
    queued = asyncio.create_task(pool.open("0", "L"))
    for _ in range(2):  # an impatient caller may cancel again
        running.cancel()
        await asyncio.sleep(0.01)
    assert not running.done()
    assert not queued.done()
    lamp.release_disconnect.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.wait_for(queued, 1)
    assert counts(lamp) == (2, 1)
    await pool.close()
    assert not lamp.connected


async def test_release_closes_only_that_lamp() -> None:
    one, two = FakeLamp(), FakeLamp()
    pool = pool_of(one, two)
    await pool.release("0")  # no session yet: nothing to do
    await use(pool, "0")
    await use(pool, "1")
    await pool.release("0")
    assert (counts(one), counts(two)) == ((1, 1), (1, 0))
    await pool.close()


async def test_a_command_queued_behind_a_release_reconnects_into_a_slot_close_still_reaches() -> None:
    lamp = FakeLamp()
    pool = pool_of(lamp)
    async with pool.session("0", "L"):
        releasing = asyncio.create_task(pool.release("0"))
        await asyncio.sleep(0)
        queued = asyncio.create_task(pool.open("0", "L"))
        await asyncio.sleep(0.01)
        assert counts(lamp) == (1, 0)  # the release waits for the command in progress
    await asyncio.gather(releasing, queued)
    assert counts(lamp) == (2, 1)
    await pool.close()
    assert counts(lamp) == (2, 2)
    assert not lamp.connected


async def test_close_waits_for_a_connect_in_progress_and_then_disconnects_that_lamp() -> None:
    lamp = FakeLamp()
    gate = asyncio.Event()

    async def connect(_address: str) -> FakeLamp:
        await gate.wait()
        await lamp.connect()
        return lamp

    pool = LampPool(connect, fast_timing())
    command = asyncio.create_task(use(pool))
    await asyncio.sleep(0.01)
    closing = asyncio.create_task(pool.close())
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.wait_for(closing, 1)
    await command
    assert counts(lamp) == (1, 1)
