"""Config flow: a lamp found by its advertisement, or picked from the lamps in range."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_IGNORE, SOURCE_USER
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.govee_h601e.const import DOMAIN
from tests.support import ADDRESSES

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

LAMP = SimpleNamespace(address=ADDRESSES["L1"], name="GVH601E-1A2B")
OTHER = SimpleNamespace(address=ADDRESSES["L2"], name="GVH601E-3C4D")
NOT_A_LAMP = SimpleNamespace(address="AA:00:00:00:00:99", name="SomeSensor")


async def test_bluetooth_discovery_confirms_and_creates_the_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=LAMP)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "GVH601E-1A2B"
    assert result["data"] == {CONF_ADDRESS: LAMP.address}


async def test_discovery_of_a_configured_lamp_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=LAMP.address, data={CONF_ADDRESS: LAMP.address}).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=LAMP)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_step_lists_only_unconfigured_lamps_in_range(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=OTHER.address, data={CONF_ADDRESS: OTHER.address}).add_to_hass(hass)

    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[LAMP, OTHER, NOT_A_LAMP],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ADDRESS: LAMP.address})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_ADDRESS: LAMP.address}


async def test_user_step_aborts_when_no_lamp_is_in_range(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[NOT_A_LAMP],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_step_aborts_when_the_chosen_lamp_has_left(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[LAMP],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[],
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ADDRESS: LAMP.address})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "lamp_not_found"


async def test_lamp_set_up_after_the_form_was_shown_aborts_as_already_configured(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[LAMP],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        MockConfigEntry(domain=DOMAIN, unique_id=LAMP.address, data={CONF_ADDRESS: LAMP.address}).add_to_hass(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ADDRESS: LAMP.address})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_step_claims_a_lamp_with_a_pending_discovery_flow(hass: HomeAssistant) -> None:
    """The advertisement opened a discovery flow that is waiting for confirmation. Picking the lamp in the user step
    creates the entry, and the waiting discovery flow goes away."""
    discovery = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=LAMP)
    assert discovery["step_id"] == "bluetooth_confirm"

    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[LAMP],
    ):
        user = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(user["flow_id"], {CONF_ADDRESS: LAMP.address})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_ADDRESS: LAMP.address}
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_an_ignored_entry_does_not_hide_its_lamp_from_the_user_step(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, source=SOURCE_IGNORE, unique_id=LAMP.address, data={}).add_to_hass(hass)

    with patch(
        "custom_components.govee_h601e.config_flow.bluetooth.async_discovered_service_info",
        return_value=[LAMP],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
