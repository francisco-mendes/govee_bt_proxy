"""Bluetooth transport for one lamp. The only module that imports bleak.

A Session connects one lamp, runs the two-step handshake, writes encrypted frames and matches replies to
requests by (proType, cmd). It moves frames and correlates replies; it never interprets a frame.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol, Self

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from .errors import HandshakeError, NoReplyError
from .protocol import (
    COMM_KEY,
    NOTIFY_UUID,
    SESSION_KEY_SIZE,
    WRITE_UUID,
    ProType,
    Reply,
    decrypt,
    encrypt,
    handshake,
    header,
)

log = logging.getLogger(__name__)

FRAME_GAP = 0.15  # default pause after each frame of send_all
HEARTBEAT_INTERVAL = 4.0  # idle time after which the session sends a heartbeat
HANDSHAKE_TIMEOUT = 6.0
REQUEST_TIMEOUT = 2.0
# A key whose request timed out is held back this long, so that its late reply cannot be taken by the
# next request with the same key.
LATE_REPLY_WINDOW = 0.5
CONNECT_TIMEOUT = 20.0
SCAN_TIMEOUT = 8.0
LAMP_NAME_PREFIX = "GVH601E"
# Failures of the radio link or of the operating system's Bluetooth stack.
TRANSPORT_ERRORS: tuple[type[Exception], ...] = (BleakError, OSError, TimeoutError)

ReplyKey = tuple[ProType, int]
NotifyCallback = Callable[[Any, bytearray], None]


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
    """The part of a bleak client that a Session uses."""

    @property
    def services(self) -> Iterable[ServiceLike]: ...

    async def connect(self) -> object: ...

    async def disconnect(self) -> object: ...

    async def start_notify(self, char_specifier: str, callback: NotifyCallback) -> None: ...

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None: ...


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
        return Reply.parse(decrypt(raw, key))
    except ValueError:
        return None


class Session:
    """One connected lamp. Use `async with` or call open() and close(). Not reusable after close()."""

    def __init__(
        self,
        transport: Transport,
        name: str,
        *,
        heartbeat: bytes,
        connect_lock: asyncio.Lock | None = None,
        handshake_timeout: float | None = None,
        heartbeat_interval: float | None = None,
        late_reply_window: float | None = None,
    ) -> None:
        self._transport = transport
        self.name = name
        self._heartbeat = heartbeat
        self._heartbeat_key: ReplyKey = header(heartbeat)
        self._connect_lock = asyncio.Lock() if connect_lock is None else connect_lock
        self._handshake_timeout = HANDSHAKE_TIMEOUT if handshake_timeout is None else handshake_timeout
        self._heartbeat_interval = HEARTBEAT_INTERVAL if heartbeat_interval is None else heartbeat_interval
        self._late_reply_window = LATE_REPLY_WINDOW if late_reply_window is None else late_reply_window
        self._opened = False
        self._connected = False
        self._closed = False
        self._key: bytes | None = None
        self._handshake_inbox: asyncio.Queue[bytes] | None = None
        self._pending: dict[ReplyKey, asyncio.Future[Reply]] = {}
        self._quarantine: dict[ReplyKey, float] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._last_write = 0.0
        self._link_failure: Exception | None = None

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def open(self) -> None:
        """Connect (one connect at a time across sessions sharing the lock), handshake, start the heartbeat."""
        if self._opened:
            raise RuntimeError(f"{self.name}: open() called twice")
        self._opened = True
        try:
            async with self._connect_lock:
                await self._transport.connect()
            self._connected = True
            self._handshake_inbox = asyncio.Queue()
            await self._transport.start_notify(NOTIFY_UUID, self._on_notify)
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
        """Stop the heartbeat and disconnect. Idempotent; a disconnect failure is logged, not raised."""
        if self._closed:
            return
        self._closed = True
        self._key = None
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._connected:
            self._connected = False
            try:
                await self._transport.disconnect()
            except TRANSPORT_ERRORS as exc:
                log.warning("%s: disconnect failed", self.name, exc_info=exc)

    async def send(self, frame: bytes) -> None:
        """Write one frame without waiting for an answer."""
        await self._write(frame)

    async def send_all(self, frames: Sequence[bytes], gap: float | None = None) -> None:
        """Write each frame, then pause `gap` seconds (FRAME_GAP when omitted). Nothing waits for answers."""
        pause = FRAME_GAP if gap is None else gap
        for frame in frames:
            await self._write(frame)
            await asyncio.sleep(pause)

    async def pause(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def request(self, frame: bytes, timeout: float | None = None) -> Reply:
        """Write `frame` and return the lamp's reply with the same (proType, cmd).

        Raises NoReplyError if no reply arrives within `timeout` seconds.

        Replies are matched on (proType, cmd) only. A reply that arrives after its request timed out is
        ignored if it comes within LATE_REPLY_WINDOW: the next request with that key waits out the window
        before it registers. A later reply with the same key is indistinguishable from the next request's
        own reply and is taken as that reply.
        """
        key = header(frame)
        limit = REQUEST_TIMEOUT if timeout is None else timeout
        await self._wait_out_quarantine(key)
        if key in self._pending:
            raise RuntimeError(f"{self.name}: a request for {_describe(key)} is already pending")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Reply] = loop.create_future()
        self._pending[key] = future
        try:
            await self._write(frame)
            try:
                async with asyncio.timeout(limit):
                    return await future
            except TimeoutError:
                self._quarantine[key] = loop.time() + self._late_reply_window
                raise NoReplyError(f"no reply to {_describe(key)} within {limit:g} s") from None
        finally:
            if self._pending.get(key) is future:
                del self._pending[key]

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
        await self._transport.write_gatt_char(WRITE_UUID, handshake(step), response=False)
        inbox = self._handshake_inbox
        assert inbox is not None
        try:
            async with asyncio.timeout(self._handshake_timeout):
                while True:
                    reply = _decode(await inbox.get(), COMM_KEY)
                    if reply is not None and reply.pro is ProType.HANDSHAKE and reply.cmd == step:
                        return reply.payload
                    log.debug("%s: ignored a notification while waiting for handshake step %d", self.name, step)
        except TimeoutError:
            raise HandshakeError(
                f"no reply to handshake step {step} within {self._handshake_timeout:g} s"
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
        """Send a heartbeat once no frame has been written for HEARTBEAT_INTERVAL.

        A failed write is kept as the link failure, so the next command reports it with its own error type.
        """
        loop = asyncio.get_running_loop()
        try:
            while True:
                idle = self._last_write + self._heartbeat_interval - loop.time()
                if idle > 0:
                    await asyncio.sleep(idle)
                    continue
                key = self._open_key()
                await self._transport.write_gatt_char(WRITE_UUID, encrypt(self._heartbeat, key), response=False)
                self._last_write = loop.time()
        except TRANSPORT_ERRORS as exc:
            log.warning("%s: heartbeat write failed; the next command reports the lost link", self.name, exc_info=exc)
            self._link_failure = exc


class Connector:
    """Opens sessions for lamps. Connects are serialized here, because BlueZ accepts one LE connect at a time."""

    def __init__(self, heartbeat: bytes, transport_factory: Callable[[str], Transport] | None = None) -> None:
        self._heartbeat = heartbeat
        self._transport_factory = _bleak_transport if transport_factory is None else transport_factory
        self._connect_lock = asyncio.Lock()

    @asynccontextmanager
    async def session(self, address: str, name: str | None = None) -> AsyncIterator[Session]:
        session = Session(
            self._transport_factory(address),
            address if name is None else name,
            heartbeat=self._heartbeat,
            connect_lock=self._connect_lock,
        )
        async with session:
            yield session


def _bleak_transport(address: str) -> Transport:
    return BleakClient(address, timeout=CONNECT_TIMEOUT)


async def discover(prefix: str = LAMP_NAME_PREFIX, timeout: float = SCAN_TIMEOUT) -> list[str]:
    """Addresses of advertising devices whose name starts with `prefix`."""
    devices = await BleakScanner.discover(timeout=timeout)
    return [device.address for device in devices if (device.name or "").startswith(prefix)]
