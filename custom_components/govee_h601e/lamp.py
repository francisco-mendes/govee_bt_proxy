"""The connection and state of each lamp, shared by its entities.

One Hub per Home Assistant instance holds the LampPool and the connect locks for every lamp. Each config entry owns a
Lamp: it keeps the lamp connected, polls its state, reconnects after a drop, and holds what the entities show.
`Lamp.turn_on`, `turn_off` and `light_zone` are the commands; library errors reach their callers as HomeAssistantError.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import replace
from typing import Any

from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    FAST_LINK,
    HANDSHAKE_TIMEOUT,
    LATE_REPLY_WINDOW,
    MAX_UNANSWERED,
    POLL_INTERVAL,
    RECONNECT_DELAYS,
    REQUEST_TIMEOUT,
)
from .core.connector import Connector
from .core.errors import H601EError, HandshakeError, NoReplyError, NotConfirmedError
from .core.frames import brightness as brightness_frame
from .core.frames import power as power_frame
from .core.looks import (
    DIMMEST,
    FADE_CATCH_UP,
    WRITE_GAP,
    Look,
    Mode,
    confirm_all,
    fade,
    frames_between,
    light_up,
    mode_check,
    mode_frame,
)
from .core.pool import LampPool
from .core.programs import (
    Check,
    LampState,
    Program,
    brightness_check,
    power_check,
    read_state,
    scene_program,
    zone_program,
)
from .core.session import TRANSPORT_ERRORS, Client, Session, SessionTiming
from .core.values import Kelvin, Percent, SpeedLevel, ZoneState
from .logic import (
    INITIAL_LIGHT,
    LightView,
    SceneIndex,
    ha_brightness,
    light_showing,
    light_view_from,
    look_of,
    scene_speed,
    zone_after,
)

_LOGGER = logging.getLogger(__name__)

# Errors that mean the link to the lamp is gone or never came up: the lamp is marked unavailable and reconnected. An
# unanswered request is not among them: over a proxy the reply may only be held up on the way (see `call`).
_LINK_LOST = (HandshakeError, *TRANSPORT_ERRORS)


class Superseded(Exception):
    """A newer command cut this work short: a fade, or reads whose answers no longer matter."""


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
        # reconnect of every other lamp. Connects to one adapter or proxy are not serialized here: bleak-retry-connector
        # retries each one, and Home Assistant's Bluetooth manager allocates the proxy's connection slots.
        # The pool drops a session only on transport errors: an unanswered request leaves the link to the Lamp, which
        # learns of real drops from the Bluetooth stack's disconnect callback.
        timing = SessionTiming(
            handshake_timeout=HANDSHAKE_TIMEOUT,
            request_timeout=REQUEST_TIMEOUT,
            late_reply_window=LATE_REPLY_WINDOW,
        )
        self.pool = LampPool(
            Connector(connect=self._connect, timing=timing, serialize_connects=False),
            link_errors=TRANSPORT_ERRORS,
        )

    async def _connect(self, target: Any) -> Client:
        """The Connector's connect function: the lamp registered under this address establishes its link. A command
        queued on the lamp's pool slot after the lamp closed finds no lamp, and fails as a lost link."""
        lamp = self.lamps.get(target)
        if lamp is None:
            raise ConnectionError(f"{target} is no longer registered")
        return await lamp.establish()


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
        self._set_link_params: Callable[[int, int, int, int], Awaitable[None]] | None = None  # until used on this link
        self._closing = False
        self._reconnect: asyncio.Task[None] | None = None
        self._failures = 0  # failed attempts of the current outage; the backoff steps through RECONNECT_DELAYS
        self._warned = False  # the outage's one warning is out; its later failures are debug
        self._unanswered = 0  # commands in a row the lamp left unanswered on the current link
        self._wake = asyncio.Event()  # set by an advertisement, so a backoff sleep ends early
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[Callable[[], None]] = []
        self._actual = INITIAL_LIGHT  # what was last written or read, never what was only asked for
        self._settled = INITIAL_LIGHT  # what the light shows again when a command fails
        self._served: float | None = None  # when the last step of the fade in progress, or just cut, was due
        self._waiting = 0  # commands that have not reached the lamp yet
        self._yielding: asyncio.Task[Any] | None = None  # work on the lamp that a new command cuts short
        self._commands: set[asyncio.Task[None]] = set()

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
            async_track_time_interval(self.hub.hass, self.poll, POLL_INTERVAL),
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
        for task in self._commands:
            task.cancel()
        if self._commands:
            await asyncio.wait(self._commands)
        if self._yielding is not None:  # a poll: it would hold the lamp until its reads time out
            self._yielding.cancel()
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
        self._client = None  # no current link until this connect has one: a late callback of an older link is ignored
        device = self._ble_device()
        if device is None:
            raise NotInRange(f"{self.address} is not in range")
        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.name,
            disconnected_callback=self._on_disconnect,
            ble_device_callback=lambda: self._ble_device() or device,
        )

        self._client = client
        # Home Assistant puts its own client in place of bleak's; bleak's, and that of older versions, has no such method.
        self._set_link_params = getattr(client, "set_connection_params", None)
        self._unanswered = 0
        return client

    @callback
    def _request_fast_link(self) -> None:
        """Ask once per link for a short connection interval: on a slow one, the steps of a fade arrive in clumps. This
        waits for the first command, because a lamp may ask for a slower interval of its own after connecting. The
        proxy's answer can take seconds, so nothing waits for it, and a refusal only leaves the link as it was."""
        set_params, self._set_link_params = self._set_link_params, None
        if set_params is None:
            return

        async def request() -> None:
            try:
                await set_params(*FAST_LINK)
            except TRANSPORT_ERRORS as exc:
                _LOGGER.debug("%s: fast link refused: %r", self.address, exc)
            else:
                _LOGGER.debug("%s: fast link requested", self.address)

        self.hub.hass.async_create_background_task(request(), f"govee_h601e fast link {self.address}")

    def _ble_device(self) -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(self.hub.hass, self.address, connectable=True)

    @callback
    def _on_disconnect(self, client: Any) -> None:
        """The link dropped. Only the current client counts: an older link closing late is ignored. The pool marks
        the session on this link dead, so the reconnect replaces it, unless a command already has."""
        if self._closing or client is not self._client:
            return
        _LOGGER.debug("%s disconnected", self.address)
        self._client = None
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
        """Connect the lamp and read its state, retrying with a backoff until a read is answered. One outage is one run
        of attempts: the lamp is available only once a read has been answered, and the failure count and the warning
        belong to the whole outage, so a failed read after a connect does not start a new one."""
        while not self._closing:
            self._wake.clear()
            step = "connect"
            try:
                await self.hub.pool.open(self.address, self.name)
                step = "read"
                await self._first_read()
                if self._client is None:  # the link dropped during the read; its callback found this loop running
                    raise ConnectionError(f"{self.name}: the link dropped")
            except Exception as exc:  # noqa: BLE001 - a retry loop must outlive any connect failure
                delay = RECONNECT_DELAYS[min(self._failures, len(RECONNECT_DELAYS) - 1)]
                # One warning per outage, at its first failed connect; every other failure is debug.
                if step == "connect" and not self._warned:
                    self._warned = True
                    _LOGGER.warning("%s: connect failed (%r); retrying in %s s", self.address, exc, delay)
                else:
                    _LOGGER.debug("%s: %s failed (%r); retrying in %s s", self.address, step, exc, delay)
                self._failures += 1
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
            if self._failures:
                _LOGGER.info("%s: connected after %d failed attempts", self.address, self._failures)
            self._failures = 0
            self._warned = False
            # No await from here to the return: a drop cannot slip in between the check above and the lamp being available.
            self._set_available(True)
            return

    async def _first_read(self) -> None:
        """Read the state of a fresh link before the lamp counts as available. A read the link cannot answer fails the
        attempt and gives the link up, so the next attempt connects again; any other error from the read (for example a
        frame the reader does not know) leaves the link usable."""
        try:
            await self.refresh()
        except HomeAssistantError as exc:
            if isinstance(exc.__cause__, NoReplyError):
                await self.hub.pool.release(self.address)
                raise
            if isinstance(exc.__cause__, _LINK_LOST):
                raise
            _LOGGER.debug("%s first read failed: %s", self.address, exc)

    # Commands and state

    async def call[T](self, action: Callable[[Session], Awaitable[T]]) -> T:
        """Run `action` on the lamp's session. Link failures mark the lamp unavailable and reconnect it; an unanswered
        request fails the command and keeps the link (see `_unanswered_request`)."""
        try:
            async with self.hub.pool.session(self.address, self.name) as session:
                result = await action(session)
        except _LINK_LOST as exc:
            self._link_lost()
            raise HomeAssistantError(f"{self.name}: {exc}") from exc
        except NoReplyError as exc:
            await self._unanswered_request(exc)
            raise HomeAssistantError(f"{self.name}: {exc}") from exc
        except H601EError as exc:
            raise HomeAssistantError(str(exc)) from exc
        self._unanswered = 0
        return result

    async def _unanswered_request(self, exc: NoReplyError) -> None:
        """A request went unanswered on a link the Bluetooth stack still reports up. Over a WiFi proxy the reply can be
        held up on the way, so the link and the lamp's availability are kept. Only MAX_UNANSWERED commands in a row
        replace the link, for a link that is dead without the stack having noticed."""
        self._unanswered += 1
        if self._unanswered < MAX_UNANSWERED:
            _LOGGER.debug("%s: %s; keeping the link (%d unanswered in a row)", self.address, exc, self._unanswered)
            return
        _LOGGER.debug("%s: %s; %d unanswered in a row, replacing the link", self.address, exc, self._unanswered)
        await self.hub.pool.release(self.address)
        self._link_lost()

    def _link_lost(self) -> None:
        self._set_available(False)
        self.schedule_reconnect()

    # Commands. `light` is where the newest one takes the lamp: it is set as the command is issued, so the next step of
    # a held button is computed from it. A command goes on when its caller is cancelled, and never waits for work it
    # makes pointless: it cuts short the fade, poll or read-back that holds the lamp.

    async def turn_on(
        self,
        *,
        brightness: Percent | None = None,
        mode: Mode | None = None,
        effect: str | None = None,
        transition: float = 0,
    ) -> None:
        """Light the lamp, playing the effect first if one is named, which rules out a `mode`. What is not given
        stays as the light shows it, which is where a fade in progress was going. With a transition only the brightness
        and mode fade, and this returns once they start to. The light shows the end of the fade throughout."""
        before = self.light
        target = light_showing(Look(brightness or look_of(before).brightness, mode), before)
        program: Program | None = None
        if effect is not None:
            scene = self.hub.scenes.by_name[effect]
            program = scene_program(scene, scene_speed(scene, self.speed))
            target = replace(target, kelvin=None, effect=effect)

        async def action(session: Session, started: Callable[[], None]) -> None:
            if program is not None:
                await self._play(session, program, before)
                self._actual = self._settled = replace(self._actual, on=True, kelvin=None, effect=effect)
                self.zone = zone_after("scene", self.zone)
                if brightness is None:
                    return
            actual, zone = self._actual, self.zone
            was, end = look_of(actual), look_of(target)
            start = was if actual.on else Look(DIMMEST, end.mode)
            fading = transition > 0 and start != end

            checks: list[Check] = [power_check(True)]
            # A lamp that a fade was moving a moment ago is on: spare a slow link the frame.
            frames = [] if fading and actual.on and self._served is not None else [power_frame(True)]
            if fading and not actual.on:
                frames.append(brightness_frame(DIMMEST))  # first, so that the lamp shows its old brightness briefly
            # What the caller named is always sent, even when the light already shows it: the lamp may differ.
            if end.mode is not None and (mode is not None or end.mode != was.mode):
                checks.append(mode_check(end.mode))
                if isinstance(end.mode, Kelvin):
                    zone = zone_after("temperature", zone)
                if not fading or start.mode == end.mode:  # otherwise the fade gets there
                    frames.append(mode_frame(end.mode))
            level = start.brightness if fading else was.brightness  # what the lamp has once `frames` are written
            if brightness is not None or end.brightness != was.brightness or level != was.brightness:
                checks.append(brightness_check(end.brightness))
                if not fading or (actual.on and start.brightness == end.brightness):
                    frames.append(brightness_frame(end.brightness))
            if actual.on:
                await session.send_all(frames, WRITE_GAP)
            else:
                await light_up(session, frames)

            if fading:
                self._actual = light_showing(start, actual)
                self.set_zone(zone)
                started()
                await self._fade(session, start, end, transition)
                self._settled = self._actual
            reached = light_showing(end, self._actual)
            await self._confirm(session, checks, reached, reached, zone)

        await self._run(target, action, droppable=program is None)

    async def turn_off(self, *, transition: float = 0) -> None:
        """Turn the lamp off, dimming it first with a transition. The brightness it had is kept for the next turn-on."""
        target = replace(self.light, on=False)

        async def action(session: Session, started: Callable[[], None]) -> None:
            start = look_of(self._actual)
            if transition > 0 and self._actual.on and start.brightness.value > DIMMEST.value:
                started()
                await self._fade(session, start, Look(DIMMEST, start.mode), transition)
            await session.send(power_frame(False))
            await self._confirm(session, [power_check(False)], replace(self._actual, on=False), target, self.zone)

        await self._run(target, action, droppable=True)

    async def light_zone(self, zone: ZoneState) -> None:
        """Light only this zone, or both. The lamp goes on."""
        target = replace(self.light, on=True)

        async def action(session: Session, _started: Callable[[], None]) -> None:
            await self._play(session, zone_program(zone), target)
            self._actual = self._settled = replace(self._actual, on=True)
            self.zone = zone

        await self._run(target, action, droppable=False)

    async def _play(self, session: Session, program: Program, due: LightView) -> None:
        """Run a program that leaves the lamp on. A fade cut short, a fade to off or a dropped command left the lamp
        elsewhere than the light showed when the program was asked for (`due`), so it goes there first."""
        if frames := frames_between(look_of(self._actual), look_of(due)):
            await light_up(session, [power_frame(True), *frames])
            self._actual = self._settled = light_showing(look_of(due), self._actual)
        self._served = None
        await program(session)

    async def _confirm(
        self, session: Session, checks: Sequence[Check], actual: LightView, settled: LightView, zone: ZoneState | None
    ) -> None:
        """Take up the state that the frames just written lead to, and read it back unless a newer command waits. When
        the lamp reports another state, the one from before counts again. A lost answer says nothing against it."""
        self._served = None
        previous = self._actual, self._settled, self.zone
        self._actual, self._settled, self.zone = actual, settled, zone
        try:
            await self._yield_to_commands(confirm_all(session, checks))
        except NotConfirmedError:
            self._actual, self._settled, self.zone = previous
            raise

    async def _fade(self, session: Session, start: Look, end: Look, duration: float) -> None:
        """Fade until a command waits, then raise Superseded. A fade that takes over from one just cut counts the time
        since that one's last step was due, writing it included, so that a run of short-lived fades keeps moving it."""
        now = asyncio.get_running_loop().time()
        began = now if self._served is None else max(self._served, now - FADE_CATCH_UP)

        def reached(look: Look, due: float) -> None:
            self._actual = light_showing(look, self._actual)
            self._served = due

        self._served = began
        if not await fade(session, start, end, duration, began, reached, lambda: self._waiting > 0):
            self._settled = self._actual
            raise Superseded

    async def _run(
        self,
        target: LightView,
        action: Callable[[Session, Callable[[], None]], Awaitable[None]],
        *,
        droppable: bool,
    ) -> None:
        """Show `target` and run a command in a task of its own. The call returns when the command is done or has called
        its second argument, which it does as a fade starts; an error before that reaches the caller. When the command
        ends and no newer one waits, the light shows `_settled`: the target, or after a failure what was there before.

        A droppable command is skipped when a newer one waits by the time it reaches the lamp, since the newer target
        includes it. No target includes a scene upload or a zone, so those always run."""
        if self._closing:
            raise HomeAssistantError(f"{self.name}: the lamp was closed")
        answered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiting = True

        def answer(error: Exception | None = None) -> None:
            if answered.done():
                return
            if error is None:
                answered.set_result(None)
            else:
                answered.set_exception(error)

        async def on_session(session: Session) -> None:
            nonlocal waiting
            waiting = False
            self._waiting -= 1
            if droppable and self._waiting:
                raise Superseded
            await action(session, answer)

        async def run() -> None:
            error: HomeAssistantError | None = None
            self._waiting += 1
            if self._yielding is not None:
                self._yielding.cancel()
            self._request_fast_link()
            try:
                await self.call(on_session)
            except Superseded:
                pass
            except HomeAssistantError as exc:
                error = exc
                if answered.done():
                    _LOGGER.warning("%s: command failed: %s", self.address, exc)
            except asyncio.CancelledError:
                answer(HomeAssistantError(f"{self.name}: the lamp was closed"))
                raise
            finally:
                if waiting:
                    self._waiting -= 1
            if not self._waiting:
                self.set_light(self._settled)
            answer(error)

        self.set_light(target)
        task = self.hub.hass.async_create_background_task(run(), f"govee_h601e command {self.address}")
        self._commands.add(task)
        task.add_done_callback(self._commands.discard)
        await answered

    async def _yield_to_commands[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Run `work`, on a session this lamp's slot holds, until a command wants the lamp: then raise Superseded."""
        if self._waiting:
            work.close()
            raise Superseded
        task = self._yielding = asyncio.ensure_future(work)
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # we are being cancelled ourselves, not cut short by a command
            raise Superseded from None
        finally:
            self._yielding = None

    # Reading the state

    async def refresh(self, read: Callable[[Session], Awaitable[LampState]] = _read_state) -> None:
        """Read the lamp's power, brightness and mode, and update the light from them, unless a command waits: the light
        already shows where that takes the lamp."""
        state = await self.call(read)
        self._served = None
        reported = light_view_from(state, self._actual, self.hub.scenes)
        if not reported.on and reported.brightness == self._actual.brightness:
            # Off as it was left: after a fade it reports where that ended, not the brightness to come back to.
            self._settled = replace(reported, brightness=self._settled.brightness)
        else:
            self._settled = reported
        self._actual = reported
        if not self._waiting:
            self.set_light(self._settled)

    async def poll(self, _now: Any = None) -> None:
        """Bring the light up to date with the lamp, giving way to commands. A read that fails changes nothing."""
        if not self.available or self._closing or self._commands:
            return
        try:
            await self.refresh(lambda session: self._yield_to_commands(_read_state(session)))
        except Superseded:
            pass
        except HomeAssistantError as exc:
            _LOGGER.debug("%s poll failed: %s", self.address, exc)

    # The brightness to come back to after a fade to off, kept over a restart: the lamp itself only knows the dimmed one.

    @property
    def dimmed(self) -> dict[str, int] | None:
        if self.light.on or self._actual.brightness == self.light.brightness:
            return None
        return {"reported": look_of(self._actual).brightness.value, "brightness": self.light.brightness}

    def restore_dimmed(self, reported: int, brightness: int) -> None:
        """Take up `dimmed` from before a restart, unless the lamp has been read and is no longer in that state."""
        if self.light.on or (self.available and look_of(self.light).brightness.value != reported):
            return
        self._actual = replace(self._actual, brightness=ha_brightness(Percent(reported)))
        self._settled = replace(self._actual, brightness=brightness)
        self.set_light(self._settled)
