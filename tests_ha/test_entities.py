"""The light and the two selects, driven through Home Assistant services against a fake lamp."""

import pytest
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache_with_extra_data

from custom_components.govee_h601e.const import DOMAIN
from custom_components.govee_h601e.core.frames import SubMode
from custom_components.govee_h601e.core.scenes import bundled_library, scene_frames
from custom_components.govee_h601e.core.values import SpeedLevel
from tests.support import ADDRESSES
from tests_ha.conftest import FakeBle, SetUpLamp
from tests_ha.helpers import contains_run, entity_id

ADDRESS = ADDRESSES["L1"]


async def call(hass: HomeAssistant, domain: str, service: str, data: dict[str, object]) -> None:
    await hass.services.async_call(domain, service, data, blocking=True)


async def test_light_turns_on_at_brightness_and_off(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light, "brightness": 128})
    state = hass.states.get(light)
    assert state is not None
    assert state.state == "on"
    assert state.attributes["brightness"] == 128
    assert ble.lamps[ADDRESS].power is True
    assert ble.lamps[ADDRESS].brightness == 50

    await call(hass, "light", "turn_off", {"entity_id": light})
    assert hass.states.get(light).state == "off"
    assert ble.lamps[ADDRESS].power is False


async def test_light_color_temperature_and_rgb(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light, "color_temp_kelvin": 4000})
    state = hass.states.get(light)
    assert state.attributes["color_mode"] == "color_temp"
    assert state.attributes["color_temp_kelvin"] == 4000

    await call(hass, "light", "turn_on", {"entity_id": light, "rgb_color": [255, 0, 0]})
    state = hass.states.get(light)
    assert state.attributes["color_mode"] == "rgb"
    assert tuple(state.attributes["rgb_color"]) == (255, 0, 0)


async def test_rgb_is_not_reported_before_a_color_is_sent(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    """The lamp does not report its color and nothing has set one, so the light shows no RGB value rather than white."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light})
    state = hass.states.get(light)
    assert state.attributes["color_mode"] == "rgb"
    assert state.attributes.get("rgb_color") is None


async def test_rgb_with_brightness_in_one_call(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light, "rgb_color": [0, 0, 255], "brightness": 128})
    state = hass.states.get(light)
    assert state.attributes["color_mode"] == "rgb"
    assert tuple(state.attributes["rgb_color"]) == (0, 0, 255)
    assert state.attributes["brightness"] == 128
    assert ble.lamps[ADDRESS].brightness == 50


async def test_effect_with_brightness_in_one_call(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    scene = next(scene for scene in bundled_library() if scene.has_sender)

    await call(hass, "light", "turn_on", {"entity_id": light, "effect": scene.label, "brightness": 128})
    state = hass.states.get(light)
    assert state.attributes["effect"] == scene.label
    assert state.attributes["brightness"] == 128
    assert ble.lamps[ADDRESS].brightness == 50


async def test_stored_kelvin_is_the_one_the_lamp_will_report(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    """4060 K is sent as the rounded temperature frame; the light keeps that value so the next poll does not jump."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light, "color_temp_kelvin": 4060})
    assert hass.states.get(light).attributes["color_temp_kelvin"] == 4100


async def test_stored_brightness_is_the_one_the_lamp_will_report(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    """100 of 255 is sent as 39 percent, which reads back as 99; the light keeps 99 so the next poll does not jump."""
    entry = await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")

    await call(hass, "light", "turn_on", {"entity_id": light, "brightness": 100})
    assert hass.states.get(light).attributes["brightness"] == 99

    await entry.runtime_data.refresh()
    await hass.async_block_till_done()
    assert hass.states.get(light).attributes["brightness"] == 99


async def test_effect_is_a_library_scene_label(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    scene = next(scene for scene in bundled_library() if scene.has_sender and scene.speed_usable)

    await call(hass, "light", "turn_on", {"entity_id": light, "effect": scene.label})
    state = hass.states.get(light)
    assert state.attributes["effect"] == scene.label
    assert scene.label in state.attributes["effect_list"]


async def test_unknown_effect_is_refused_before_the_lamp_is_touched(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    lamp = ble.lamps[ADDRESS]
    before = len(lamp.frames)

    with pytest.raises(ServiceValidationError):
        await call(hass, "light", "turn_on", {"entity_id": light, "effect": "No Such Scene"})

    assert len(lamp.frames) == before
    assert lamp.power is False
    assert hass.states.get(light).state == "off"


async def test_poll_reads_the_lamp_state(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    entry = await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    ble.lamps[ADDRESS].power = True
    ble.lamps[ADDRESS].brightness = 40

    await entry.runtime_data.refresh()
    await hass.async_block_till_done()

    state = hass.states.get(light)
    assert state.state == "on"
    assert state.attributes["brightness"] == 102


async def test_zone_select_sets_the_zone_it_shows_and_the_light_shows_on(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    zone = entity_id(hass, Platform.SELECT, ADDRESS, "zone")
    assert hass.states.get(zone).state == "unknown"
    assert hass.states.get(light).state == "off"

    await call(hass, "select", "select_option", {"entity_id": zone, "option": "ring"})
    assert hass.states.get(zone).state == "ring"
    assert ble.lamps[ADDRESS].power is True
    assert hass.states.get(light).state == "on"


async def test_temperature_turns_a_ring_only_zone_into_center(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    zone = entity_id(hass, Platform.SELECT, ADDRESS, "zone")
    await call(hass, "select", "select_option", {"entity_id": zone, "option": "ring"})

    await call(hass, "light", "turn_on", {"entity_id": light, "color_temp_kelvin": 4000})

    assert hass.states.get(zone).state == "center"


async def test_scene_lights_both_zones(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    zone = entity_id(hass, Platform.SELECT, ADDRESS, "zone")
    await call(hass, "select", "select_option", {"entity_id": zone, "option": "center"})
    scene = next(scene for scene in bundled_library() if scene.has_sender)

    await call(hass, "light", "turn_on", {"entity_id": light, "effect": scene.label})

    assert hass.states.get(zone).state == "both"


async def test_zone_and_speed_restore_their_last_option(hass: HomeAssistant, set_up_lamp: SetUpLamp) -> None:
    registry = er.async_get(hass)
    zone = registry.async_get_or_create(
        Platform.SELECT, DOMAIN, f"{ADDRESS}_zone", suggested_object_id="gvh601e_l1_zone"
    ).entity_id
    speed = registry.async_get_or_create(
        Platform.SELECT, DOMAIN, f"{ADDRESS}_speed", suggested_object_id="gvh601e_l1_speed"
    ).entity_id
    mock_restore_cache_with_extra_data(
        hass,
        (
            (State(zone, "unavailable"), {"option": "ring"}),
            (State(speed, "unavailable"), {"option": "fast"}),
        ),
    )

    await set_up_lamp("L1")

    assert hass.states.get(zone).state == "ring"
    assert hass.states.get(speed).state == "fast"


async def test_speed_change_with_no_playing_scene_sends_nothing_and_keeps_the_choice(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    speed = entity_id(hass, Platform.SELECT, ADDRESS, "speed")
    assert hass.states.get(speed).state == "medium"
    lamp = ble.lamps[ADDRESS]
    lamp.power = True
    before = len(lamp.frames)

    await call(hass, "select", "select_option", {"entity_id": speed, "option": "fast"})

    assert hass.states.get(speed).state == "fast"
    # Only the three read frames of read_state were sent; no scene frame.
    assert len(lamp.frames) - before == 3


async def test_kept_speed_starts_the_next_effect(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    speed = entity_id(hass, Platform.SELECT, ADDRESS, "speed")
    scene = next(scene for scene in bundled_library() if scene.has_sender and scene.speed_usable)
    lamp = ble.lamps[ADDRESS]
    await call(hass, "select", "select_option", {"entity_id": speed, "option": "fast"})
    before = len(lamp.frames)

    await call(hass, "light", "turn_on", {"entity_id": light, "effect": scene.label})

    fast = scene_frames(scene, SpeedLevel.FAST)
    assert contains_run(lamp.frames[before:], [*fast.packets, fast.select])


async def test_speed_change_on_an_off_lamp_leaves_it_off(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    """The lamp still reports the scene it played before it was turned off; replaying it would turn the lamp on."""
    await set_up_lamp("L1")
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    speed = entity_id(hass, Platform.SELECT, ADDRESS, "speed")
    scene = next(scene for scene in bundled_library() if scene.has_sender and scene.speed_usable)
    lamp = ble.lamps[ADDRESS]
    lamp.mode = bytes((SubMode.SCENE, scene.code.value & 0xFF, scene.code.value >> 8))
    assert lamp.power is False
    before = len(lamp.frames)

    await call(hass, "select", "select_option", {"entity_id": speed, "option": "fast"})

    assert len(lamp.frames) - before == 3
    assert lamp.power is False
    assert hass.states.get(light).state == "off"
    assert hass.states.get(speed).state == "fast"


async def test_speed_change_replays_the_playing_scene(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> None:
    await set_up_lamp("L1")
    speed = entity_id(hass, Platform.SELECT, ADDRESS, "speed")
    scene = next(scene for scene in bundled_library() if scene.has_sender and scene.speed_usable)
    lamp = ble.lamps[ADDRESS]
    lamp.power = True
    lamp.mode = bytes((SubMode.SCENE, scene.code.value & 0xFF, scene.code.value >> 8))
    before = len(lamp.frames)

    await call(hass, "select", "select_option", {"entity_id": speed, "option": "fast"})

    assert hass.states.get(speed).state == "fast"
    fast = scene_frames(scene, SpeedLevel.FAST)
    assert fast.packets != scene_frames(scene, SpeedLevel.MEDIUM).packets
    assert contains_run(lamp.frames[before:], [*fast.packets, fast.select])
