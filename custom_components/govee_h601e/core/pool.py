"""Lamp sessions that stay open between commands.

Reaching a lamp is slow (seconds to connect, about ten to disconnect), so a process that serves many commands holds each
lamp's session open and reuses it. The pool satisfies the runner's SessionOpener, so a program runs on a pooled lamp
exactly as it runs on a freshly connected one. Commands to one lamp run one at a time; commands to different lamps
run together.

A session is replaced when its heartbeat found the link down, after a command that failed with one of the pool's link
errors (by default a transport error or no answer from the lamp), and after a caller reports the link gone through
`link_lost()`. The command that hits a dead link still fails; the next one reconnects. `release()` closes one lamp's
session on purpose, and `close()` does that for every lamp.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field

from .connector import Connector, Target, target_label
from .errors import NoReplyError
from .session import TRANSPORT_ERRORS, Session

log = logging.getLogger(__name__)

LINK_ERRORS: tuple[type[Exception], ...] = (NoReplyError, *TRANSPORT_ERRORS)


@dataclass(frozen=True)
class _Open:
    """An open session and the stack that will close it."""

    stack: AsyncExitStack
    session: Session


@dataclass
class _Held:
    """One lamp's slot: the lock that serializes its commands, and the open session if there is one."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    open: _Open | None = None
    latest: Session | None = None  # the last session started: the open one, or the one still in its handshake

    def started(self, session: Session) -> None:
        self.latest = session


class LampPool:
    """The lamps' sessions, one slot per lamp. Use it through open(), session(), link_lost(), release() and close()."""

    def __init__(
        self, connector: Connector | None = None, *, link_errors: tuple[type[Exception], ...] = LINK_ERRORS
    ) -> None:
        """`link_errors` are the errors that drop a command's session. A caller that learns of lost links from the
        transport (a disconnect callback) can leave NoReplyError out, so that a reply held up on its way does not cost
        the link."""
        self._connector = Connector() if connector is None else connector
        self._link_errors = link_errors
        self._held: dict[str, _Held] = {}

    def _slot(self, target: Target) -> _Held:
        label = target_label(target)
        slot = self._held.get(label)
        if slot is None:
            slot = self._held[label] = _Held()
        return slot

    async def _live(self, slot: _Held, target: Target, name: str | None) -> Session:
        """The slot's session, opened first if there is none or its link is known to be down. The slot is locked."""
        if slot.open is not None and slot.open.session.link_failure is None:
            return slot.open.session
        await self._drop(slot)
        stack = AsyncExitStack()
        session = await stack.enter_async_context(self._connector.session(target, name, on_connected=slot.started))
        slot.open = _Open(stack, session)
        return session

    @staticmethod
    async def _drop(slot: _Held) -> None:
        opened, slot.open = slot.open, None
        if opened is not None:
            await opened.stack.aclose()

    async def open(self, target: Target, name: str | None = None) -> None:
        """Make sure the lamp has a live session, connecting it if needed."""
        slot = self._slot(target)
        async with slot.lock:
            await self._live(slot, target, name)

    @asynccontextmanager
    async def session(self, target: Target, name: str | None = None) -> AsyncIterator[Session]:
        """The lamp's live session, for one command. The session stays open afterwards."""
        slot = self._slot(target)
        async with slot.lock:
            session = await self._live(slot, target, name)
            try:
                yield session
            except self._link_errors:
                await self._drop(slot)
                raise

    def link_lost(self, target: Target, error: Exception) -> None:
        """Mark the lamp's session as cut off, for a caller that learned from outside (a transport's disconnect
        callback) that its link is gone. The next open() or session() replaces it; a command running on it fails with
        `error` at its next write, and a handshake in progress fails with it at once. A report that comes before the
        lamp's next session has started does not touch that session."""
        slot = self._held.get(target_label(target))
        if slot is not None and slot.latest is not None:
            slot.latest.fail_link(error)

    async def release(self, target: Target) -> None:
        """Close and disconnect the lamp's session if it has one. A later command reconnects the lamp.

        The slot stays: a command may already be queued on its lock, and removing the slot would let that command
        connect a lamp the pool no longer tracks.
        """
        slot = self._held.get(target_label(target))
        if slot is None:
            return
        async with slot.lock:
            await self._drop(slot)

    async def close(self) -> None:
        """Close and disconnect every lamp, all at once, each after a command already running on it has ended. A lamp
        that fails to close is logged, not raised."""
        labels = list(self._held)
        outcomes = await asyncio.gather(*(self.release(label) for label in labels), return_exceptions=True)
        for label, outcome in zip(labels, outcomes):
            if isinstance(outcome, BaseException):
                log.warning("%s: closing failed", label, exc_info=outcome)
