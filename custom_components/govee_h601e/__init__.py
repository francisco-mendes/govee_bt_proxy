"""Govee H601E ceiling lamps over Bluetooth, driven by the govee_h601e library (vendored as `core`).

Each config entry is one lamp. All lamps share one Hub, which holds the connection pool and the scene index.
"""

import asyncio
from collections.abc import Callable

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN
from .core.scenes import bundled_library
from .lamp import Hub, Lamp
from .logic import build_scene_index

PLATFORMS = ["light", "select"]
_HUB_LOCK = f"{DOMAIN}_hub_lock"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    address = entry.unique_id
    if address is None:
        raise ConfigEntryNotReady("config entry has no address")
    if bluetooth.async_ble_device_from_address(hass, address, connectable=True) is None:
        raise ConfigEntryNotReady(f"{address} is not in range yet")
    hub = await _hub(hass)
    # No await between obtaining the hub and registering the lamp in it, so an unload cannot close the hub in between.
    lamp = Lamp(hub, address, entry.title)
    entry.runtime_data = lamp
    lamp.start()
    # Home Assistant runs unload callbacks when setup fails too, so a lamp that started is disconnected then as well.
    entry.async_on_unload(lamp.close)

    stop_listener: Callable[[], None] | None = None

    async def _disconnect_on_stop(_event: Event) -> None:
        """Home Assistant does not unload entries when it stops: disconnect the lamp, so no link outlives it."""
        nonlocal stop_listener
        stop_listener = None  # Home Assistant has already removed a once-listener as it fired
        await lamp.close()

    stop_listener = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _disconnect_on_stop)

    def _remove_stop_listener() -> None:
        if stop_listener is not None:
            stop_listener()

    entry.async_on_unload(_remove_stop_listener)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    lamp: Lamp = entry.runtime_data
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False
    await lamp.close()
    hub = lamp.hub
    if not hub.lamps:
        # Removed before the first await below, so a setup that runs meanwhile creates a fresh hub.
        if hass.data.get(DOMAIN) is hub:
            del hass.data[DOMAIN]
        await hub.pool.close()
    return True


async def _hub(hass: HomeAssistant) -> Hub:
    """The shared hub, created on first use. Creating it reads the bundled scene library in an executor, so a lock
    keeps concurrent setups from each creating a hub."""
    async with hass.data.setdefault(_HUB_LOCK, asyncio.Lock()):
        if DOMAIN not in hass.data:
            library = await hass.async_add_executor_job(bundled_library)
            hass.data[DOMAIN] = Hub(hass, build_scene_index(library))
        hub: Hub = hass.data[DOMAIN]
        return hub
