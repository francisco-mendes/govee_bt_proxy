"""Running programs on lamps: one LampResult per lamp, isolated failures, and the text of a failure.

A failure that can be reported as an ordinary FAIL line is an EXPECTED_ERRORS member. Any other exception is still
reported against its lamp, with its type, and logged with its traceback at DEBUG.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from .config import Light
from .connector import Connector, Target
from .errors import H601EError
from .programs import Program
from .session import TRANSPORT_ERRORS, Session

log = logging.getLogger(__name__)

EXPECTED_ERRORS: tuple[type[Exception], ...] = (H601EError, *TRANSPORT_ERRORS)


class SessionOpener(Protocol):
    """Opens an open Session for a lamp target, for the duration of an `async with`. Connector satisfies it."""

    def session(self, target: Target, name: str | None = None) -> AbstractAsyncContextManager[Session]: ...


class LampOpenError(H601EError):
    """A lamp could not be connected or started. The message names the lamp."""


def failure_reason(error: BaseException) -> str:
    """The text printed after FAIL: the message, or the type name when the message is empty.

    An error that is not expected is marked as unexpected, so that it reads differently from a lamp's answer.
    """
    name = type(error).__name__
    text = str(error)
    if isinstance(error, EXPECTED_ERRORS):
        return text or name
    return f"unexpected {name}: {text}" if text else f"unexpected {name}"


@dataclass(frozen=True)
class LampResult:
    light: Light
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def reason(self) -> str:
        return "" if self.error is None else failure_reason(self.error)


async def _run_one(opener: SessionOpener, light: Light, program: Program) -> LampResult:
    try:
        async with opener.session(light.address, light.name) as session:
            await program(session)
    except Exception as exc:
        if not isinstance(exc, EXPECTED_ERRORS):
            log.debug("%s: unexpected error", light.name, exc_info=exc)
        return LampResult(light, exc)
    return LampResult(light)


async def run_on_lights(
    lights: Sequence[Light], program: Program, opener: SessionOpener | None = None
) -> tuple[LampResult, ...]:
    """Run `program` on every light concurrently. One lamp's failure never affects another's result."""
    source = Connector() if opener is None else opener
    return tuple(await asyncio.gather(*(_run_one(source, light, program) for light in lights)))


@asynccontextmanager
async def open_sessions(
    lights: Sequence[Light], opener: SessionOpener | None = None
) -> AsyncIterator[dict[str, Session]]:
    """Open a session per light, keyed by light name. All of them are closed on exit, even on error.

    A lamp that cannot be opened raises LampOpenError naming it; the sessions already open are closed first.
    """
    source = Connector() if opener is None else opener
    async with AsyncExitStack() as stack:
        sessions: dict[str, Session] = {}
        for light in lights:
            try:
                sessions[light.name] = await stack.enter_async_context(source.session(light.address, light.name))
            except Exception as exc:
                raise LampOpenError(f"{light.name}: {failure_reason(exc)}") from exc
        yield sessions
