"""Connection lifecycle: reconnects, stale callbacks, backoff, setup races, unload, polling."""

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.govee_h601e.const import DOMAIN, MAX_UNANSWERED, POLL_INTERVAL
from custom_components.govee_h601e.core.errors import HandshakeError, NoReplyError
from custom_components.govee_h601e.core.programs import read_state
from custom_components.govee_h601e.core.session import Session
from tests.support import ADDRESSES
from tests_ha.conftest import FakeBle, SetUpLamp
from tests_ha.helpers import entity_id, until

ADDRESS = ADDRESSES["L1"]
OTHER = ADDRESSES["L2"]


def advertisement(connectable: bool = True) -> MagicMock:
    """A service info from the lamp, as the stack hands it to advertisement callbacks."""
    return MagicMock(spec=BluetoothServiceInfoBleak, connectable=connectable)


def capture_advertisements(callbacks: list[Callable[..., None]]) -> Callable[..., object]:
    """A stand-in for async_register_advertisement_callback that keeps each callback it is given."""

    def register(_hass: HomeAssistant, callback: Callable[..., None], _address: str) -> object:
        callbacks.append(callback)
        return lambda: None

    return register


async def test_drop_reconnects_and_restores_availability(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    connects = ble.connects

    ble.drop(ADDRESS)
    await until(lambda: ble.lamps[ADDRESS].connected)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.connects == connects + 1
    assert ble.lamps[ADDRESS].connected is True
    assert hass.states.get(light).state != "unavailable"


async def test_late_disconnect_of_an_older_link_causes_no_connect(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A link that is no longer the lamp's current link closing late must not start a reconnect."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    ble.drop(ADDRESS)
    await until(lambda: ble.lamps[ADDRESS].connected)
    await hass.async_block_till_done(wait_background_tasks=True)
    connects = ble.connects

    ble.fire_late(ADDRESS, 0)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.connects == connects
    assert hass.states.get(light).state != "unavailable"


async def test_failed_first_poll_still_ends_available(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A read the link fails right after connecting is retried, and the lamp ends available once a read is answered."""
    failures = [NoReplyError("no answer"), NoReplyError("no answer again")]

    async def flaky_read_state(session: object) -> object:
        if failures:
            raise failures.pop()
        return await read_state(session)  # type: ignore[arg-type]

    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.01,)),
        patch("custom_components.govee_h601e.lamp.read_state", new=flaky_read_state),
    ):
        await set_up_lamp("L1")

    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    assert failures == []
    assert hass.states.get(light).state != "unavailable"


async def test_advertisement_ends_the_backoff_early(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    """While the lamp is out of range, a new advertisement ends the backoff sleep instead of waiting it out."""
    callbacks = []

    def register(_hass: HomeAssistant, callback: object, _address: str) -> object:
        callbacks.append(callback)
        return lambda: None

    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (3600,)),
        patch(
            "custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback", side_effect=register
        ),
    ):
        await set_up_lamp("L1")
        ble.visible.discard(ADDRESS)
        lookups = ble.lookups
        ble.drop(ADDRESS)
        await until(lambda: ble.lookups > lookups)
        await asyncio.sleep(0.05)  # the failed attempt reaches its backoff sleep

        ble.visible.add(ADDRESS)
        callbacks[0](advertisement())  # a new advertisement from the lamp
        await until(lambda: ble.lamps[ADDRESS].connected)

    await hass.async_block_till_done(wait_background_tasks=True)
    assert ble.connects == 2


async def test_advertisement_replayed_during_setup_connects_once(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """An advertisement that arrives while the lamp is being registered is handled, and the first connect succeeds."""

    def replay(_hass: HomeAssistant, callback: object, _address: str) -> object:
        callback(advertisement())
        return lambda: None

    with patch(
        "custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback", side_effect=replay
    ):
        await set_up_lamp("L1")

    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    assert ble.connects == 1
    assert hass.states.get(light).state != "unavailable"


async def test_a_command_that_loses_the_link_fails_then_the_lamp_reconnects(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A write that fails with a transport error is a HomeAssistantError; the lamp goes unavailable and reconnects."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    lamp = ble.lamps[ADDRESS]
    real_write = lamp.write_gatt_char
    failed = []

    async def fail_once(char: object, data: bytes, response: bool = False) -> None:
        if not failed:
            failed.append(data)
            raise OSError("link gone")
        await real_write(char, data, response)

    lamp.write_gatt_char = fail_once  # instance attribute: the link looks the write up on the lamp
    with pytest.raises(HomeAssistantError, match="link gone|write failed|OSError"):
        await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    assert hass.states.get(light).state == "unavailable"

    await until(lambda: hass.states.get(light).state != "unavailable")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ble.connects == 2


async def test_unload_during_backoff_cancels_the_reconnect(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """Unloading while a reconnect sleeps its backoff ends the reconnect without a further connect."""
    with patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (3600,)):
        entry = await set_up_lamp("L1")
        ble.visible.discard(ADDRESS)
        lookups = ble.lookups
        ble.drop(ADDRESS)
        await until(lambda: ble.lookups > lookups)
        await asyncio.sleep(0.05)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert ble.connects == 1
    assert DOMAIN not in hass.data


async def test_out_of_range_lamp_retries_setup(hass: HomeAssistant, ble: FakeBle) -> None:
    ble.visible.discard(ADDRESS)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={CONF_ADDRESS: ADDRESS})
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_concurrent_setups_share_one_hub(hass: HomeAssistant, ble: FakeBle) -> None:
    """Two entries set up at once share one hub; the pool closes only when the last entry unloads."""
    entries = [
        MockConfigEntry(domain=DOMAIN, unique_id=address, data={CONF_ADDRESS: address}, title=address)
        for address in (ADDRESS, OTHER)
    ]
    for entry in entries:
        entry.add_to_hass(hass)

    results = await asyncio.gather(*(hass.config_entries.async_setup(entry.entry_id) for entry in entries))
    await until(lambda: all(ble.lamps[address].connected for address in (ADDRESS, OTHER)))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert results == [True, True]
    hub = hass.data[DOMAIN]
    assert set(hub.lamps) == {ADDRESS, OTHER}

    assert await hass.config_entries.async_unload(entries[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data[DOMAIN] is hub
    assert ble.lamps[OTHER].connected is True

    assert await hass.config_entries.async_unload(entries[1].entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in hass.data
    assert ble.lamps[OTHER].connected is False


async def test_timer_polls_the_lamp_state(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    ble.lamps[ADDRESS].power = True

    async_fire_time_changed(hass, dt_util.utcnow() + POLL_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(light).state == "on"


async def test_unload_releases_the_lamp_and_closes_the_hub(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    entry = await set_up_lamp("L1")
    assert ble.lamps[ADDRESS].connected is True

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert ble.lamps[ADDRESS].connected is False
    assert DOMAIN not in hass.data


async def test_unload_does_not_wait_for_a_poll_the_lamp_leaves_unanswered(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    entry = await set_up_lamp("L1")
    lamp = ble.lamps[ADDRESS]
    lamp.answer_reads = False
    before = len(lamp.frames)
    async_fire_time_changed(hass, dt_util.utcnow() + POLL_INTERVAL)
    await until(lambda: len(lamp.frames) > before)

    async with asyncio.timeout(2):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert lamp.connected is False


async def test_home_assistant_stop_disconnects_the_lamp(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    assert ble.lamps[ADDRESS].connected is True

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.lamps[ADDRESS].connected is False
    assert ble.connects == 1


async def test_one_unanswered_read_in_a_poll_keeps_the_link(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A poll asks again when the lamp leaves a read unanswered, instead of dropping a link that is up."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    ble.lamps[ADDRESS].power = True
    failures = [NoReplyError("no answer")]

    async def flaky_read_state(session: object) -> object:
        if failures:
            raise failures.pop()
        return await read_state(session)  # type: ignore[arg-type]

    with patch("custom_components.govee_h601e.lamp.read_state", new=flaky_read_state):
        async_fire_time_changed(hass, dt_util.utcnow() + POLL_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert failures == []
    assert ble.connects == 1
    assert hass.states.get(light).state == "on"


async def test_unanswered_polls_keep_the_link_until_several_in_a_row(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """Over a proxy a reply can be held up on its way, so a poll the lamp leaves unanswered keeps the link and the lamp
    available. An answered poll starts the count again; only MAX_UNANSWERED unanswered polls in a row replace the
    link, and the lamp then reconnects."""
    entry = await set_up_lamp("L1")
    lamp = entry.runtime_data
    seen: list[bool] = []
    lamp.add_listener(lambda: seen.append(lamp.available))
    start = dt_util.utcnow()
    polls = 0
    unanswered_reads = 0

    async def silent_read_state(session: object) -> object:
        nonlocal unanswered_reads
        if unanswered_reads:
            unanswered_reads -= 1
            raise NoReplyError("no answer")
        return await read_state(session)  # type: ignore[arg-type]

    async def poll(answered: bool) -> None:
        nonlocal polls, unanswered_reads
        polls += 1
        unanswered_reads = 0 if answered else 2  # a poll asks a second time before it gives up
        async_fire_time_changed(hass, start + POLL_INTERVAL * polls)
        await hass.async_block_till_done(wait_background_tasks=True)

    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.01,)),
        patch("custom_components.govee_h601e.lamp.read_state", new=silent_read_state),
    ):
        for _ in range(MAX_UNANSWERED - 1):
            await poll(answered=False)
        await poll(answered=True)
        for _ in range(MAX_UNANSWERED - 1):
            await poll(answered=False)
        assert (ble.connects, False in seen) == (1, False)

        await poll(answered=False)  # the reconnect after it reads with an answer

    assert ble.connects == 2
    assert False in seen
    assert lamp.available



async def test_a_link_known_down_without_a_disconnect_event_is_replaced_once(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """The pool knows the link is down (as after a failed heartbeat write) but the stack reported no disconnect, so the
    next poll replaces the session. Closing the old link then fires its disconnect callback, which must not replace the
    new session a second time."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    hass.data[DOMAIN].pool.link_lost(ADDRESS, OSError("heartbeat write failed"))

    async_fire_time_changed(hass, dt_util.utcnow() + POLL_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.connects == 2
    assert ble.lamps[ADDRESS].connected is True
    assert hass.states.get(light).state != "unavailable"


async def test_an_outage_logs_one_warning_and_its_end_one_info(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.govee_h601e")
    with patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.01,)):
        await set_up_lamp("L1")
        ble.visible.discard(ADDRESS)
        lookups = ble.lookups
        ble.drop(ADDRESS)
        await until(lambda: ble.lookups >= lookups + 3)  # three failed connects
        ble.visible.add(ADDRESS)
        await until(lambda: ble.lamps[ADDRESS].connected)
        await hass.async_block_till_done(wait_background_tasks=True)

    levels = [record.levelno for record in caplog.records if record.name.startswith("custom_components.govee_h601e")]
    assert [level for level in levels if level >= logging.INFO] == [logging.WARNING, logging.INFO]


async def test_advertisements_do_not_cut_a_backoff_after_a_failed_connect(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A lamp that is heard but refuses every connect keeps its backoff: advertisements from it do not retry early."""
    callbacks: list[Callable[..., None]] = []
    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (3600,)),
        patch(
            "custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback",
            side_effect=capture_advertisements(callbacks),
        ),
    ):
        entry = await set_up_lamp("L1")
        with patch(
            "custom_components.govee_h601e.lamp.establish_connection", side_effect=BleakError("connect refused")
        ) as refused:
            ble.drop(ADDRESS)
            await until(lambda: refused.await_count == 1)
            await asyncio.sleep(0.05)  # the failed attempt reaches its backoff sleep

            for _ in range(20):
                callbacks[0](advertisement())
                await asyncio.sleep(0)
            await asyncio.sleep(0.05)

            assert refused.await_count == 1  # no retry: the advertisements did not end the backoff
            assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unconnectable_advertisement_does_not_end_the_backoff(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """An advertisement the lamp cannot be connected through does not end a backoff."""
    callbacks: list[Callable[..., None]] = []
    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (3600,)),
        patch(
            "custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback",
            side_effect=capture_advertisements(callbacks),
        ),
    ):
        entry = await set_up_lamp("L1")
        ble.visible.discard(ADDRESS)
        lookups = ble.lookups
        ble.drop(ADDRESS)
        await until(lambda: ble.lookups > lookups)
        await asyncio.sleep(0.05)  # the failed attempt reaches its backoff sleep

        lookups = ble.lookups
        for _ in range(20):
            callbacks[0](advertisement(connectable=False))
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)

        assert ble.lookups == lookups  # no retry: the backoff held
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_failed_read_and_the_connects_after_it_share_one_warning(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle, caplog: pytest.LogCaptureFixture
) -> None:
    """An outage has one warning, at its first failed connect. A read that fails after a connect belongs to the same
    outage, so a connect that fails after it is only debug."""
    caplog.set_level(logging.INFO, logger="custom_components.govee_h601e")
    reads: list[object] = []

    async def unanswered_first_read(session: object) -> object:
        # The poll asks a second time when a read goes unanswered (_read_state), so both reads of the attempt fail.
        if len(reads) < 2:
            reads.append(session)
            ble.visible.discard(ADDRESS)  # the lamp goes out of range as the read goes unanswered
            raise NoReplyError("no answer")
        return await read_state(session)  # type: ignore[arg-type]

    with patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.01,)):
        entry = await set_up_lamp("L1")
        with patch("custom_components.govee_h601e.lamp.read_state", new=unanswered_first_read):
            ble.visible.discard(ADDRESS)
            lookups = ble.lookups
            ble.drop(ADDRESS)
            await until(lambda: ble.lookups >= lookups + 3)  # three failed connects: the first one warns
            ble.visible.add(ADDRESS)
            await until(lambda: bool(reads))
            lookups = ble.lookups
            await until(lambda: ble.lookups >= lookups + 2)  # a connect after the unanswered read fails too
            ble.visible.add(ADDRESS)
            await until(lambda: entry.runtime_data.available)
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    warnings = [
        record
        for record in caplog.records
        if record.name == "custom_components.govee_h601e.lamp" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1


async def test_a_handshake_the_lamp_does_not_answer_marks_it_unavailable(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A handshake without a reply leaves no link. The command fails, and the lamp goes unavailable and reconnects,
    even though the stack reports no disconnect for the link."""

    async def silent_establish(client_class: Any, device: Any, name: str, **kwargs: Any) -> object:
        kwargs.pop("disconnected_callback", None)
        return await ble.establish(client_class, device, name, **kwargs)

    real_handshake = Session._handshake
    failed: list[Session] = []

    async def unanswered_once(session: Session) -> bytes:
        if not failed:
            failed.append(session)
            raise HandshakeError("no reply to handshake step 1")
        return await real_handshake(session)

    with (
        patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.01,)),
        patch("custom_components.govee_h601e.lamp.establish_connection", side_effect=silent_establish),
    ):
        entry = await set_up_lamp("L1")
        lamp = entry.runtime_data
        light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
        seen: list[bool] = []
        lamp.add_listener(lambda: seen.append(lamp.available))
        lamp.hub.pool.link_lost(ADDRESS, OSError("link gone"))  # the next command must open a new session
        with patch.object(Session, "_handshake", unanswered_once):
            with pytest.raises(HomeAssistantError):
                await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
            await until(lambda: lamp.available)
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert failed
    assert False in seen


async def test_a_command_after_unload_fails_as_a_lost_link(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A command that reaches a lamp already unloaded raises HomeAssistantError and connects nothing."""
    entry = await set_up_lamp("L1")
    lamp = entry.runtime_data
    await set_up_lamp("L2")  # keeps the hub, and its pool, alive after the first lamp unloads
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    connects = ble.connects

    with pytest.raises(HomeAssistantError):
        await lamp.refresh()
    assert ble.connects == connects


async def test_a_setup_that_fails_after_the_lamp_starts_disconnects_it(hass: HomeAssistant, ble: FakeBle) -> None:
    """When setup fails after the lamp started, Home Assistant runs the unload callbacks, and the lamp disconnects."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={CONF_ADDRESS: ADDRESS})
    entry.add_to_hass(hass)

    failing = AsyncMock(side_effect=RuntimeError("a platform broke"))
    with patch.object(hass.config_entries, "async_forward_entry_setups", new=failing):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert failing.await_count == 1
    assert all(not link.up for link in ble.links[ADDRESS])
