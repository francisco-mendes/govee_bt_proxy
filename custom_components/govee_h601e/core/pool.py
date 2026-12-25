"""Lamp sessions that stay open between commands.

Reaching a lamp is slow (seconds to connect, about ten to disconnect), so each lamp's session is held open and reused.
Commands to one lamp run one at a time; commands to different lamps run together.

A session is replaced when its heartbeat found the link down, after a command that failed with a transport error, and
after a caller reports the link gone through `link_lost()`. An unanswered request keeps it: the reply may only be held
up on its way. The command that hits a dead link still fails; the next one reconnects.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from .session import TRANSPORT_ERRORS, Client, Session, SessionTiming

log = logging.getLogger(__name__)


@dataclass
class _Slot:
    """One lamp's slot: the lock that serializes its commands, and the open session with its client if there is one."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    open: tuple[Session, Client] | None = None
    latest: Session | None = None  # the last session started: the open one, or the one still in its handshake


class LampPool:
    """The lamps' sessions, one slot per address. `connect` returns a connected client, which the pool disconnects."""

    def __init__(self, connect: Callable[[str], Awaitable[Client]], timing: SessionTiming) -> None:
        self._connect = connect
        self._timing = timing
        self._slots: dict[str, _Slot] = {}

    async def _live(self, slot: _Slot, address: str, name: str) -> Session:
        """The slot's session, opened first if there is none or its link is known to be down. The slot is locked."""
        if slot.open is not None and slot.open[0].link_failure is None:
            return slot.open[0]
        await self._drop(slot)
        client = await self._connect(address)
        slot.latest = session = Session(client, name, self._timing)
        try:
            await session.open()
        except BaseException:
            await _disconnect(client, name)
            raise
        slot.open = session, client
        return session

    @staticmethod
    async def _drop(slot: _Slot) -> None:
        opened, slot.open = slot.open, None
        if opened is not None:
            session, client = opened
            try:
                await session.close()
            finally:
                await _disconnect(client, session.name)

    async def open(self, address: str, name: str) -> None:
        """Make sure the lamp has a live session, connecting it if needed."""
        async with self.session(address, name):
            pass

    @asynccontextmanager
    async def session(self, address: str, name: str) -> AsyncIterator[Session]:
        """The lamp's live session, for one command. The session stays open afterwards."""
        slot = self._slots.setdefault(address, _Slot())
        async with slot.lock:
            session = await self._live(slot, address, name)
            try:
                yield session
            except TRANSPORT_ERRORS:
                await self._drop(slot)
                raise

    def link_lost(self, address: str, error: Exception) -> None:
        """Mark the lamp's session as cut off, for a caller that learned from outside (a transport's disconnect
        callback) that its link is gone. The next open() or session() replaces it; a command running on it fails with
        `error` at its next write, and a handshake in progress fails with it at once. A report that comes before the
        lamp's next session has started does not touch that session."""
        slot = self._slots.get(address)
        if slot is not None and slot.latest is not None:
            slot.latest.fail_link(error)

    async def release(self, address: str) -> None:
        """Close and disconnect the lamp's session if it has one. A later command reconnects the lamp.

        The slot stays: a command may already be queued on its lock, and removing the slot would let that command
        connect a lamp the pool no longer tracks.
        """
        slot = self._slots.get(address)
        if slot is None:
            return
        async with slot.lock:
            await self._drop(slot)

    async def close(self) -> None:
        """Close and disconnect every lamp, all at once, each after a command already running on it has ended. A lamp
        that fails to close is logged, not raised."""
        addresses = list(self._slots)
        outcomes = await asyncio.gather(*map(self.release, addresses), return_exceptions=True)
        for address, outcome in zip(addresses, outcomes):
            if isinstance(outcome, BaseException):
                log.warning("%s: closing failed", address, exc_info=outcome)


async def _disconnect(client: Client, name: str) -> None:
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
        log.warning("%s: disconnect failed: %r", name, exc)
        log.debug("%s: disconnect failure", name, exc_info=exc)
    if cancelled is not None:
        raise cancelled
