"""Fades, and commands that meet or do not wait: driven through Home Assistant services against a fake lamp."""

import asyncio
import time
from unittest.mock import patch

import pytest
from bleak.exc import BleakError
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.govee_h601e.const import DOMAIN
from custom_components.govee_h601e.core.frames import Command, SubMode, brightness, color, power, temperature
from custom_components.govee_h601e.core.scenes import bundled_library, scene_frames
from custom_components.govee_h601e.core.values import Kelvin, Percent, Rgb, SpeedLevel
from custom_components.govee_h601e.logic import build_scene_index, ha_brightness
from tests.support import ADDRESSES, FakeLamp
from tests_ha.conftest import FakeBle, SetUpLamp
from tests_ha.helpers import contains_run, entity_id, until

ADDRESS = ADDRESSES["L1"]
BLUE = Rgb(0, 0, 255)
SCENE = next(scene for scene in bundled_library() if scene.speed_usable)
EFFECT = next(name for name, scene in build_scene_index(bundled_library()).by_name.items() if scene is SCENE)
SCENE_MODE = bytes((SubMode.SCENE, SCENE.code.value & 0xFF, SCENE.code.value >> 8))


async def light_call(hass: HomeAssistant, service: str, **data: object) -> None:
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    await hass.services.async_call("light", service, {"entity_id": light, **data}, blocking=True)


async def fade_done(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


def written(lamp: FakeLamp, cmd: Command, since: int = 0) -> list[bytes]:
    return [frame for frame in lamp.frames[since:] if frame[0] == 0x33 and frame[1] == cmd]


def levels(lamp: FakeLamp, since: int = 0) -> list[int]:
    return [frame[2] for frame in written(lamp, Command.BRIGHTNESS, since)]


def slow_down(lamp: FakeLamp, write_time: float) -> None:
    fast_write = lamp.write_gatt_char

    async def slow_write(char: str, data: bytes, response: bool = False) -> None:
        await asyncio.sleep(write_time)
        await fast_write(char, data, response)

    lamp.write_gatt_char = slow_write


async def select_call(hass: HomeAssistant, key: str, option: str) -> None:
    select = entity_id(hass, Platform.SELECT, ADDRESS, key)
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": option}, blocking=True)


def shown(hass: HomeAssistant) -> tuple[str, int | None, str | None, tuple[int, int, int] | None]:
    """What the light shows: state, brightness, effect, color."""
    state = hass.states.get(entity_id(hass, Platform.LIGHT, ADDRESS, "light"))
    return state.state, *(state.attributes.get(name) for name in ("brightness", "effect", "rgb_color"))


def zone_shown(hass: HomeAssistant) -> str:
    return hass.states.get(entity_id(hass, Platform.SELECT, ADDRESS, "zone")).state


@pytest.fixture
async def lamp(hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle) -> FakeLamp:
    """L1, on, red, at 80 %."""
    await set_up_lamp("L1")
    await light_call(hass, "turn_on", rgb_color=[255, 0, 0], brightness=204)
    return ble.lamps[ADDRESS]


async def test_brightness_fades_in_steps_and_the_call_returns_at_the_start(hass: HomeAssistant, lamp: FakeLamp) -> None:
    before = len(lamp.frames)
    began = time.monotonic()
    await light_call(hass, "turn_on", brightness=51, transition=1)
    assert time.monotonic() - began < 0.5
    state = hass.states.get(entity_id(hass, Platform.LIGHT, ADDRESS, "light"))
    assert state.attributes["brightness"] == 51

    await fade_done(hass)
    assert 0.9 < time.monotonic() - began < 2
    steps = levels(lamp, before)
    assert len(steps) > 8
    assert steps == sorted(steps, reverse=True)
    assert steps[0] > 70
    assert lamp.brightness == 20


async def test_color_fades_through_the_colors_between(hass: HomeAssistant, lamp: FakeLamp) -> None:
    before = len(lamp.frames)
    await light_call(hass, "turn_on", rgb_color=[0, 0, 255], transition=0.5)
    await fade_done(hass)
    sent = written(lamp, Command.MODE, before)
    assert sent[-1] == color(BLUE)
    assert any(0 < frame[4] < 255 and 0 < frame[6] < 255 for frame in sent)


async def test_fade_from_a_color_ends_in_the_exact_white(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", color_temp_kelvin=4000, transition=0.3)
    await fade_done(hass)
    assert written(lamp, Command.MODE)[-1] == temperature(Kelvin(4000))


async def test_fade_to_off_and_back_on_at_the_old_brightness(
    hass: HomeAssistant, lamp: FakeLamp, set_up_lamp: SetUpLamp
) -> None:
    await light_call(hass, "turn_off", transition=0.3)
    assert lamp.power is True
    await fade_done(hass)
    assert (lamp.power, lamp.brightness) == (False, 1)

    await hass.data[DOMAIN].lamps[ADDRESS].refresh()  # a poll reads 1 %, which must not replace the old brightness
    await light_call(hass, "turn_on")
    assert (lamp.power, lamp.brightness) == (True, 80)


async def test_zone_select_after_a_fade_to_off_restores_the_brightness(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_off", transition=0.2)
    await fade_done(hass)
    zone = entity_id(hass, Platform.SELECT, ADDRESS, "zone")
    await hass.services.async_call("select", "select_option", {"entity_id": zone, "option": "center"}, blocking=True)
    assert (lamp.power, lamp.brightness) == (True, 80)


async def test_fade_from_off_starts_dim(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_off")
    before = len(lamp.frames)
    await light_call(hass, "turn_on", brightness=255, transition=0.5)
    await fade_done(hass)
    assert lamp.frames[before : before + 2] == [power(True), brightness(Percent(1))]
    steps = levels(lamp, before)
    assert steps == sorted(steps)
    assert steps[-1] == 100


async def test_a_new_command_cuts_a_fade_and_keeps_its_other_target(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", rgb_color=[0, 0, 255], transition=30)
    await asyncio.sleep(0.2)
    began = time.monotonic()
    await light_call(hass, "turn_on", brightness=128)
    assert time.monotonic() - began < 1
    await fade_done(hass)
    assert written(lamp, Command.MODE)[-1] == color(BLUE)
    assert lamp.brightness == 50


async def test_turning_on_during_a_fade_to_off_goes_on_from_where_the_lamp_is(
    hass: HomeAssistant, lamp: FakeLamp
) -> None:
    await light_call(hass, "turn_off", transition=1)
    await asyncio.sleep(0.5)
    before = len(lamp.frames)
    reached = lamp.brightness
    assert 1 < reached < 80
    await light_call(hass, "turn_on", transition=0.3)
    await fade_done(hass)
    assert min(levels(lamp, before)) >= reached
    assert (lamp.power, lamp.brightness) == (True, 80)
    assert power(False) not in lamp.frames[before:]


async def test_turn_off_cuts_a_fade(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", brightness=10, transition=30)
    await asyncio.sleep(0.1)
    await light_call(hass, "turn_off")
    await fade_done(hass)
    assert lamp.power is False
    assert hass.states.get(entity_id(hass, Platform.LIGHT, ADDRESS, "light")).state == "off"


async def test_speed_select_during_a_fade_neither_waits_nor_cuts_it(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", brightness=51, transition=1)
    speed = entity_id(hass, Platform.SELECT, ADDRESS, "speed")
    began = time.monotonic()
    await hass.services.async_call("select", "select_option", {"entity_id": speed, "option": "fast"}, blocking=True)
    assert time.monotonic() - began < 0.3
    assert lamp.brightness > 20
    await fade_done(hass)
    assert lamp.brightness == 20


async def test_effect_with_transition_fades_only_the_brightness(hass: HomeAssistant, lamp: FakeLamp) -> None:
    scene = bundled_library()[0]
    await light_call(hass, "turn_on", effect=scene.label, brightness=51, transition=0.3)
    await fade_done(hass)
    assert lamp.mode[0] == 0x04  # still the scene
    assert lamp.brightness == 20


async def test_unload_ends_a_fade(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", brightness=10, transition=600)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    async with asyncio.timeout(2):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert lamp.connected is False


async def test_a_link_lost_during_a_fade_reconnects(hass: HomeAssistant, lamp: FakeLamp, ble: FakeBle) -> None:
    await light_call(hass, "turn_on", brightness=10, transition=30)
    connects = ble.connects
    ble.drop(ADDRESS)
    await until(lambda: ble.connects == connects + 1)
    await fade_done(hass)
    state = hass.states.get(entity_id(hass, Platform.LIGHT, ADDRESS, "light"))
    assert state.state == "on"
    assert state.attributes["brightness"] == round(lamp.brightness * 2.55)  # what the lamp reports, not the fade's end


async def test_a_transition_that_cannot_start_fails_the_call(hass: HomeAssistant, lamp: FakeLamp) -> None:
    with patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.05,)):
        lamp.fail_writes = True
        with pytest.raises(HomeAssistantError):
            await light_call(hass, "turn_on", brightness=10, transition=1)
        lamp.fail_writes = False
        await until(lambda: hass.data[DOMAIN].lamps[ADDRESS].available)
    await fade_done(hass)


async def test_one_call_writes_all_frames_before_any_read(hass: HomeAssistant, lamp: FakeLamp) -> None:
    before = len(lamp.writes)
    await light_call(hass, "turn_on", rgb_color=[0, 0, 255], brightness=128)
    sent = lamp.writes[before:]
    assert [frame for _, frame in sent[:3]] == [power(True), color(BLUE), brightness(Percent(50))]
    assert sent[2][0] - sent[0][0] < 0.1


async def test_commands_do_not_wait_for_a_read_back(hass: HomeAssistant, lamp: FakeLamp) -> None:
    """Replies held up for a second, as over a proxy: a burst of commands still reaches the lamp at once, in order."""
    lamp.echo_delay = 1.0
    before = len(lamp.writes)
    calls = []
    for level in (26, 77, 128, 179, 230):
        calls.append(asyncio.create_task(light_call(hass, "turn_on", brightness=level)))
        await asyncio.sleep(0.01)
    await asyncio.gather(*calls)
    changes = [(at, frame[2]) for at, frame in lamp.writes[before:] if frame[:2] == bytes((0x33, Command.BRIGHTNESS))]
    sent = [level for _, level in changes]
    assert sent == sorted(sent)  # steps may be skipped, never reordered
    assert sent[-1] == 90
    assert changes[-1][0] - lamp.writes[before][0] < 0.5


@pytest.mark.parametrize("restart", [False, True], ids=["parallel", "restart"])
@pytest.mark.parametrize("transition", [0, 0.2, 0.3])
@pytest.mark.parametrize("write_time", [0.0, 0.06, 0.15])
async def test_a_held_button_dims_while_it_is_held(
    hass: HomeAssistant, lamp: FakeLamp, write_time: float, transition: float, restart: bool
) -> None:
    """Steps every 100 ms, each computed from the state shown, over a link that is slower than that. In restart mode the
    automation cancels its previous call. The lamp must follow during the hold and end where the steps add up to."""
    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    slow_down(lamp, write_time)
    before = len(lamp.frames)
    calls: list[asyncio.Task[None]] = []
    for _ in range(20):
        if restart and calls:
            calls[-1].cancel()
        level = hass.states.get(light).attributes["brightness"] - 8
        calls.append(asyncio.create_task(light_call(hass, "turn_on", brightness=level, transition=transition)))
        await asyncio.sleep(0.1)
    held = levels(lamp, before)
    await asyncio.gather(*calls, return_exceptions=True)
    await fade_done(hass)

    assert len(held) >= 4
    assert held == sorted(held, reverse=True)
    assert held[-1] < 50  # from 80, most of the way to the end
    shown = hass.states.get(light).attributes["brightness"]
    assert lamp.brightness == round(shown / 2.55)
    assert lamp.brightness < 25


async def test_a_command_does_not_wait_for_a_poll(hass: HomeAssistant, lamp: FakeLamp) -> None:
    lamp.answer_reads = False
    poll = asyncio.create_task(hass.data[DOMAIN].lamps[ADDRESS].poll())
    await asyncio.sleep(0.05)
    lamp.answer_reads = True
    before = len(lamp.writes)
    began = asyncio.get_running_loop().time()
    await light_call(hass, "turn_on", brightness=128)
    assert lamp.writes[before][0] - began < 0.1
    await poll


async def test_a_command_the_lamp_does_not_take_fails_and_is_undone(hass: HomeAssistant, lamp: FakeLamp) -> None:
    lamp.ignore_commands = frozenset({Command.BRIGHTNESS})
    with pytest.raises(HomeAssistantError):
        await light_call(hass, "turn_on", brightness=51)
    state = hass.states.get(entity_id(hass, Platform.LIGHT, ADDRESS, "light"))
    assert state.attributes["brightness"] == 204


async def test_the_brightness_from_before_a_fade_to_off_survives_a_restart(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    light = (
        er.async_get(hass)
        .async_get_or_create(Platform.LIGHT, DOMAIN, f"{ADDRESS}_light", suggested_object_id="gvh601e_l1")
        .entity_id
    )
    mock_restore_cache_with_extra_data(
        hass, ((State(light, "off"), {"dimmed": {"reported": 1, "brightness": 204}}),)
    )
    ble.lamps[ADDRESS].brightness = 1
    await set_up_lamp("L1")
    await light_call(hass, "turn_on")
    assert ble.lamps[ADDRESS].brightness == 80


async def test_a_fade_looks_even(hass: HomeAssistant, lamp: FakeLamp) -> None:
    """Steps of equal ratio: half way from 80 % to 1 % is about 9 %, not 40 %, and the lowest levels are not skipped."""
    before = len(lamp.frames)
    began = time.monotonic()
    await light_call(hass, "turn_on", brightness_pct=1, transition=1)
    await asyncio.sleep(began + 0.5 - time.monotonic())
    assert 5 <= levels(lamp, before)[-1] <= 15
    await fade_done(hass)
    assert list(dict.fromkeys(levels(lamp, before)))[-4:] == [4, 3, 2, 1]


async def test_a_fast_link_is_requested_once_per_connection(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle
) -> None:
    await set_up_lamp("L1")
    lamp = ble.lamps[ADDRESS]
    assert lamp.link_params == []  # not before the first light command
    await light_call(hass, "turn_on", brightness_pct=50)
    await light_call(hass, "turn_on", brightness_pct=60)
    assert len(lamp.link_params) == 1

    light = entity_id(hass, Platform.LIGHT, ADDRESS, "light")
    ble.drop(ADDRESS)
    async with asyncio.timeout(10):
        while len(ble.links[ADDRESS]) < 2 or hass.states.get(light).state == "unavailable":
            await asyncio.sleep(0.02)
    await light_call(hass, "turn_on", brightness_pct=50)
    assert len(lamp.link_params) == 2


@pytest.mark.parametrize("refused", [False, True], ids=["no answer", "refused"])
async def test_a_command_does_not_depend_on_the_fast_link(
    hass: HomeAssistant, set_up_lamp: SetUpLamp, ble: FakeBle, refused: bool
) -> None:
    lamp = ble.lamps[ADDRESS]

    asked = 0

    async def set_connection_params(*_params: int) -> None:
        nonlocal asked
        asked += 1
        if refused:
            raise BleakError("refused")
        await asyncio.sleep(3600)

    with patch.object(lamp, "set_connection_params", set_connection_params):
        await set_up_lamp("L1")
        async with asyncio.timeout(2):
            await light_call(hass, "turn_on", brightness_pct=50)
    assert asked == 1
    assert lamp.brightness == 50


FIRST = {
    "scene": lambda hass: light_call(hass, "turn_on", effect=EFFECT),
    "scene with brightness": lambda hass: light_call(hass, "turn_on", effect=EFFECT, brightness=128),
    "scene with a fade": lambda hass: light_call(hass, "turn_on", effect=EFFECT, brightness=128, transition=1),
    "zone": lambda hass: select_call(hass, "zone", "center"),
}


@pytest.mark.parametrize("newer", ["off", "blue", "blue at full", "brightness"])
@pytest.mark.parametrize("first", FIRST)
async def test_a_command_during_a_scene_or_zone_command_wins(
    hass: HomeAssistant, lamp: FakeLamp, first: str, newer: str
) -> None:
    before = len(lamp.frames)
    call = asyncio.create_task(FIRST[first](hass))
    await until(lambda: len(lamp.frames) > before)
    data: dict[str, dict[str, object]] = {
        "blue": {"rgb_color": [0, 0, 255]},
        "blue at full": {"rgb_color": [0, 0, 255], "brightness": 255},
        "brightness": {"brightness": 51},
    }
    await light_call(hass, "turn_off" if newer == "off" else "turn_on", **data.get(newer, {}))
    await call
    await fade_done(hass)

    level = {"blue at full": 100, "brightness": 20}.get(newer, 80 if first in ("scene", "zone") else 50)
    effect = EFFECT if first != "zone" else None
    for _ in range(2):  # as the commands left it, and as a poll reads it
        if newer == "off":
            assert lamp.power is False
            assert shown(hass)[0] == "off"
        else:
            assert (lamp.power, lamp.brightness) == (True, level)
            assert shown(hass)[:2] == ("on", ha_brightness(Percent(level)))
        if newer == "brightness" and effect:
            assert lamp.mode == SCENE_MODE
            assert shown(hass)[2] == EFFECT
        elif newer != "off":
            assert lamp.mode[0] == SubMode.COLOR
            assert shown(hass)[2:] == (None, (255, 0, 0) if newer == "brightness" else (0, 0, 255))
        await hass.data[DOMAIN].lamps[ADDRESS].poll()
    assert zone_shown(hass) == ("center" if first == "zone" else "both")


@pytest.mark.parametrize("newer", ["off", "blue", "brightness"])
async def test_a_command_during_the_read_of_a_speed_change_wins(
    hass: HomeAssistant, lamp: FakeLamp, newer: str
) -> None:
    await light_call(hass, "turn_on", effect=EFFECT)
    await fade_done(hass)
    lamp.echo_delay = 0.3
    before = len(lamp.frames)
    speed = asyncio.create_task(select_call(hass, "speed", "fast"))
    await until(lambda: len(lamp.frames) > before)
    if newer == "off":
        await light_call(hass, "turn_off")
    elif newer == "blue":
        await light_call(hass, "turn_on", rgb_color=[0, 0, 255])
    else:
        await light_call(hass, "turn_on", brightness=51)
    await speed
    await fade_done(hass)

    fast = scene_frames(SCENE, SpeedLevel.FAST)
    replayed = contains_run(lamp.frames[before:], [*fast.packets, fast.select])
    if newer == "off":
        assert (lamp.power, shown(hass)[0], replayed) == (False, "off", False)
    elif newer == "blue":
        assert (lamp.mode[0], shown(hass)[2:], replayed) == (SubMode.COLOR, (None, (0, 0, 255)), False)
    else:
        assert (lamp.brightness, lamp.mode, replayed) == (20, SCENE_MODE, True)
        assert shown(hass)[:3] == ("on", 51, EFFECT)
    assert hass.states.get(entity_id(hass, Platform.SELECT, ADDRESS, "speed")).state == "fast"


async def test_turning_off_during_the_replay_of_a_speed_change_wins(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", effect=EFFECT)
    await fade_done(hass)
    before = len(lamp.frames)
    speed = asyncio.create_task(select_call(hass, "speed", "fast"))
    await until(lambda: power(True) in lamp.frames[before:])
    await light_call(hass, "turn_off")
    await speed
    assert (lamp.power, shown(hass)[0]) == (False, "off")


def last_color(lamp: FakeLamp) -> tuple[int, int, int]:
    return tuple(written(lamp, Command.MODE)[-1][4:7])


async def test_a_color_fade_cut_by_a_lost_link_shows_the_color_reached(
    hass: HomeAssistant, lamp: FakeLamp, ble: FakeBle
) -> None:
    await light_call(hass, "turn_on", rgb_color=[0, 0, 255], transition=2)
    await asyncio.sleep(0.4)
    ble.drop(ADDRESS)
    await until(lambda: hass.data[DOMAIN].lamps[ADDRESS].available)
    await fade_done(hass)
    assert last_color(lamp) not in ((255, 0, 0), (0, 0, 255))
    assert shown(hass)[3] == last_color(lamp)


async def test_a_color_fade_cut_by_turning_off_comes_back_as_shown(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", rgb_color=[0, 0, 255], transition=2)
    await asyncio.sleep(0.4)
    await light_call(hass, "turn_off")
    await fade_done(hass)
    await hass.data[DOMAIN].lamps[ADDRESS].poll()
    await light_call(hass, "turn_on")
    assert shown(hass)[3] == last_color(lamp)


async def test_a_color_that_was_never_sent_is_not_shown_after_a_lost_link(hass: HomeAssistant, lamp: FakeLamp) -> None:
    slow_down(lamp, 0.05)
    data: list[dict[str, object]] = [{"brightness": 128}, {"rgb_color": [0, 0, 255]}, {"brightness": 51}]
    with patch("custom_components.govee_h601e.lamp.RECONNECT_DELAYS", (0.05,)):
        calls = [asyncio.create_task(light_call(hass, "turn_on", **step)) for step in data]
        await asyncio.sleep(0.02)
        lamp.fail_writes = True
        await asyncio.gather(*calls, return_exceptions=True)
        lamp.fail_writes = False
        await until(lambda: hass.data[DOMAIN].lamps[ADDRESS].available)
    await fade_done(hass)
    assert last_color(lamp) == (255, 0, 0)
    assert shown(hass)[3] == (255, 0, 0)


@pytest.mark.parametrize("dropped", ["blue", "off"])
@pytest.mark.parametrize("newer", ["scene", "zone"])
async def test_a_cancelled_scene_or_zone_call_still_applies_the_command_it_overtook(
    hass: HomeAssistant, lamp: FakeLamp, newer: str, dropped: str
) -> None:
    slow_down(lamp, 0.1)
    calls = [asyncio.create_task(light_call(hass, "turn_on", brightness=128))]
    await asyncio.sleep(0.02)
    second = light_call(hass, "turn_off") if dropped == "off" else light_call(hass, "turn_on", rgb_color=[0, 0, 255])
    calls.append(asyncio.create_task(second))
    await asyncio.sleep(0.02)
    calls.append(asyncio.create_task(FIRST[newer](hass)))
    await asyncio.sleep(0.2)
    calls[-1].cancel()
    await asyncio.gather(*calls, return_exceptions=True)
    await fade_done(hass)
    assert (lamp.power, lamp.brightness) == (True, 50)
    assert shown(hass)[:3] == ("on", 128, EFFECT if newer == "scene" else None)
    assert last_color(lamp) == shown(hass)[3] or newer == "scene"
    assert lamp.mode[0] == (SubMode.SCENE if newer == "scene" else SubMode.COLOR)
    assert zone_shown(hass) == ("both" if newer == "scene" else "center")


async def test_the_zone_follows_a_temperature_sent_by_the_command_that_overtook_it(
    hass: HomeAssistant, lamp: FakeLamp
) -> None:
    await select_call(hass, "zone", "ring")
    slow_down(lamp, 0.05)
    data: list[dict[str, object]] = [{"brightness": 128}, {"color_temp_kelvin": 4000}, {"brightness": 51}]
    calls = []
    for step in data:
        calls.append(asyncio.create_task(light_call(hass, "turn_on", **step)))
        await asyncio.sleep(0.01)
    await asyncio.gather(*calls)
    assert written(lamp, Command.MODE)[-1] == temperature(Kelvin(4000))
    assert zone_shown(hass) == "center"


async def test_a_failed_command_leaves_what_the_last_written_one_did(hass: HomeAssistant, lamp: FakeLamp) -> None:
    """On, off and on in a burst: the off is overtaken and the last on is not taken, so the first one still holds."""
    before = len(lamp.frames)
    calls = [asyncio.create_task(light_call(hass, "turn_on", brightness=128))]
    await until(lambda: bool(levels(lamp, before)))
    lamp.ignore_commands = frozenset({Command.BRIGHTNESS})
    calls.append(asyncio.create_task(light_call(hass, "turn_off")))
    calls.append(asyncio.create_task(light_call(hass, "turn_on", brightness=51)))
    outcomes = await asyncio.gather(*calls, return_exceptions=True)
    assert [type(outcome) for outcome in outcomes] == [type(None), type(None), HomeAssistantError]
    assert (lamp.power, lamp.brightness) == (True, 50)
    assert shown(hass)[:2] == ("on", 128)


async def test_a_failed_turn_on_keeps_the_brightness_to_come_back_to(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_off", transition=0.2)
    await fade_done(hass)
    lamp.ignore_commands = frozenset({Command.POWER})
    with pytest.raises(HomeAssistantError):
        await light_call(hass, "turn_on", brightness=26)
    lamp.ignore_commands = frozenset()
    lamp.brightness = 1
    assert shown(hass)[0] == "off"
    await hass.data[DOMAIN].lamps[ADDRESS].poll()
    await light_call(hass, "turn_on")
    assert (lamp.power, lamp.brightness) == (True, 80)


@pytest.mark.parametrize("newer", [False, True], ids=["alone", "with a newer command"])
async def test_an_effect_the_lamp_does_not_take_is_undone(hass: HomeAssistant, lamp: FakeLamp, newer: bool) -> None:
    lamp.ignore_commands = frozenset({Command.MODE})
    before = len(lamp.frames)
    call = asyncio.create_task(light_call(hass, "turn_on", effect=EFFECT))
    await until(lambda: len(lamp.frames) > before)
    assert shown(hass)[2] == EFFECT
    if newer:
        await light_call(hass, "turn_on", brightness=51)
    with pytest.raises(HomeAssistantError):
        await call
    assert shown(hass) == ("on", 51 if newer else 204, None, (255, 0, 0))


async def test_a_fade_from_zero_brightness(hass: HomeAssistant, lamp: FakeLamp) -> None:
    lamp.brightness = 0
    await hass.data[DOMAIN].lamps[ADDRESS].poll()
    await light_call(hass, "turn_on", brightness=128, transition=0.3)
    await fade_done(hass)
    assert (lamp.power, lamp.brightness) == (True, 50)
    assert shown(hass)[:2] == ("on", 128)


async def test_a_zone_command_does_not_take_over_a_scene_the_lamp_did_not_take(
    hass: HomeAssistant, lamp: FakeLamp
) -> None:
    lamp.ignore_commands = frozenset({Command.MODE})
    before = len(lamp.frames)
    scene = asyncio.create_task(light_call(hass, "turn_on", effect=EFFECT))
    await until(lambda: len(lamp.frames) > before)
    await select_call(hass, "zone", "center")
    with pytest.raises(HomeAssistantError):
        await scene
    assert shown(hass) == ("on", 204, None, (255, 0, 0))


@pytest.mark.parametrize("newer", ["scene", "zone"])
async def test_a_scene_or_zone_command_does_not_take_over_a_color_lost_with_the_link(
    hass: HomeAssistant, lamp: FakeLamp, newer: str
) -> None:
    """The brightness, blue and scene each fail at their first write; the command queued behind them reconnects."""
    real_write = lamp.write_gatt_char
    failures = 3

    async def write(char: str, data: bytes, response: bool = False) -> None:
        nonlocal failures
        if failures:
            failures -= 1
            await asyncio.sleep(0.05)
            raise OSError("write failed")
        await real_write(char, data, response)

    lamp.write_gatt_char = write
    calls = [
        asyncio.create_task(light_call(hass, "turn_on", brightness=128)),
        asyncio.create_task(light_call(hass, "turn_on", rgb_color=[0, 0, 255])),
        asyncio.create_task(FIRST["scene"](hass)),
        asyncio.create_task(FIRST[newer](hass)),
    ]
    outcomes = await asyncio.gather(*calls, return_exceptions=True)
    assert [outcome is None for outcome in outcomes] == [False, False, False, True]
    await fade_done(hass)
    assert color(BLUE) not in lamp.frames
    assert shown(hass) == ("on", 128, EFFECT if newer == "scene" else None, (255, 0, 0))


async def test_a_failed_command_that_cut_a_fade_shows_the_level_reached(hass: HomeAssistant, lamp: FakeLamp) -> None:
    before = len(lamp.frames)
    await light_call(hass, "turn_on", brightness=10, transition=2)
    await asyncio.sleep(0.5)
    lamp.ignore_commands = frozenset({Command.MODE})
    with pytest.raises(HomeAssistantError):
        await light_call(hass, "turn_on", color_temp_kelvin=4000)
    reached, asked = levels(lamp, before)[-2:]
    assert asked == 4 < reached < 80
    assert shown(hass)[:2] == ("on", ha_brightness(Percent(reached)))


async def test_closing_during_the_read_of_a_speed_change_replays_nothing(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_on", effect=EFFECT)
    await fade_done(hass)
    lamp.answer_reads = False
    before = len(lamp.frames)
    speed = asyncio.create_task(select_call(hass, "speed", "fast"))
    await until(lambda: len(lamp.frames) > before)
    await hass.data[DOMAIN].lamps[ADDRESS].close()
    with pytest.raises(HomeAssistantError):
        await speed
    assert power(True) not in lamp.frames[before:]
    assert lamp.connected is False


async def test_a_lost_read_back_does_not_undo_what_was_written(hass: HomeAssistant, lamp: FakeLamp) -> None:
    """The call fails, but the lamp took the color: the light shows it, and the next command builds on it."""
    lamp.answer_reads = False
    with pytest.raises(HomeAssistantError):
        await light_call(hass, "turn_on", rgb_color=[0, 0, 255])
    lamp.answer_reads = True
    assert shown(hass) == ("on", 204, None, (0, 0, 255))
    await hass.data[DOMAIN].lamps[ADDRESS].poll()
    assert shown(hass) == ("on", 204, None, (0, 0, 255))


async def test_a_lost_read_back_of_a_second_turn_off_keeps_the_brightness(hass: HomeAssistant, lamp: FakeLamp) -> None:
    await light_call(hass, "turn_off", transition=2)
    await asyncio.sleep(0.5)
    lamp.answer_reads = False
    with pytest.raises(HomeAssistantError):
        await light_call(hass, "turn_off")
    lamp.answer_reads = True
    assert shown(hass)[0] == "off"
    await light_call(hass, "turn_on")
    assert lamp.brightness == 80
