"""Helpers shared by the HA tests."""

import asyncio
from collections.abc import Callable, Sequence

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.govee_h601e.const import DOMAIN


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
