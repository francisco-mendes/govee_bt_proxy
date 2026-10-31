"""Lamps by name, and running one program on several lamps with one result per lamp.

The name table lives here so that the CLI and the diagnostics share it.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from .errors import H601EError
from .frames import heartbeat
from .programs import Program
from .session import TRANSPORT_ERRORS, Connector, Session, discover

log = logging.getLogger(__name__)

# Failures a lamp run can report as an ordinary FAIL line, without a traceback.
EXPECTED_ERRORS: tuple[type[Exception], ...] = (H601EError, *TRANSPORT_ERRORS)


class SessionOpener(Protocol):
    """Opens an open Session for a lamp address, for the duration of an `async with`."""

    def session(self, address: str, name: str | None = None) -> AbstractAsyncContextManager[Session]: ...


@dataclass(frozen=True)
class Light:
    name: str
    address: str


# Invariant: each lamp name maps to exactly one device address. Room layout, top view: L4 L3 / L1 L2.
LIGHTS: Mapping[str, Light] = MappingProxyType(
    {
        "L1": Light("L1", "0C:4E:A0:E1:68:4E"),
        "L2": Light("L2", "A8:46:74:2A:90:3E"),
        "L3": Light("L3", "0C:4E:A0:E1:70:26"),
        "L4": Light("L4", "0C:4E:A0:E1:82:DE"),
    }
)
_MAC_ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")


def light_for_address(address: str) -> Light:
    """The named light for a known address, otherwise the address itself as the name."""
    upper = address.upper()
    for light in LIGHTS.values():
        if light.address == upper:
            return light
    return Light(upper, upper)


def resolve_light(token: str) -> Light:
    """A lamp name (L1..L4, any case) or a MAC address. Anything else is an error."""
    key = token.upper()
    if key in LIGHTS:
        return LIGHTS[key]
    if _MAC_ADDRESS.fullmatch(token):
        return light_for_address(token)
    raise ValueError(f"unknown lamp {token!r}: use {', '.join(LIGHTS)} or a MAC address")


async def discover_lights() -> tuple[Light, ...]:
    return tuple(light_for_address(address) for address in await discover())


@dataclass(frozen=True)
class LampResult:
    light: Light
    error: Exception | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def reason(self) -> str:
        """Why the lamp failed, with the exception type when the message is empty."""
        if self.error is None:
            return ""
        name = type(self.error).__name__
        text = str(self.error)
        if isinstance(self.error, EXPECTED_ERRORS):
            return text or name
        return f"unexpected {name}: {text}" if text else f"unexpected {name}"


def _default_opener() -> SessionOpener:
    return Connector(heartbeat())


async def _run_one(opener: SessionOpener, light: Light, program: Program) -> LampResult:
    try:
        async with opener.session(light.address, light.name) as session:
            await program(session)
    except EXPECTED_ERRORS as exc:
        return LampResult(light, exc)
    except Exception as exc:
        log.debug("%s: unexpected error", light.name, exc_info=exc)
        return LampResult(light, exc)
    return LampResult(light)


async def run_on_lights(
    lights: Sequence[Light], program: Program, opener: SessionOpener | None = None
) -> tuple[LampResult, ...]:
    """Run `program` on every light concurrently. One lamp's failure never affects another's result."""
    source = _default_opener() if opener is None else opener
    return tuple(await asyncio.gather(*(_run_one(source, light, program) for light in lights)))


@asynccontextmanager
async def open_sessions(
    lights: Sequence[Light], opener: SessionOpener | None = None
) -> AsyncIterator[dict[str, Session]]:
    """Open a session per light, keyed by light name. All of them are closed on exit, even on error."""
    source = _default_opener() if opener is None else opener
    async with AsyncExitStack() as stack:
        sessions: dict[str, Session] = {}
        for light in lights:
            sessions[light.name] = await stack.enter_async_context(source.session(light.address, light.name))
        yield sessions
