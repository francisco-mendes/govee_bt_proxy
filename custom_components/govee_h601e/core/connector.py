"""Connection ownership: connect a lamp, run a Session on it, then disconnect. The only module that connects.

The Connector owns connect, disconnect and the connect lock. Connects are serialized because BlueZ accepts one LE
connect at a time; a caller that does not need that (the Home Assistant integration, whose Bluetooth manager
allocates connections) turns it off. A caller that connects with its own helper (for example bleak-retry-connector)
passes a `connect` function that returns the connected client; the Connector then owns disconnecting it.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

from .frames import heartbeat
from .session import TRANSPORT_ERRORS, Client, Session, SessionTiming

log = logging.getLogger(__name__)

Target = BLEDevice | str  # a discovered device, or an address
ConnectFunction = Callable[[Target], Awaitable[Client]]
DEFAULT_CONNECT_TIMEOUT = 20.0
LAMP_NAME_PREFIX = "GVH601E"
SCAN_TIMEOUT = 8.0


def target_label(target: Target) -> str:
    return target if isinstance(target, str) else target.address


async def _bleak_connect(target: Target) -> Client:
    client = BleakClient(target, timeout=DEFAULT_CONNECT_TIMEOUT)
    try:
        await client.connect()
    except BaseException:
        # A connect that fails or is cancelled can leave the link up, and nothing else owns this client yet.
        await _disconnect(client, target_label(target))
        raise
    return client


class Connector:
    """Opens sessions for lamps. Connects are serialized here by default, because BlueZ accepts one LE connect at a
    time."""

    def __init__(
        self,
        *,
        connect: ConnectFunction | None = None,
        timing: SessionTiming | None = None,
        serialize_connects: bool = True,
    ) -> None:
        """Without `connect`, bleak connects, within DEFAULT_CONNECT_TIMEOUT. `serialize_connects=False` lets connects
        to different lamps run together, for a caller that serializes them itself where needed; one slow connect then
        holds up no other lamp."""
        self._heartbeat = heartbeat()
        self._timing = SessionTiming() if timing is None else timing
        self._connect = _bleak_connect if connect is None else connect
        self._connect_lock = asyncio.Lock() if serialize_connects else None

    @asynccontextmanager
    async def session(
        self, target: Target, name: str | None = None, *, on_connected: Callable[[Session], None] | None = None
    ) -> AsyncIterator[Session]:
        """Connect `target`, yield an open session on it, then close the session and disconnect.

        A failed connect is raised with nothing to disconnect, and releases the lock. A failed handshake disconnects.
        `on_connected` receives the session before its handshake, so that a caller can report a link lost during it.
        """
        label = target_label(target) if name is None else name
        if self._connect_lock is None:
            client = await self._connect(target)
        else:
            async with self._connect_lock:
                client = await self._connect(target)
        try:
            session = Session(client, label, heartbeat=self._heartbeat, timing=self._timing)
            if on_connected is not None:
                on_connected(session)
            async with session:
                yield session
        finally:
            await _disconnect(client, label)


async def _disconnect(client: Client, label: str) -> None:
    """Disconnect. A cancelled caller is held until the disconnect has finished: nothing else owns the client, and a
    new connect must not start before the old link is gone."""
    task = asyncio.ensure_future(client.disconnect())
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            cancelled = exc
    try:
        task.result()
    except TRANSPORT_ERRORS as exc:
        log.warning("%s: disconnect failed: %r", label, exc)
        log.debug("%s: disconnect failure", label, exc_info=exc)
    if cancelled is not None:
        raise cancelled


async def discover(prefix: str = LAMP_NAME_PREFIX, timeout: float = SCAN_TIMEOUT) -> list[str]:
    """Addresses of advertising devices whose name starts with `prefix`."""
    devices = await BleakScanner.discover(timeout=timeout)
    return [device.address for device in devices if (device.name or "").startswith(prefix)]
