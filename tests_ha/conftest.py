"""Shared fixtures: custom integrations enabled, fake lamps behind the Bluetooth connect path, no real BLE."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from bleak.exc import BleakError
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.govee_h601e.const import DOMAIN
from tests.support import ADDRESSES, FakeLamp
from tests_ha.helpers import until


@pytest.fixture(autouse=True)
def _enable_custom(enable_custom_integrations: None) -> None:
    """Load custom_components/ for every test."""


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


@pytest.fixture
def ble(hass: HomeAssistant) -> Iterator[FakeBle]:
    fake = FakeBle()

    def ble_device(_hass: HomeAssistant, address: str, connectable: bool = True) -> SimpleNamespace | None:
        return fake.device(address)

    with (
        patch("custom_components.govee_h601e.lamp.bluetooth.async_ble_device_from_address", side_effect=ble_device),
        patch("custom_components.govee_h601e.lamp.establish_connection", side_effect=fake.establish),
    ):
        yield fake


SetUpLamp = Callable[[str], Awaitable[MockConfigEntry]]


@pytest.fixture
async def set_up_lamp(hass: HomeAssistant, ble: FakeBle) -> AsyncIterator[SetUpLamp]:
    """Sets up a config entry for the test lamp with that label ("L1".."L4") and waits for its first connect."""

    async def set_up(label: str) -> MockConfigEntry:
        address = ADDRESSES[label]
        entry = MockConfigEntry(domain=DOMAIN, unique_id=address, data={CONF_ADDRESS: address}, title=f"GVH601E {label}")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await until(lambda: entry.runtime_data.available)  # fails after a bounded wait if the lamp cannot connect
        await hass.async_block_till_done(wait_background_tasks=True)
        return entry

    yield set_up
