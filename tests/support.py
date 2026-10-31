"""Shared test fixtures: path setup and FakeLamp, which plays the lamp side of the wire protocol offline."""

import asyncio
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from govee_h601e.frames import Command, heartbeat  # noqa: E402
from govee_h601e.protocol import COMM_KEY, ProType, decrypt, encrypt, frame  # noqa: E402
from govee_h601e.session import Connector, Session  # noqa: E402

SESSION_KEY = b"0123456789abcdef"
ECHO_PAYLOAD_ZERO = b""


class FakeCharacteristic:
    def __init__(self, uuid: str, properties: Iterable[str]) -> None:
        self.uuid = uuid
        self.properties = tuple(properties)


class FakeService:
    def __init__(self, uuid: str, characteristics: Iterable[FakeCharacteristic]) -> None:
        self.uuid = uuid
        self.characteristics = tuple(characteristics)


class FakeLamp:
    """A transport that answers the handshake, echoes commands and records every frame written after it.

    `writes` holds (loop time, plaintext frame) for each encrypted write after the handshake, so tests can
    check both content and pacing. `read_values` gives the answer to each read command.
    """

    def __init__(
        self,
        *,
        answer_hs1: bool = True,
        answer_hs2: bool = True,
        echo: bool = True,
        read_values: Mapping[int, int] | None = None,
        fail_connect: BaseException | None = None,
        fail_disconnect: bool = False,
        services: Iterable[FakeService] = (),
    ) -> None:
        self.answer_hs1 = answer_hs1
        self.answer_hs2 = answer_hs2
        self.echo = echo
        self.read_values = dict(read_values or {})
        self.fail_connect = fail_connect
        self.fail_disconnect = fail_disconnect
        self.fail_writes = False
        self.services = tuple(services)
        self.connects = 0
        self.disconnects = 0
        self.writes: list[tuple[float, bytes]] = []
        self._callback: Callable[[Any, bytearray], None] | None = None
        self._keyed = False

    @property
    def frames(self) -> list[bytes]:
        return [plain for _time, plain in self.writes]

    async def connect(self) -> object:
        if self.fail_connect is not None:
            raise self.fail_connect
        self.connects += 1
        return True

    async def disconnect(self) -> object:
        self.disconnects += 1
        if self.fail_disconnect:
            raise OSError("link already gone")
        return True

    async def start_notify(self, char_specifier: str, callback: Callable[[Any, bytearray], None]) -> None:
        self._callback = callback

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        if self.fail_writes:
            raise OSError("write failed")
        if not self._keyed:
            self._answer_handshake(decrypt(data, COMM_KEY)[1])
            return
        plain = decrypt(data, SESSION_KEY)
        self.writes.append((asyncio.get_running_loop().time(), plain))
        if self.echo:
            self.reply_to(plain)

    def _answer_handshake(self, step: int) -> None:
        if step == 1 and self.answer_hs1:
            self.notify_plain(frame(ProType.HANDSHAKE, 1, SESSION_KEY), COMM_KEY)
        elif step == 2:
            self._keyed = True
            if self.answer_hs2:
                self.notify_plain(frame(ProType.HANDSHAKE, 2), COMM_KEY)

    def reply_to(self, plain: bytes) -> None:
        pro, cmd = ProType(plain[0]), plain[1]
        payload = bytes((self.read_values.get(cmd, 0),)) if pro is ProType.READ else ECHO_PAYLOAD_ZERO
        self.notify_plain(frame(pro, cmd, payload), SESSION_KEY)

    def notify_plain(self, plain: bytes, key: bytes) -> None:
        self.notify_raw(encrypt(plain, key))

    def notify_raw(self, raw: bytes) -> None:
        assert self._callback is not None, "notifications start after start_notify"
        asyncio.get_running_loop().call_soon(self._callback, None, bytearray(raw))


def fast_session(lamp: FakeLamp, name: str = "T", **kwargs: Any) -> Session:
    return Session(lamp, name, heartbeat=heartbeat(), **kwargs)


def connector_for(lamps: Mapping[str, FakeLamp]) -> Connector:
    """A Connector whose transports are the given lamps, keyed by address."""
    return Connector(heartbeat(), transport_factory=lambda address: lamps[address])


def expected_command(cmd: Command) -> int:
    return int(cmd)
