"""One lamp's protocol conversation over an already-connected transport. Talks to a Transport; imports only bleak's error type.

A Session starts notifications, runs the handshake, keeps the heartbeat, writes encrypted frames and matches
replies to requests by (proType, cmd). It moves frames and correlates replies; it never interprets a frame.
It never connects or disconnects: the owner of the transport does that (see connector).
"""

import asyncio
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, Self

from bleak.exc import BleakError

from .errors import HandshakeError, NoReplyError, ReplyError
from .protocol import (
    COMM_KEY,
    NOTIFY_UUID,
    SESSION_KEY_SIZE,
    WRITE_UUID,
    ProType,
    Reply,
    encrypt,
    handshake,
    header,
)

log = logging.getLogger(__name__)

# Failures of the radio link or of the operating system's Bluetooth stack.
TRANSPORT_ERRORS: tuple[type[Exception], ...] = (BleakError, OSError, TimeoutError)

ReplyKey = tuple[ProType, int]
NotifyCallback = Callable[[Any, bytearray], None]


@dataclass(frozen=True)
class SessionTiming:
    """Time bounds, in seconds, for one session. Passed explicitly; nothing reads them globally."""

    handshake_timeout: float = 6.0
    request_timeout: float = 2.0
    # A key whose request timed out is held back this long, so that its late reply is not taken by the
    # next request with the same key.
    late_reply_window: float = 0.5
    # Idle time after which the session writes a heartbeat.
    heartbeat_interval: float = 4.0


class CharacteristicLike(Protocol):
    @property
    def uuid(self) -> str: ...

    @property
    def properties(self) -> Iterable[str]: ...


class ServiceLike(Protocol):
    @property
    def uuid(self) -> str: ...

    @property
    def characteristics(self) -> Iterable[CharacteristicLike]: ...


class Transport(Protocol):
    """A connected GATT client, as far as a Session is concerned."""

    @property
    def services(self) -> Iterable[ServiceLike]: ...

    async def start_notify(self, char_specifier: str, callback: NotifyCallback) -> None: ...

    async def stop_notify(self, char_specifier: str) -> None: ...

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None: ...


class Client(Transport, Protocol):
    """A transport that the Connector can also disconnect. A bleak client satisfies it."""

    async def disconnect(self) -> object: ...


@dataclass(frozen=True)
class CharacteristicInfo:
    uuid: str
    properties: tuple[str, ...]


@dataclass(frozen=True)
class ServiceInfo:
    uuid: str
    characteristics: tuple[CharacteristicInfo, ...]


def _describe(key: ReplyKey) -> str:
    return f"{key[0].name} 0x{key[1]:02x}"


def _decode(raw: bytes, key: bytes) -> Reply | None:
    try:
        return Reply.from_wire(raw, key)
    except ReplyError:
        return None


class Session:
    """One lamp's conversation. Use `async with` or call open() and close(). Not reusable after close()."""

    def __init__(self, transport: Transport, name: str, *, heartbeat: bytes, timing: SessionTiming) -> None:
        self._transport = transport
        self.name = name
        self._heartbeat = heartbeat
        self._heartbeat_key: ReplyKey = header(heartbeat)
        self._timing = timing
        self._opened = False
        self._notifying = False
        self._closed = False
        self._key: bytes | None = None
        self._handshake_inbox: asyncio.Queue[bytes] | None = None
        self._pending: dict[ReplyKey, asyncio.Future[Reply]] = {}
        self._quarantine: dict[ReplyKey, float] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._last_write = 0.0
        self._link_failure: Exception | None = None

    @property
    def link_failure(self) -> Exception | None:
        """Why the link is known to be down: the write error that ended the heartbeat, or the error given to
        fail_link(). None while the link is believed to be up."""
        return self._link_failure

    def fail_link(self, error: Exception) -> None:
        """Record that the link is down, learned outside the session (a transport's disconnect callback). Later
        writes raise `error`, the heartbeat stops, and requests already waiting for a reply raise `error` at once.
        A failure recorded earlier is kept."""
        if self._link_failure is None:
            self._link_failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
                future.exception()  # mark it retrieved: a request still writing may never await this future

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def open(self) -> None:
        """Start notifications, run the handshake and start the heartbeat. The transport must already be connected."""
        if self._opened:
            raise RuntimeError(f"{self.name}: open() called twice")
        self._opened = True
        try:
            self._handshake_inbox = asyncio.Queue()
            await self._transport.start_notify(NOTIFY_UUID, self._on_notify)
            self._notifying = True
            self._key = await self._handshake()
            stale = self._handshake_inbox.qsize()
            self._handshake_inbox = None
            if stale:
                log.debug("%s: dropped %d stale handshake notifications", self.name, stale)
            self._last_write = asyncio.get_running_loop().time()
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Stop the heartbeat and notifications. Idempotent. Does not disconnect: the owner of the transport does.

        A failure to stop notifications is logged, not raised, so that it cannot hide the error that closed the session.
        """
        if self._closed:
            return
        self._closed = True
        self._key = None
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._notifying:
            self._notifying = False
            if self._link_failure is None:  # on a link known to be down, stopping would only fail and be logged
                try:
                    await self._transport.stop_notify(NOTIFY_UUID)
                except TRANSPORT_ERRORS as exc:
                    log.warning("%s: stopping notifications failed: %r", self.name, exc)
                    log.debug("%s: stopping notifications failure", self.name, exc_info=exc)

    async def send(self, frame: bytes) -> None:
        """Write one frame without waiting for an answer."""
        await self._write(frame)

    async def send_all(self, frames: Sequence[bytes], gap: float) -> None:
        """Write each frame, then pause `gap` seconds. Nothing waits for answers."""
        for frame in frames:
            await self._write(frame)
            await asyncio.sleep(gap)

    async def request(self, frame: bytes) -> Reply:
        """Write `frame` and return the lamp's reply with the same (proType, cmd).

        Raises NoReplyError if no reply arrives within the request timeout, or the link failure at once if
        fail_link() is called while the request waits.

        Replies are matched on (proType, cmd) only. A reply that arrives after its request timed out is
        ignored if it comes within the late-reply window: the next request with that key waits out the
        window before it registers. A later reply with the same key is indistinguishable from the next
        request's own reply and is taken as that reply.
        """
        key = header(frame)
        limit = self._timing.request_timeout
        await self._wait_out_quarantine(key)
        if key in self._pending:
            raise RuntimeError(f"{self.name}: a request for {_describe(key)} is already pending")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Reply] = loop.create_future()
        self._pending[key] = future
        try:
            # The write is inside the deadline too: a write that never completes must not outlast the request.
            async with asyncio.timeout(limit) as deadline:
                await self._write(frame)
                return await future
        except TimeoutError:
            if not deadline.expired():
                raise  # a transport error from the write, not our deadline
            # asyncio.timeout turns its cancellation into TimeoutError even when the future was completed in the
            # same loop pass: that reply, or the fail_link() error, arrived first and wins. result() returns it
            # or raises it.
            if future.done() and not future.cancelled():
                return future.result()
            raise NoReplyError(f"no reply to {_describe(key)} within {limit:g} s") from None
        finally:
            if self._pending.get(key) is future:
                del self._pending[key]
            if not future.done() or future.cancelled():
                # No answer came and the lamp may still send one: the next request with this key waits the window out.
                self._quarantine[key] = loop.time() + self._timing.late_reply_window

    def gatt_services(self) -> tuple[ServiceInfo, ...]:
        return tuple(
            ServiceInfo(
                service.uuid,
                tuple(CharacteristicInfo(c.uuid, tuple(c.properties)) for c in service.characteristics),
            )
            for service in self._transport.services
        )

    async def _handshake(self) -> bytes:
        """Run HS1 and HS2 and return the session key that HS1 carries."""
        key = await self._handshake_step(1)
        await self._handshake_step(2)
        return key[:SESSION_KEY_SIZE]

    async def _handshake_step(self, step: int) -> bytes:
        inbox = self._handshake_inbox
        assert inbox is not None
        try:
            async with asyncio.timeout(self._timing.handshake_timeout) as deadline:
                await self._transport.write_gatt_char(WRITE_UUID, handshake(step), response=False)
                while True:
                    reply = _decode(await inbox.get(), COMM_KEY)
                    if reply is not None and reply.pro is ProType.HANDSHAKE and reply.cmd == step:
                        return reply.payload
                    log.debug("%s: ignored a notification while waiting for handshake step %d", self.name, step)
        except TimeoutError:
            if not deadline.expired():
                raise  # a transport error from the write, not our deadline
            raise HandshakeError(
                f"no reply to handshake step {step} within {self._timing.handshake_timeout:g} s"
            ) from None

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        raw = bytes(data)
        if self._handshake_inbox is not None:
            self._handshake_inbox.put_nowait(raw)
            return
        if self._key is None:
            log.debug("%s: notification before the session is open, dropped", self.name)
            return
        reply = _decode(raw, self._key)
        if reply is None:
            log.debug("%s: undecodable notification dropped", self.name)
            return
        future = self._pending.pop(reply.key, None)
        if future is not None and not future.done():
            future.set_result(reply)
        elif reply.key != self._heartbeat_key:
            log.debug("%s: unmatched reply %s dropped", self.name, _describe(reply.key))

    def _open_key(self) -> bytes:
        if self._closed:
            raise RuntimeError(f"{self.name}: session is closed")
        if self._key is None:
            raise RuntimeError(f"{self.name}: session is not open")
        return self._key

    async def _write(self, plain: bytes) -> None:
        key = self._open_key()
        if self._link_failure is not None:
            raise self._link_failure
        await self._transport.write_gatt_char(WRITE_UUID, encrypt(plain, key), response=False)
        self._last_write = asyncio.get_running_loop().time()

    async def _wait_out_quarantine(self, key: ReplyKey) -> None:
        loop = asyncio.get_running_loop()
        while (until := self._quarantine.get(key)) is not None and loop.time() < until:
            await asyncio.sleep(until - loop.time())
        self._quarantine.pop(key, None)

    async def _heartbeat_loop(self) -> None:
        """Send a heartbeat once no frame has been written for the heartbeat interval, until the link is known down.

        A failed write is kept as the link failure, so the next command reports it with its own error type.
        """
        loop = asyncio.get_running_loop()
        try:
            while self._link_failure is None:
                idle = self._last_write + self._timing.heartbeat_interval - loop.time()
                if idle > 0:
                    await asyncio.sleep(idle)
                    continue
                key = self._open_key()
                await self._transport.write_gatt_char(WRITE_UUID, encrypt(self._heartbeat, key), response=False)
                self._last_write = loop.time()
        except TRANSPORT_ERRORS as exc:
            log.warning("%s: heartbeat write failed; the next command reports the lost link", self.name, exc_info=exc)
            self.fail_link(exc)  # keeps an earlier failure, and fails the requests now waiting for a reply
