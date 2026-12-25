"""Shared test fixtures: path setup and FakeLamp, which plays the lamp side of the wire protocol offline.

FakeLamp modelling notes
- It answers the handshake, then keeps three pieces of state: power, brightness and the 3-byte MODE payload.
- A write changes state as the lamp does, as far as the code relies on:
    power (0x01)        sets power from payload byte 0.
    brightness (0x04)   sets brightness from payload byte 0.
    MODE color (0x05, submode 0x15)  the reply becomes 15 then the frame's temperature field (bytes 7..8 of the
                        frame). A color frame has zeros there, so its reply is `15 00 00`; a temperature frame
                        carries its kelvin there. Both observed on L2.
    MODE scene (0x05, submode 0x04)  the reply becomes 04 then the scene code (bytes 3..4 of the frame, little-endian).
    zone (0x36), DIY (0x50), uploads (0xA3)  change nothing that a read reports. Observed on L2: zone and DIY
                        frames leave the MODE reply unchanged, and the ZONE read is always zeros.
- Reads answer with the state, or with `read_payloads[cmd]` when a test overrides it.
- Every write is echoed unless `echo` is False. Echoes are not used by any confirmation.
- `ignore_commands` drops the named write commands: not applied and not echoed. This is how a test makes a
  confirmation fail: a lamp that never takes the frames.
- `answer_reads` False leaves every read unanswered (a silent lamp, for timeouts).
- The default start: power off, brightness 77, scene mode with code 0x1234 (not a library code), so a
  color, temperature or scene confirmation cannot pass merely because the lamp was already in that state.
- `echo_delay` delays every answer by that many seconds.
"""

import asyncio
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bleak.exc import BleakError  # noqa: E402

from govee_h601e.config import Light, LampTable  # noqa: E402
from govee_h601e.connector import Connector  # noqa: E402
from govee_h601e.frames import Command, SubMode, heartbeat  # noqa: E402
from govee_h601e.protocol import COMM_KEY, ProType, decrypt, encrypt, frame  # noqa: E402
from govee_h601e.session import Session, SessionTiming  # noqa: E402

SESSION_KEY = b"0123456789abcdef"
ECHO_PAYLOAD = b""
SCENE_AT_START = bytes((SubMode.SCENE, 0x34, 0x12))  # code 0x1234: not in the library

# Fake device addresses for the test lamp table. Not real lamps.
ADDRESSES = {
    "L1": "AA:00:00:00:00:01",
    "L2": "AA:00:00:00:00:02",
    "L3": "AA:00:00:00:00:03",
    "L4": "AA:00:00:00:00:04",
}
TABLE = LampTable(tuple(Light(name, address) for name, address in ADDRESSES.items()))
L1 = TABLE.lights[0]
L2 = TABLE.lights[1]


class FakeCharacteristic:
    def __init__(self, uuid: str, properties: Iterable[str]) -> None:
        self.uuid = uuid
        self.properties = tuple(properties)


class FakeService:
    def __init__(self, uuid: str, characteristics: Iterable[FakeCharacteristic]) -> None:
        self.uuid = uuid
        self.characteristics = tuple(characteristics)


class FakeLamp:
    """A transport that plays the lamp side of the protocol, offline. See the module docstring for the model."""

    def __init__(
        self,
        *,
        answer_hs1: bool = True,
        answer_hs2: bool = True,
        echo: bool = True,
        answer_reads: bool = True,
        echo_delay: float = 0.0,
        ignore_commands: Iterable[int] = (),
        read_payloads: Mapping[int, bytes] | None = None,
        power: bool = False,
        brightness: int = 77,
        mode: bytes = SCENE_AT_START,
        connected: bool = False,
        fail_connect: BaseException | None = None,
        fail_disconnect: bool = False,
        fail_stop_notify: bool = False,
        fail_writes: bool = False,
        services: Iterable[FakeService] = (),
    ) -> None:
        self.answer_hs1 = answer_hs1
        self.answer_hs2 = answer_hs2
        self.echo = echo
        self.answer_reads = answer_reads
        self.echo_delay = echo_delay
        self.ignore_commands = frozenset(ignore_commands)
        self.read_payloads = dict(read_payloads or {})
        self.power = power
        self.brightness = brightness
        self.mode = mode
        self.fail_connect = fail_connect
        self.fail_disconnect = fail_disconnect
        self.fail_stop_notify = fail_stop_notify
        self.fail_writes = fail_writes
        self.services = tuple(services)
        self.connected = connected
        self.connects = 0
        self.disconnects = 0
        self.notifying = False
        self.writes: list[tuple[float, bytes]] = []
        self.link_params: list[tuple[int, int, int, int]] = []
        self._callback: Callable[[Any, bytearray], None] | None = None
        self._keyed = False

    @property
    def frames(self) -> list[bytes]:
        return [plain for _time, plain in self.writes]

    async def connect(self) -> object:
        if self.fail_connect is not None:
            raise self.fail_connect
        if self.connected:
            raise BleakError("Client is already connected")
        self.connected = True
        self.connects += 1
        return True

    async def set_connection_params(self, min_interval: int, max_interval: int, latency: int, timeout: int) -> None:
        self.link_params.append((min_interval, max_interval, latency, timeout))

    async def disconnect(self) -> object:
        self.disconnects += 1
        self.connected = False
        if self.fail_disconnect:
            raise OSError("link already gone")
        return True

    async def start_notify(self, char_specifier: str, callback: Callable[[Any, bytearray], None]) -> None:
        self._callback = callback
        self._keyed = False  # each session subscribes, then handshakes from the start
        self.notifying = True

    async def stop_notify(self, char_specifier: str) -> None:
        if self.fail_stop_notify:
            raise OSError("notify already gone")
        self.notifying = False

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        if self.fail_writes:
            raise OSError("write failed")
        if not self._keyed:
            self._answer_handshake(decrypt(data, COMM_KEY)[1])
            return
        plain = decrypt(data, SESSION_KEY)
        self.writes.append((asyncio.get_running_loop().time(), plain))
        pro, cmd = ProType(plain[0]), plain[1]
        if pro is ProType.READ:
            if self.answer_reads:
                self._reply_later(frame(ProType.READ, cmd, self._read_payload(cmd)))
            return
        if pro is ProType.WRITE:
            if cmd in self.ignore_commands:
                return
            self._apply(plain)
        if self.echo:
            self._reply_later(frame(pro, cmd, ECHO_PAYLOAD))

    def _answer_handshake(self, step: int) -> None:
        if step == 1 and self.answer_hs1:
            self.notify_plain(frame(ProType.HANDSHAKE, 1, SESSION_KEY), COMM_KEY)
        elif step == 2:
            self._keyed = True
            if self.answer_hs2:
                self.notify_plain(frame(ProType.HANDSHAKE, 2), COMM_KEY)

    def _apply(self, plain: bytes) -> None:
        cmd, value = plain[1], plain[2]
        if cmd == Command.POWER:
            self.power = value == 1
        elif cmd == Command.BRIGHTNESS:
            self.brightness = value
        elif cmd == Command.MODE and value == SubMode.COLOR:
            self.mode = bytes((SubMode.COLOR,)) + plain[7:9]
        elif cmd == Command.MODE and value == SubMode.SCENE:
            self.mode = bytes((SubMode.SCENE,)) + plain[3:5]

    def _read_payload(self, cmd: int) -> bytes:
        if cmd in self.read_payloads:
            return self.read_payloads[cmd]
        if cmd == Command.POWER:
            return bytes((int(self.power),))
        if cmd == Command.BRIGHTNESS:
            return bytes((self.brightness,))
        if cmd == Command.MODE:
            return self.mode
        return bytes(1)

    def _reply_later(self, plain: bytes) -> None:
        raw = encrypt(plain, SESSION_KEY)
        loop = asyncio.get_running_loop()
        if self.echo_delay > 0:
            loop.call_later(self.echo_delay, self._deliver, raw)
        else:
            loop.call_soon(self._deliver, raw)

    def notify_plain(self, plain: bytes, key: bytes) -> None:
        self.notify_raw(encrypt(plain, key))

    def notify_raw(self, raw: bytes) -> None:
        assert self._callback is not None, "notifications start after start_notify"
        asyncio.get_running_loop().call_soon(self._deliver, raw)

    def _deliver(self, raw: bytes) -> None:
        if self._callback is not None and self.notifying:
            self._callback(None, bytearray(raw))


def fast_timing(**overrides: float) -> SessionTiming:
    """Short bounds for tests. The heartbeat is parked far away unless a test asks for it."""
    values: dict[str, float] = {
        "handshake_timeout": 0.2,
        "request_timeout": 1.0,
        "late_reply_window": 0.1,
        "heartbeat_interval": 30.0,
    }
    values.update(overrides)
    return SessionTiming(**values)  # type: ignore[arg-type]


def fast_session(lamp: FakeLamp, name: str = "T", timing: SessionTiming | None = None) -> Session:
    return Session(lamp, name, heartbeat=heartbeat(), timing=fast_timing() if timing is None else timing)


def connector_for(lamps: Mapping[str, FakeLamp], timing: SessionTiming | None = None) -> Connector:
    """A Connector whose connect function hands out the given lamps, keyed by address."""

    async def connect(target: Any) -> FakeLamp:
        lamp = lamps[target]
        await lamp.connect()
        return lamp

    return Connector(connect=connect, timing=fast_timing() if timing is None else timing)


def readme_lamp_file() -> str:
    """The TOML block that README.md gives as the lamp file example."""
    import re

    text = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"```toml\n(.*?)```", text, re.S)
    assert match is not None, "README.md has no ```toml example"
    return match.group(1)
