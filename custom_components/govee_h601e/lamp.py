"""The connection and state of each lamp, shared by its entities.

One Hub per Home Assistant instance holds the LampPool and the connect locks for every lamp. Each config entry owns a
Lamp: it keeps the lamp connected, polls its state, reconnects after a drop, and holds what the entities show.
Commands go through `Lamp.send`, which runs a library program on the lamp's session and turns library errors into
HomeAssistantError.
"""

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .const import POLL_INTERVAL, RECONNECT_DELAYS
from .core import LampPool, read_state
from .core.connector import Connector
from .core.errors import H601EError, NoReplyError
from .core.programs import LampState, Program
from .core.session import TRANSPORT_ERRORS, Client, Session
from .core.values import SpeedLevel, ZoneState
from .logic import (
    INITIAL_LIGHT,
    LightView,
    SceneIndex,
    WholeLampCommand,
    light_view_from,
    zone_after,
)

_LOGGER = logging.getLogger(__name__)

# Errors that mean the link to the lamp is gone or never answered: the lamp is marked unavailable and reconnected.
_LINK_LOST = (NoReplyError, *TRANSPORT_ERRORS)


class NotInRange(ConnectionError):
    """No adapter or proxy hears the lamp right now, so there was nothing to connect to. An advertisement from the lamp
    is the sign that this has changed."""


async def _read_state(session: Session) -> LampState:
    """read_state, asked once more when the lamp leaves a read unanswered. One missed reply does not mean the link is
    gone; letting it through would mark the lamp unavailable and reconnect it."""
    try:
        return await read_state(session)
    except NoReplyError as exc:
        _LOGGER.debug("%s: %s; reading the state again", session.name, exc)
        return await read_state(session)


class Hub:
    """What all lamps share: the pool, the scene index, and the lamps by address."""

    def __init__(self, hass: HomeAssistant, scenes: SceneIndex) -> None:
        self.hass = hass
        self.scenes = scenes
        self.lamps: dict[str, Lamp] = {}
        # serialize_connects is off: the Connector's single lock would let a lamp that is switched off hold up the
        # reconnect of every other lamp. Neither bleak nor bleak-retry-connector serializes connects, and BlueZ rejects
        # a second LE connect on one adapter with org.bluez.Error.InProgress, so `connect_lock` serializes them per
        # adapter or proxy instead.
        self.connect_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.pool = LampPool(Connector(connect=self._connect, serialize_connects=False))

    def connect_lock(self, device: BLEDevice) -> asyncio.Lock:
        """The lock for the adapter or proxy that makes the connect: the scanner source the BLE device came from."""
        return self.connect_locks[device.details["source"]]

    async def _connect(self, target: Any) -> Client:
        """The Connector's connect function: the lamp registered under this address establishes its link."""
        return await self.lamps[target].establish()


class Lamp:
    """One lamp: its connection, its last known state, and the zone and speed values the selects show."""

    def __init__(self, hub: Hub, address: str, name: str) -> None:
        self.hub = hub
        self.address = address
        self.name = name
        self.available = False
        self.light: LightView = INITIAL_LIGHT
        self.zone: ZoneState | None = None  # the lamp cannot report zones: this is the last value sent
        self.speed: SpeedLevel = SpeedLevel.MEDIUM
        self._client: Client | None = None
        self._closing = False
        self._reconnect: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()  # set by an advertisement, so a backoff sleep ends early
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[Callable[[], None]] = []

    # Entities subscribe here; every change of state calls each listener.

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def set_light(self, light: LightView) -> None:
        self.light = light
        self._notify()

    def set_zone(self, zone: ZoneState | None) -> None:
        self.zone = zone
        self._notify()

    def set_speed(self, speed: SpeedLevel) -> None:
        self.speed = speed
        self._notify()

    def _set_available(self, available: bool) -> None:
        if self.available != available:
            self.available = available
            self._notify()

    # Lifecycle

    def start(self) -> None:
        """Begin keeping the lamp connected: poll on an interval, watch advertisements, and connect now."""
        self.hub.lamps[self.address] = self  # first: a callback during registration may reach the hub for this lamp
        self._unsubscribe.append(
            async_track_time_interval(self.hub.hass, self._poll, POLL_INTERVAL),
        )
        self._unsubscribe.append(
            bluetooth.async_register_advertisement_callback(self.hub.hass, self._on_advertisement, self.address),
        )
        self.schedule_reconnect()

    async def close(self) -> None:
        """Stop the timers and reconnects, then disconnect this lamp. Called when Home Assistant stops and when the
        config entry unloads, so a second call finds nothing left to do."""
        self._closing = True
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        if self._reconnect is not None:
            self._reconnect.cancel()
            await asyncio.wait([self._reconnect])
        await self.hub.pool.release(self.address)
        self.hub.lamps.pop(self.address, None)
        self._set_available(False)

    # Connection

    async def establish(self) -> Client:
        """Connect to the lamp: a fresh BLE device lookup, then the bleak-retry-connector link. Each retry inside the
        connect looks the device up again, so it goes through the adapter or proxy that hears the lamp by then."""
        device = self._ble_device()
        if device is None:
            raise NotInRange(f"{self.address} is not in range")
        async with self.hub.connect_lock(device):
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self.name,
                disconnected_callback=self._on_disconnect,
                ble_device_callback=lambda: self._ble_device() or device,
            )

        self._client = client
        return client

    def _ble_device(self) -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(self.hub.hass, self.address, connectable=True)

    @callback
    def _on_disconnect(self, client: Any) -> None:
        """The link dropped. Only the current client counts: an older link closing late is ignored. The pool marks
        the session on this link dead, so the reconnect replaces it, unless a command already has."""
        if self._closing or client is not self._client:
            return
        _LOGGER.debug("%s disconnected", self.address)
        self.hub.pool.link_lost(self.address, ConnectionError(f"{self.name}: the link dropped"))
        self._set_available(False)
        self.schedule_reconnect()

    @callback
    def _on_advertisement(self, info: BluetoothServiceInfoBleak) -> None:
        """Every connectable advertisement from the lamp. While unavailable, it may end a reconnect backoff early."""
        if info.connectable and not self.available:
            self._wake.set()
            self.schedule_reconnect()

    @callback
    def schedule_reconnect(self) -> None:
        """Start the reconnect loop unless it is already running or the lamp is being closed."""
        if self._closing or (self._reconnect is not None and not self._reconnect.done()):
            return
        self._reconnect = self.hub.hass.async_create_background_task(
            self._reconnect_loop(),
            f"govee_h601e reconnect {self.address}",
        )

    async def _reconnect_loop(self) -> None:
        failures = 0
        while not self._closing:
            self._wake.clear()
            try:
                await self.hub.pool.open(self.address, self.name)
            except Exception as exc:  # noqa: BLE001 - a retry loop must outlive any connect failure
                delay = RECONNECT_DELAYS[min(failures, len(RECONNECT_DELAYS) - 1)]
                # One warning per outage; the retries after it are debug, the connect that ends it is info.
                log = _LOGGER.debug if failures else _LOGGER.warning
                log("%s: connect failed (%r); retrying in %s s", self.address, exc, delay)
                failures += 1
                if isinstance(exc, NotInRange):
                    # Nothing heard the lamp, so an advertisement from it may mean it is back: it ends the wait early.
                    self._wake.clear()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._wake.wait(), delay)
                else:
                    # HA still lists the lamp (possibly from a stale advertisement) and the connect failed;
                    # advertisements arrive continually and say nothing new, so the full delay runs.
                    await asyncio.sleep(delay)
                continue
            if failures:
                _LOGGER.info("%s: connected after %d failed attempts", self.address, failures)
            # This task ends with the poll, so a failed poll must be able to start a new reconnect loop.
            self._reconnect = None
            self._set_available(True)
            await self._poll()
            return

    # Commands and state

    async def call[T](self, action: Callable[[Session], Awaitable[T]]) -> T:
        """Run `action` on the lamp's session. Link failures mark the lamp unavailable and reconnect it."""
        try:
            async with self.hub.pool.session(self.address, self.name) as session:
                return await action(session)
        except _LINK_LOST as exc:
            self._link_lost()
            raise HomeAssistantError(f"{self.name}: {exc}") from exc
        except H601EError as exc:
            raise HomeAssistantError(str(exc)) from exc

    def _link_lost(self) -> None:
        self._set_available(False)
        self.schedule_reconnect()

    async def send(self, program: Program, command: WholeLampCommand | None = None) -> None:
        """Run a command program. A whole-lamp command that succeeds also moves the zone select, as the lamp does."""
        await self.call(program)
        if command is not None:
            zone = zone_after(command, self.zone)
            if zone != self.zone:
                self.set_zone(zone)

    async def refresh(self) -> LampState:
        """Read the lamp's power, brightness and mode, and update the light from them."""
        state = await self.call(_read_state)
        self.set_light(light_view_from(state, self.light, self.hub.scenes))
        return state

    async def _poll(self, _now: Any = None) -> None:
        if not self.available or self._closing:
            return
        try:
            await self.refresh()
        except HomeAssistantError as exc:
            _LOGGER.debug("%s poll failed: %s", self.address, exc)
