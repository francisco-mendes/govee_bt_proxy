"""Connection lifecycle: reconnects, stale callbacks, backoff, setup races, unload, polling."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.govee_h601e.const import DOMAIN, POLL_INTERVAL
from custom_components.govee_h601e.core import read_state
from custom_components.govee_h601e.core.errors import NoReplyError
from tests.support import ADDRESSES
from tests_ha.conftest import FakeBle, SetUpLamp
from tests_ha.helpers import entity_id, until

ADDRESS = ADDRESSES["L1"]
OTHER = ADDRESSES["L2"]


async def test_drop_reconnects_and_restores_availability(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    connects = ble.connects

    ble.drop(ADDRESS)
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
    await hass.async_block_till_done(wait_background_tasks=True)
    connects = ble.connects

    ble.fire_late(ADDRESS, 0)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.connects == connects
    assert hass.states.get(light).state != "unavailable"


async def test_failed_first_poll_still_ends_available(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """A reconnect whose first poll fails must start another connect, or the lamp stays unavailable."""
    failures = [NoReplyError("no answer")]

    async def flaky_read_state(session: object) -> object:
        if failures:
            raise failures.pop()
        return await read_state(session)  # type: ignore[arg-type]

    with patch("custom_components.govee_h601e.lamp.read_state", new=flaky_read_state):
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
        patch("custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback", side_effect=register),
    ):
        await set_up_lamp("L1")
        ble.visible.discard(ADDRESS)
        lookups = ble.lookups
        ble.drop(ADDRESS)
        await until(lambda: ble.lookups > lookups)
        await asyncio.sleep(0.05)  # the failed attempt reaches its backoff sleep

        ble.visible.add(ADDRESS)
        callbacks[0](MagicMock(spec=BluetoothServiceInfoBleak))  # a new advertisement from the lamp
        await until(lambda: ble.lamps[ADDRESS].connected)

    await hass.async_block_till_done(wait_background_tasks=True)
    assert ble.connects == 2


async def test_advertisement_replayed_during_setup_connects_once(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    """An advertisement that arrives while the lamp is being registered is handled, and the first connect succeeds."""

    def replay(_hass: HomeAssistant, callback: object, _address: str) -> object:
        callback(MagicMock(spec=BluetoothServiceInfoBleak))
        return lambda: None

    with patch("custom_components.govee_h601e.lamp.bluetooth.async_register_advertisement_callback", side_effect=replay):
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

    await hass.async_block_till_done(wait_background_tasks=True)
    await until(lambda: hass.states.get(light).state != "unavailable")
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
        await hass.async_block_till_done(wait_background_tasks=True)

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
    await hass.async_block_till_done(wait_background_tasks=True)

    assert results == [True, True]
    hub = hass.data[DOMAIN]
    assert set(hub.lamps) == {ADDRESS, OTHER}

    assert await hass.config_entries.async_unload(entries[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data[DOMAIN] is hub
    assert ble.lamps[OTHER].connected is True

    assert await hass.config_entries.async_unload(entries[1].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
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
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ble.lamps[ADDRESS].connected is False
    assert DOMAIN not in hass.data
