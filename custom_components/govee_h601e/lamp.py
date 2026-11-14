"""The connection and state of each lamp, shared by its entities.

One Hub per Home Assistant instance holds the LampPool (and so the Connector's connect lock) for every lamp. Each
config entry owns a Lamp: it keeps the lamp connected, polls its state, reconnects after a drop, and holds what the
entities show. Commands go through `Lamp.send`, which runs a library program on the lamp's session and turns
library errors into HomeAssistantError.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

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


class Hub:
    """What all lamps share: the pool, the scene index, and the lamps by address."""

    def __init__(self, hass: HomeAssistant, scenes: SceneIndex) -> None:
        self.hass = hass
        self.scenes = scenes
        self.lamps: dict[str, Lamp] = {}
        self.pool = LampPool(Connector(connect=self._connect))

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
        self._dropped: Client | None = None  # the client whose link dropped last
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
        """Stop the timers and reconnects, then disconnect this lamp. Called when its config entry unloads."""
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
        """Connect to the lamp: a fresh BLE device lookup, then the bleak-retry-connector link."""
        device = bluetooth.async_ble_device_from_address(self.hub.hass, self.address, connectable=True)
        if device is None:
            raise ConnectionError(f"{self.address} is not in range")
        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.name,
            disconnected_callback=self._on_disconnect,
        )
        self._client = client
        return client

    @callback
    def _on_disconnect(self, client: Any) -> None:
        """The link dropped. Only the current client counts: an older link closing late is ignored."""
        if self._closing or client is not self._client:
            return
        _LOGGER.debug("%s disconnected", self.address)
        self._dropped = client
        self._set_available(False)
        self.schedule_reconnect()

    @callback
    def _on_advertisement(self, _info: BluetoothServiceInfoBleak) -> None:
        """Every advertisement from the lamp: while it is unavailable, it ends a reconnect backoff early."""
        if not self.available:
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
        attempt = 0
        while not self._closing:
            self._wake.clear()
            try:
                if self._client is not None and self._client is self._dropped:
                    await self.hub.pool.reopen(self.address, self.name)
                else:
                    await self.hub.pool.open(self.address, self.name)
            except Exception as exc:  # noqa: BLE001 - a retry loop must outlive any connect failure
                delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
                _LOGGER.debug("%s connect failed (%s); retry in %s s", self.address, exc, delay)
                attempt += 1
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)
                continue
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
        state = await self.call(read_state)
        self.set_light(light_view_from(state, self.light, self.hub.scenes))
        return state

    async def _poll(self, _now: Any = None) -> None:
        if not self.available or self._closing:
            return
        try:
            await self.refresh()
        except HomeAssistantError as exc:
            _LOGGER.debug("%s poll failed: %s", self.address, exc)
