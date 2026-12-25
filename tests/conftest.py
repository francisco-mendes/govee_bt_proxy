"""Shared fixtures: fake lamps behind the Bluetooth connect path. Nothing reaches real Bluetooth."""

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.govee_h601e.const import DOMAIN
from tests.support import ADDRESSES, FakeBle, until


@pytest.fixture
def ble(hass: HomeAssistant, enable_custom_integrations: None) -> Iterator[FakeBle]:
    """The Bluetooth stack as fake lamps, with short waits: the pauses and timeouts are not what these tests check."""
    fake = FakeBle()

    def ble_device(_hass: HomeAssistant, address: str, connectable: bool = True) -> SimpleNamespace | None:
        return fake.device(address)

    with (
        patch("custom_components.govee_h601e.lamp.bluetooth.async_ble_device_from_address", side_effect=ble_device),
        patch("custom_components.govee_h601e.lamp.establish_connection", side_effect=fake.establish),
        patch.multiple("custom_components.govee_h601e.lamp", REQUEST_TIMEOUT=1.5, LATE_REPLY_WINDOW=0.5),
        patch.multiple(
            "custom_components.govee_h601e.core.programs",
            POWER_SETTLE=0.05,
            BASELINE_SETTLE=0.05,
            UPLOAD_GAP=0.01,
            SELECT_SETTLE=0.05,
            FRAME_GAP=0.03,
        ),
        patch("custom_components.govee_h601e.core.looks.FRAME_GAP", 0.03),
    ):
        yield fake


SetUpLamp = Callable[[str], Awaitable[MockConfigEntry]]


@pytest.fixture
def set_up_lamp(hass: HomeAssistant, ble: FakeBle) -> SetUpLamp:
    """Sets up a config entry for the test lamp with that label ("L1" or "L2") and waits for its first connect."""

    async def set_up(label: str) -> MockConfigEntry:
        address = ADDRESSES[label]
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id=address, data={CONF_ADDRESS: address}, title=f"GVH601E {label}"
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await until(lambda: entry.runtime_data.available)  # fails after a bounded wait if the lamp cannot connect
        await hass.async_block_till_done(wait_background_tasks=True)
        return entry

    return set_up
