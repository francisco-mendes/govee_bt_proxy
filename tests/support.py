"""The fakes and helpers every test shares: a lamp that speaks the wire protocol offline, and the Bluetooth stack.

FakeLamp answers the handshake, then keeps power, brightness and the 3-byte MODE payload:
- A color frame has zeros in its temperature field, so the MODE reply becomes `15 00 00`; a temperature frame carries
  its kelvin there. A scene select makes the reply `04` and the scene code, little-endian.
- Zone frames and uploads change nothing that a read reports.
- `ignore_commands` drops the named write commands: a lamp that never takes the frames.
- The default start is power off, brightness 77 and a scene that is not in the library, so that no confirmation passes
  merely because the lamp was already in that state.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from bleak.exc import BleakError
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.govee_h601e.const import DOMAIN
from custom_components.govee_h601e.core.frames import Command, SubMode
from custom_components.govee_h601e.core.protocol import COMM_KEY, ProType, decrypt, encrypt, frame
from custom_components.govee_h601e.core.session import Session, SessionTiming

SESSION_KEY = b"0123456789abcdef"
SCENE_AT_START = bytes((SubMode.SCENE, 0x34, 0x12))  # code 0x1234: not in the library
ADDRESSES = {"L1": "AA:00:00:00:00:01", "L2": "AA:00:00:00:00:02"}


class FakeLamp:
    """A client that plays the lamp side of the protocol. See the module docstring for the model."""

    def __init__(
        self,
        *,
        answer_hs1: bool = True,
        answer_hs2: bool = True,
        echo: bool = True,
        answer_reads: bool = True,
        ignore_commands: Iterable[int] = (),
        power: bool = False,
        brightness: int = 77,
        mode: bytes = SCENE_AT_START,
    ) -> None:
        self.answer_hs1 = answer_hs1
        self.answer_hs2 = answer_hs2
        self.echo = echo
        self.answer_reads = answer_reads
        self.echo_delay = 0.0  # delays every answer by that many seconds
        self.ignore_commands = frozenset(ignore_commands)
        self.power = power
        self.brightness = brightness
        self.mode = mode
        self.fail_connect: BaseException | None = None
        self.fail_disconnect = False
        self.fail_stop_notify = False
        self.fail_writes = False
        self.connected = False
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
            self._reply_later(frame(pro, cmd))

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


class Link:
    """One BLE link to a fake lamp. The lamp's state is shared; the link carries the disconnect callback its connect
    was given, and disconnecting a link that is up fires that callback, as bleak does."""

    def __init__(self, lamp: FakeLamp, disconnected: Callable[[Any], None] | None) -> None:
        self.lamp = lamp
        self.disconnected = disconnected
        self.up = True

    async def disconnect(self) -> bool:
        if self.up:
            self.up = False
            await self.lamp.disconnect()
            if self.disconnected is not None:
                self.disconnected(self)
        return True

    async def start_notify(self, char_specifier: str, callback: Callable[[Any, bytearray], None]) -> None:
        await self.lamp.start_notify(char_specifier, callback)

    async def stop_notify(self, char_specifier: str) -> None:
        if not self.up:
            raise BleakError("Not connected")
        await self.lamp.stop_notify(char_specifier)

    async def write_gatt_char(self, char_specifier: str, data: bytes, response: bool = False) -> None:
        await self.lamp.write_gatt_char(char_specifier, data, response)

    async def set_connection_params(self, min_interval: int, max_interval: int, latency: int, timeout: int) -> None:
        await self.lamp.set_connection_params(min_interval, max_interval, latency, timeout)


class FakeBle:
    """Stands in for the Bluetooth stack: one FakeLamp per address, the links made to each, and what the stack offers."""

    def __init__(self) -> None:
        self.lamps: dict[str, FakeLamp] = {address: FakeLamp() for address in ADDRESSES.values()}
        self.links: dict[str, list[Link]] = {address: [] for address in ADDRESSES.values()}
        self.visible: set[str] = set(ADDRESSES.values())
        self.connects = 0
        self.lookups = 0

    def device(self, address: str) -> SimpleNamespace | None:
        """What the stack offers for `address`: a BLEDevice-like object while the lamp is in range."""
        self.lookups += 1
        if address not in self.visible:
            return None
        return SimpleNamespace(address=address, details={"source": "hci0"})

    async def establish(
        self, client_class: Any, device: SimpleNamespace, name: str, disconnected_callback: Any = None, **_: Any
    ) -> Link:
        self.connects += 1
        address = device.address
        lamp = self.lamps[address]
        await lamp.connect()
        link = Link(lamp, disconnected_callback)
        self.links[address].append(link)
        return link

    def drop(self, address: str) -> None:
        """The current link goes down on its own: the lamp is off the air and the stack fires that link's callback."""
        link = self.links[address][-1]
        link.up = False
        self.lamps[address].connected = False
        assert link.disconnected is not None, "the lamp was never connected"
        link.disconnected(link)

    def fire_late(self, address: str, index: int) -> None:
        """An earlier link's disconnect callback fires after the lamp has moved on to a newer link."""
        link = self.links[address][index]
        assert link.disconnected is not None, "the lamp was never connected"
        link.disconnected(link)


def fast_timing(**overrides: float) -> SessionTiming:
    """Short bounds for tests. The heartbeat is parked far away unless a test asks for it."""
    values = {"handshake_timeout": 0.2, "request_timeout": 1.0, "late_reply_window": 0.1, "heartbeat_interval": 30.0}
    return SessionTiming(**(values | overrides))


@asynccontextmanager
async def open_session(lamp: FakeLamp, **timing: float) -> AsyncIterator[Session]:
    session = Session(lamp, "T", fast_timing(**timing))
    await session.open()
    try:
        yield session
    finally:
        await session.close()


def entity_id(hass: HomeAssistant, platform: Platform, address: str, key: str) -> str:
    """The entity id of a lamp entity, found by its unique id."""
    entity = er.async_get(hass).async_get_entity_id(platform.value, DOMAIN, f"{address}_{key}")
    assert entity is not None, f"no {platform.value} entity {key} for {address}"
    return entity


async def until(condition: Callable[[], bool], timeout: float = 5) -> None:
    """Yields to the event loop until `condition` holds; fails after `timeout` seconds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def contains_run(frames: Sequence[bytes], run: Sequence[bytes]) -> bool:
    """True when `run` appears as consecutive frames in `frames`."""
    width = len(run)
    return any(list(frames[index : index + width]) == list(run) for index in range(len(frames) - width + 1))
