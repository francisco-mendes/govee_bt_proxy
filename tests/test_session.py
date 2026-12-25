"""Session against a fake lamp: handshake, reply correlation, timeouts, heartbeat and link failures."""

import asyncio
import logging
import time

import pytest

from custom_components.govee_h601e.core.errors import HandshakeError, NoReplyError
from custom_components.govee_h601e.core.frames import Command, brightness, heartbeat, power, read
from custom_components.govee_h601e.core.protocol import ProType, decrypt, encrypt, frame
from custom_components.govee_h601e.core.session import Session
from custom_components.govee_h601e.core.values import Percent
from tests.support import SESSION_KEY, FakeLamp, fast_timing, open_session

POWER_READ = read(Command.POWER)
LATE = frame(ProType.READ, Command.POWER, b"\x07")  # told apart from the lamp's own answers, which are 0 or 1


def silent_lamp() -> FakeLamp:
    return FakeLamp(echo=False, answer_reads=False)


class StuckHeartbeatLamp(FakeLamp):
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


class HungWriteLamp(FakeLamp):
    """A write that never completes, as a proxy that stops answering mid-write does, once `hang_writes` is set."""

    hang_writes = False

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        if self.hang_writes:
            await asyncio.Event().wait()
        await super().write_gatt_char(char_specifier, data, response)


def warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno == logging.WARNING]


async def test_handshake_then_request_round_trip() -> None:
    lamp = FakeLamp(power=True)
    async with open_session(lamp) as session:
        assert (await session.request(POWER_READ)).payload[0] == 1
    assert lamp.frames == [POWER_READ]
    assert not lamp.notifying


@pytest.mark.parametrize("step", [1, 2])
async def test_a_missing_handshake_reply_is_a_handshake_error(step: int, caplog: pytest.LogCaptureFixture) -> None:
    lamp = FakeLamp(answer_hs1=step != 1, answer_hs2=step != 2)
    lamp.fail_stop_notify = True  # logged: it must not hide the handshake error
    with pytest.raises(HandshakeError, match=f"step {step}"):
        await Session(lamp, "T", fast_timing(handshake_timeout=0.05)).open()
    assert len(warnings(caplog)) == 1


async def test_a_handshake_whose_write_never_completes_fails_within_its_timeout() -> None:
    lamp = HungWriteLamp()
    lamp.hang_writes = True
    with pytest.raises(HandshakeError, match="handshake step 1"):
        await asyncio.wait_for(Session(lamp, "T", fast_timing()).open(), 1)


async def test_a_link_lost_during_the_handshake_fails_the_open_at_once() -> None:
    hung = HungWriteLamp()
    hung.hang_writes = True
    for lamp in (FakeLamp(answer_hs1=False), FakeLamp(answer_hs2=False), hung):
        session = Session(lamp, "T", fast_timing(handshake_timeout=5.0))
        opening = asyncio.create_task(session.open())
        await asyncio.sleep(0.01)
        lost = ConnectionError("the link dropped")
        session.fail_link(lost)
        with pytest.raises(ConnectionError) as raised:
            await asyncio.wait_for(opening, 1)
        assert raised.value is lost


async def test_closing_after_a_link_failure_does_not_stop_notifications_on_the_dead_link(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lamp = FakeLamp()
    lamp.fail_stop_notify = True
    async with open_session(lamp) as session:
        session.fail_link(ConnectionError("the link dropped"))
    assert warnings(caplog) == []


async def test_no_reply_names_the_command_and_the_bound() -> None:
    async with open_session(silent_lamp(), request_timeout=0.05) as session:
        with pytest.raises(NoReplyError, match="no reply to WRITE 0x01 within 0.05 s"):
            await session.request(power(True))


async def test_a_request_whose_write_never_completes_fails_within_its_timeout() -> None:
    lamp = HungWriteLamp()
    async with open_session(lamp, request_timeout=0.05) as session:
        lamp.hang_writes = True
        with pytest.raises(NoReplyError):
            await asyncio.wait_for(session.request(power(True)), 1)


async def test_a_reply_with_another_key_is_not_delivered_to_the_request() -> None:
    lamp = silent_lamp()
    async with open_session(lamp) as session:
        pending = asyncio.create_task(session.request(power(True)))
        await asyncio.sleep(0.01)
        lamp.notify_plain(frame(ProType.WRITE, Command.BRIGHTNESS, b"\x05"), SESSION_KEY)
        await asyncio.sleep(0.01)
        assert not pending.done()
        lamp.notify_plain(frame(ProType.WRITE, Command.POWER), SESSION_KEY)
        assert (await pending).key == (ProType.WRITE, Command.POWER)


@pytest.mark.parametrize("cancelled", [False, True], ids=["timed out", "cancelled"])
async def test_a_late_reply_is_not_taken_by_the_next_request(cancelled: bool) -> None:
    """The reply to a request that ended without one arrives while the next request with the same key waits out the
    late-reply window. That request must get the lamp's own answer."""
    lamp = silent_lamp()
    async with open_session(lamp, request_timeout=0.05, late_reply_window=0.2) as session:
        first = asyncio.create_task(session.request(POWER_READ))
        await asyncio.sleep(0.01)
        if cancelled:
            first.cancel()
        with pytest.raises(asyncio.CancelledError if cancelled else NoReplyError):
            await first
        second = asyncio.create_task(session.request(POWER_READ))
        await asyncio.sleep(0.02)
        lamp.notify_plain(LATE, SESSION_KEY)
        lamp.answer_reads = True
        assert (await second).payload[0] == 0


async def test_limit_a_reply_after_the_window_is_taken_by_the_next_request() -> None:
    lamp = silent_lamp()
    async with open_session(lamp, request_timeout=0.05, late_reply_window=0.05) as session:
        with pytest.raises(NoReplyError):
            await session.request(POWER_READ)
        await asyncio.sleep(0.08)
        following = asyncio.create_task(session.request(POWER_READ))
        await asyncio.sleep(0.01)
        lamp.notify_plain(LATE, SESSION_KEY)
        assert (await following).payload[0] == 7


async def test_a_reply_arriving_after_its_future_was_cancelled_does_not_raise() -> None:
    """The timeout cancelled the future, but its registration was still in place when the reply was handled."""
    async with open_session(FakeLamp()) as session:
        cancelled = asyncio.get_running_loop().create_future()
        cancelled.cancel()
        session._pending[(ProType.READ, Command.POWER)] = cancelled  # white-box: the race window
        session._on_notify(None, bytearray(encrypt(LATE, SESSION_KEY)))  # must not raise


async def test_a_reply_that_lands_in_the_same_loop_pass_as_the_deadline_is_returned() -> None:
    """Blocking the loop past the deadline right after the reply is scheduled makes the reply and the timeout fire in
    one pass, reply first. The request must return that reply, not a bare TimeoutError."""
    lamp = silent_lamp()
    async with open_session(lamp, request_timeout=0.05) as session:
        pending = asyncio.create_task(session.request(POWER_READ))
        await asyncio.sleep(0.01)
        lamp.notify_plain(LATE, SESSION_KEY)
        time.sleep(0.1)
        assert (await pending).payload[0] == 7


async def test_unknown_and_undecodable_notifications_are_not_fatal() -> None:
    lamp = FakeLamp()
    async with open_session(lamp) as session:
        lamp.notify_plain(frame(ProType.READ, 0x77), SESSION_KEY)  # nobody asked
        lamp.notify_raw(b"\x00\x01\x02")  # shorter than an AES block
        lamp.notify_raw(bytes(20))  # decrypts to bytes that are not a frame
        await asyncio.sleep(0.01)
        assert (await session.request(POWER_READ)).payload[0] == 0


async def test_fail_link_fails_a_request_waiting_for_its_reply_at_once() -> None:
    async with open_session(silent_lamp(), request_timeout=5.0) as session:
        pending = asyncio.create_task(session.request(power(True)))
        await asyncio.sleep(0.01)
        lost = ConnectionError("the link dropped")
        session.fail_link(lost)
        with pytest.raises(ConnectionError) as raised:
            await asyncio.wait_for(pending, 1)
        assert raised.value is lost


async def test_a_failed_command_write_marks_the_link_down() -> None:
    lamp = FakeLamp()
    async with open_session(lamp) as session:
        lamp.fail_writes = True
        with pytest.raises(OSError) as raised:
            await session.send(power(True))
        assert session.link_failure is raised.value


async def test_the_heartbeat_waits_for_idle_time() -> None:
    lamp = FakeLamp(echo=False)
    async with open_session(lamp, heartbeat_interval=0.05) as session:
        for _ in range(8):
            await session.send(brightness(Percent(50)))
            await asyncio.sleep(0.02)  # writes keep the link busy: no heartbeat may interleave
        await asyncio.sleep(0.12)  # now idle: a heartbeat must appear
    first_beat = lamp.frames.index(heartbeat())
    assert first_beat == 8
    assert lamp.writes[8][0] - lamp.writes[7][0] >= 0.045


async def test_a_failed_heartbeat_warns_once_and_fails_the_waiting_request_and_the_next_write(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lamp = silent_lamp()
    async with open_session(lamp, request_timeout=5.0, heartbeat_interval=0.02) as session:
        pending = asyncio.create_task(session.request(power(True)))
        await asyncio.sleep(0.01)
        lamp.fail_writes = True
        with pytest.raises(OSError, match="write failed"):
            await asyncio.wait_for(pending, 1)
        await asyncio.sleep(0.05)
        with pytest.raises(OSError, match="write failed"):
            await session.send(power(True))
    (warning,) = warnings(caplog)
    assert warning.exc_info is None
    assert any(record.levelno == logging.DEBUG and record.exc_info for record in caplog.records)


async def test_a_link_reported_lost_stops_the_heartbeat_and_fails_the_next_write() -> None:
    lamp = FakeLamp()
    async with open_session(lamp, heartbeat_interval=0.02) as session:
        session.fail_link(ConnectionError("the link dropped"))
        await asyncio.sleep(0.08)
        with pytest.raises(ConnectionError):
            await session.send(power(True))
    assert heartbeat() not in lamp.frames


async def test_a_link_failure_recorded_during_an_in_flight_heartbeat_write_is_kept() -> None:
    lamp = StuckHeartbeatLamp()
    async with open_session(lamp, heartbeat_interval=0.02) as session:
        await asyncio.wait_for(lamp.heartbeat_in_flight.wait(), 1)
        lost = ConnectionError("the link dropped")
        session.fail_link(lost)
        lamp.release_heartbeat.set()
        await asyncio.sleep(0.01)  # the failed heartbeat write is handled
        assert session.link_failure is lost
        with pytest.raises(ConnectionError) as raised:
            await session.send(power(True))
        assert raised.value is lost
