"""Connection ownership: connect a lamp, run a Session on it, then disconnect. The only module that connects.

The Connector owns connect, disconnect and the connect lock. Connects are serialized because BlueZ accepts one LE
connect at a time; a caller that does not need that (the Home Assistant integration, whose Bluetooth manager
allocates connections) turns it off. A caller that connects with its own helper (for example bleak-retry-connector) passes a `connect` function that
returns the connected client; the Connector then owns disconnecting it, and `connect_timeout` is not allowed, because
the caller owns the connect.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial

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


async def _bleak_connect(target: Target, timeout: float) -> Client:
    client = BleakClient(target, timeout=timeout)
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
        connect_timeout: float | None = None,
        serialize_connects: bool = True,
    ) -> None:
        """Without `connect`, the default bleak connect uses `connect_timeout` (DEFAULT_CONNECT_TIMEOUT when
        omitted). With `connect`, the caller owns the timeout, so passing `connect_timeout` as well is an error
        rather than a value that is silently ignored. `serialize_connects=False` lets connects to different lamps run
        together, for a caller that serializes them itself where needed; one slow connect then holds up no other lamp."""
        if connect is not None and connect_timeout is not None:
            raise ValueError("connect_timeout applies only to the default bleak connect; a custom connect owns it")
        self._heartbeat = heartbeat()
        self._timing = SessionTiming() if timing is None else timing
        timeout = DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else connect_timeout
        self._connect = partial(_bleak_connect, timeout=timeout) if connect is None else connect
        self._connect_lock = asyncio.Lock() if serialize_connects else None

    @asynccontextmanager
    async def session(self, target: Target, name: str | None = None) -> AsyncIterator[Session]:
        """Connect `target`, yield an open session on it, then close the session and disconnect.

        A failed connect is raised with nothing to disconnect, and releases the lock. A failed handshake disconnects.
        """
        label = target_label(target) if name is None else name
        if self._connect_lock is None:
            client = await self._connect(target)
        else:
            async with self._connect_lock:
                client = await self._connect(target)
        try:
            async with Session(client, label, heartbeat=self._heartbeat, timing=self._timing) as session:
                yield session
        finally:
            await _disconnect(client, label)


async def _disconnect(client: Client, label: str) -> None:
    try:
        await client.disconnect()
    except TRANSPORT_ERRORS as exc:
        log.warning("%s: disconnect failed: %r", label, exc)
        log.debug("%s: disconnect failure", label, exc_info=exc)


async def discover(prefix: str = LAMP_NAME_PREFIX, timeout: float = SCAN_TIMEOUT) -> list[str]:
    """Addresses of advertising devices whose name starts with `prefix`."""
    devices = await BleakScanner.discover(timeout=timeout)
    return [device.address for device in devices if (device.name or "").startswith(prefix)]
