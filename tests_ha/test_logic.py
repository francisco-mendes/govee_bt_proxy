"""The HA-free decision logic: scene index, speed replay, brightness and kelvin mapping, zone rule."""

from dataclasses import replace

from custom_components.govee_h601e.core.frames import ColorMode, SceneMode
from custom_components.govee_h601e.core.programs import LampState
from custom_components.govee_h601e.core.scenes import bundled_library
from custom_components.govee_h601e.core.values import Kelvin, Percent, Rgb, ZoneState
from custom_components.govee_h601e.logic import (
    LightView,
    build_scene_index,
    ha_brightness,
    kelvin_from_ha,
    light_view_from,
    percent_from_ha,
    speed_replay_scene,
    zone_after,
)

LIBRARY = bundled_library()
INDEX = build_scene_index(LIBRARY)


def test_kelvin_is_clamped_to_the_lamp_range() -> None:
    assert kelvin_from_ha(1000) == Kelvin(2200)
    assert kelvin_from_ha(9000) == Kelvin(6500)
    assert kelvin_from_ha(4000) == Kelvin(4000)


def test_brightness_maps_to_percent_and_a_nonzero_level_stays_nonzero() -> None:
    assert percent_from_ha(0).value == 0
    assert percent_from_ha(1).value == 1
    assert percent_from_ha(255).value == 100
    assert percent_from_ha(128).value == 50


def test_every_library_scene_with_a_sender_is_an_effect() -> None:
    senders = [scene for scene in LIBRARY if scene.has_sender]
    assert len(INDEX.by_name) == len(senders)
    assert set(INDEX.by_name.values()) == set(senders)


def test_duplicate_labels_are_disambiguated_with_category_and_code() -> None:
    first, second = [scene for scene in LIBRARY if scene.has_sender][:2]
    twin_a = replace(first, label="Same")
    twin_b = replace(second, label="Same")
    index = build_scene_index([twin_a, twin_b])
    assert len(index.by_name) == 2
    assert "Same" not in index.by_name
    assert set(index.by_name) == {f"Same ({scene.category}, {scene.code.value:04X})" for scene in (twin_a, twin_b)}


def test_effect_names_collapse_whitespace() -> None:
    scene = next(scene for scene in LIBRARY if scene.has_sender)
    index = build_scene_index([replace(scene, label="Milky\xa0Way  Two")])
    assert list(index.by_name) == ["Milky Way Two"]
    assert "Milky Way" in INDEX.by_name


def test_speed_change_replays_only_a_scene_with_speed_playing_on_a_lit_lamp() -> None:
    speed_scene = next(scene for scene in LIBRARY if scene.has_sender and scene.speed_usable)
    playing = LampState(power=True, brightness=Percent(50), mode=SceneMode(speed_scene.code))
    assert speed_replay_scene(playing, INDEX) == speed_scene
    assert speed_replay_scene(replace(playing, power=False), INDEX) is None
    assert speed_replay_scene(replace(playing, mode=None), INDEX) is None
    assert speed_replay_scene(replace(playing, mode=ColorMode(kelvin=None)), INDEX) is None
    assert speed_replay_scene(replace(playing, mode=ColorMode(kelvin=Kelvin(4000))), INDEX) is None


def test_zone_rule_for_whole_lamp_commands() -> None:
    before = ZoneState(center=True, ring=False)
    assert zone_after("scene", before) == ZoneState(center=True, ring=True)
    assert zone_after("temperature", ZoneState(center=False, ring=True)) == ZoneState(center=True, ring=False)
    assert zone_after("temperature", ZoneState(center=True, ring=True)) == ZoneState(center=True, ring=True)
    assert zone_after("temperature", before) == before
    assert zone_after("temperature", None) is None
    assert zone_after("color", before) == before
    assert zone_after("brightness", before) == before
    assert zone_after("color", None) is None


def test_a_missing_mode_reply_keeps_the_previous_kelvin_and_effect() -> None:
    label = next(iter(INDEX.by_name.values())).label
    temperature = LightView(on=True, brightness=255, rgb=Rgb(1, 2, 3), kelvin=4000, effect=None)
    effect = LightView(on=True, brightness=255, rgb=Rgb(1, 2, 3), kelvin=None, effect=label)

    kept = light_view_from(LampState(False, Percent(50), None), temperature, INDEX)
    assert kept == LightView(on=False, brightness=ha_brightness(Percent(50)), rgb=Rgb(1, 2, 3), kelvin=4000, effect=None)
    assert light_view_from(LampState(True, Percent(50), None), effect, INDEX).effect == label
