"""Scene library: whole-library pins, speed behavior, lookup over a loaded sequence, and load errors as SceneError."""

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401
from golden_data import GOLDEN
from govee_h601e import scenes
from govee_h601e.errors import SceneError
from govee_h601e.protocol import multi_packets
from govee_h601e.scenes import Scene, SceneCode, SceneType, bundled_library, find, parse_library, read_library
from govee_h601e.speed import DiySpeedConfig, PageSpeed, SpeedConfig, apply_speed_diy, apply_speed_rgbic, apply_speed_v5
from govee_h601e.values import SpeedLevel

V5_SPEED_LABELS = {"Wave", "Cherry blossoms", "Fall", "Karst Cave", "Ghost", "Starry Sky", "Mars"}
DIY_SPEED_LABELS = {"Forest", "Stacking", "Refresh", "Day and Night", "Light"}


def _with_speed(scene: Scene, level: SpeedLevel) -> bytes:
    if isinstance(scene.speed, DiySpeedConfig):
        return apply_speed_diy(scene.blob, scene.speed, level)
    assert scene.speed is not None
    apply = apply_speed_rgbic if scene.scene_type is SceneType.RGBIC else apply_speed_v5
    return apply(scene.blob, scene.speed, level)


def _document(effect: dict) -> str:  # type: ignore[type-arg]
    entry = {"sceneName": "Bad", "lightEffects": [effect]}
    return json.dumps({"data": {"categories": [{"categoryName": "x", "scenes": [entry]}]}})


def _effect(**overrides: object) -> dict:  # type: ignore[type-arg]
    base = {"scenceParam": base64.b64encode(b"\x0a\x00").decode(), "sceneCode": 1, "sceneType": 6}
    base.update(overrides)
    return base


class WholeLibrary(unittest.TestCase):
    def test_counts(self) -> None:
        library = bundled_library()
        self.assertEqual(len(library), 76)
        self.assertEqual(len({s.label.lower() for s in library}), 76)

    def test_every_scene_in_the_library_has_a_sender(self) -> None:
        for scene in bundled_library():
            sent = scenes.scene_frames(scene)
            self.assertTrue(all(len(p) == 20 for p in (*sent.packets, sent.select)), scene.label)
            self.assertEqual(sent.select[:3], bytes([0x33, 0x05, 0x04]), scene.label)

    def test_type_five_upload_is_the_command_byte_then_the_blob_without_its_layout_byte(self) -> None:
        forest = find(bundled_library(), "Forest")
        self.assertEqual(scenes.scene_frames(forest).packets, tuple(multi_packets(b"\x58" + forest.blob[1:])))

    def test_type_five_scene_with_an_unknown_layout_is_refused(self) -> None:
        unknown = Scene("Odd", "x", SceneCode(9), SceneType.DIY_BLOB, b"\x51\x00", None)
        with self.assertRaisesRegex(SceneError, "layout 0x51 has no known sender"):
            scenes.scene_frames(unknown)

    def test_speed_capability_is_pinned(self) -> None:
        usable = {s.label for s in bundled_library() if s.speed_usable}
        rgbic = {s.label for s in bundled_library() if s.speed_usable and s.scene_type is SceneType.RGBIC}
        self.assertEqual(usable - rgbic, V5_SPEED_LABELS | DIY_SPEED_LABELS)
        self.assertEqual(len(rgbic), 25)
        # The other four type-5 scenes list speed but give no speed values, so the app offers none either.
        diy = {s.label for s in bundled_library() if s.scene_type is SceneType.DIY_BLOB}
        self.assertEqual(len(diy - DIY_SPEED_LABELS), 4)
        self.assertTrue(all(s.speed is None for s in bundled_library() if s.label in diy - DIY_SPEED_LABELS))

    def test_speed_levels_are_distinct_and_match_recorded_digests(self) -> None:
        for scene in bundled_library():
            if not scene.speed_usable:
                continue
            blobs = [_with_speed(scene, level) for level in SpeedLevel]
            self.assertEqual(len(set(blobs)), 3, scene.label)
            self.assertTrue(all(len(blob) == len(scene.blob) for blob in blobs), scene.label)
            digests = [hashlib.sha256(blob).hexdigest()[:16] for blob in blobs]
            self.assertEqual(digests, GOLDEN["speed_all"][scene.label], scene.label)

    def test_default_level_is_the_library_blob_only_for_some_scenes(self) -> None:
        # Recorded facts about the library data. For most scenes the stored blob equals level 1.
        stored: dict[str, set[int]] = {}
        for scene in bundled_library():
            if scene.speed_usable:
                stored[scene.label] = {int(level) for level in SpeedLevel if _with_speed(scene, level) == scene.blob}
        level_one = {label for label, levels in stored.items() if levels == {1}}
        self.assertEqual(len(level_one), 25)
        self.assertEqual(
            {label for label, levels in stored.items() if levels == {0}},
            {"Mars", "Thanksgiving", "Earth", "Forest", "Day and Night"},
        )
        self.assertEqual({label for label, levels in stored.items() if levels == {2}}, {"Energetic", "Heartbeat"})
        self.assertEqual(
            {label for label, levels in stored.items() if not levels},
            {"Ghost", "Summer", "Jack-o'-lantern", "Stacking", "Refresh"},
        )

    def test_diy_speed_sets_the_speed_byte_of_both_blocks_and_nothing_else(self) -> None:
        # Forest: block bodies start at bytes 4 and 31 of the 63-byte blob; byte 3 of each body is the speed.
        forest = find(bundled_library(), "Forest")
        self.assertEqual((forest.blob[7], forest.blob[34]), (10, 15))
        for level, want in ((SpeedLevel.SLOW, (10, 15)), (SpeedLevel.DEFAULT, (30, 40)), (SpeedLevel.FAST, (40, 70))):
            got = _with_speed(forest, level)
            self.assertEqual((got[7], got[34]), want, level)
            untouched = [i for i in range(len(got)) if i not in (7, 34)]
            self.assertEqual([got[i] for i in untouched], [forest.blob[i] for i in untouched], level)

    def test_diy_speed_is_sent_in_the_command_byte_framing(self) -> None:
        forest = find(bundled_library(), "Forest")
        sent = scenes.scene_frames(forest, SpeedLevel.FAST)
        self.assertEqual(sent.packets, tuple(multi_packets(b"\x58" + _with_speed(forest, SpeedLevel.FAST)[1:])))

    def test_rgbic_speed_touches_exactly_the_configured_bytes(self) -> None:
        # Summer: page 0 sets the in-area move speed (byte 29), page 1 the color speed (byte 48).
        summer = find(bundled_library(), "Summer")
        self.assertEqual(summer.blob[29], 0xF2)
        for level, want in (
            (SpeedLevel.SLOW, (0xC9, 0xED)),
            (SpeedLevel.DEFAULT, (0xF2, 0xED)),
            (SpeedLevel.FAST, (0xFC, 0xF7)),
        ):
            got = _with_speed(summer, level)
            self.assertEqual((got[29], got[48]), want, level)
            untouched = [i for i in range(len(got)) if i not in (29, 48)]
            self.assertEqual([got[i] for i in untouched], [summer.blob[i] for i in untouched], level)


class SpeedRefusals(unittest.TestCase):
    def test_speed_on_scene_without_speed_is_refused(self) -> None:
        with self.assertRaisesRegex(SceneError, "does not support speed"):
            scenes.scene_frames(find(bundled_library(), "Deep sea"), SpeedLevel.FAST)

    def test_speed_on_an_unsupported_framing_is_refused_with_the_type_and_layout(self) -> None:
        odd = Scene("Odd", "x", SceneCode(9), SceneType.DIY_BLOB, b"\x50\x00\x00", SpeedConfig(()))
        with self.assertRaisesRegex(SceneError, "not implemented for sceneType DIY_BLOB with layout 0x50"):
            scenes.scene_frames(odd, SpeedLevel.FAST)

    def test_a_malformed_diy_blob_is_refused_rather_than_patched_out_of_bounds(self) -> None:
        config = DiySpeedConfig(((1, 2), (3, 4), (5, 6)))
        with self.assertRaisesRegex(ValueError, "malformed"):
            apply_speed_diy(b"\x50\x05\x00\x09\x00\x01\x02", config, SpeedLevel.SLOW)

    def test_speed_changes_the_upload_of_a_usable_scene(self) -> None:
        wave = find(bundled_library(), "Wave")
        self.assertNotEqual(scenes.scene_frames(wave, SpeedLevel.FAST), scenes.scene_frames(wave, SpeedLevel.SLOW))


class Lookup(unittest.TestCase):
    def test_find_ignores_case(self) -> None:
        self.assertEqual(find(bundled_library(), "deep SEA").label, "Deep sea")

    def test_unknown_name_suggests_close_matches(self) -> None:
        with self.assertRaisesRegex(SceneError, "closest matches: .*Deep sea"):
            find(bundled_library(), "Deep")

    def test_ambiguous_label_is_refused(self) -> None:
        twin = Scene("Twin", "x", SceneCode(7), SceneType.V5, b"\x0a\x00", None)
        with self.assertRaisesRegex(SceneError, "ambiguous"):
            find((twin, twin), "twin")


class LoadErrors(unittest.TestCase):
    def test_missing_library_file_is_a_scene_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SceneError, "cannot read the scene library"):
                read_library(Path(directory) / "missing.json")

    def test_text_that_is_not_json_is_a_scene_error(self) -> None:
        with self.assertRaisesRegex(SceneError, "malformed"):
            parse_library("{not json")

    def test_wrong_document_shape_is_a_scene_error(self) -> None:
        for text in ('{"data": 5}', "[]", '{"data": {"categories": [{"categoryName": "x"}]}}'):
            with self.subTest(text=text), self.assertRaisesRegex(SceneError, "malformed"):
                parse_library(text)

    def test_speed_value_out_of_byte_range_is_refused_at_load(self) -> None:
        config = json.dumps([{"page": 0, "color": [1, 2, 300]}])
        with self.assertRaisesRegex(SceneError, "malformed"):
            parse_library(_document(_effect(speedInfo={"supSpeed": True, "config": config})))

    def test_speed_config_with_wrong_number_of_levels_is_refused_at_load(self) -> None:
        config = json.dumps([{"page": 0, "moveIn": [1, 2]}])
        with self.assertRaisesRegex(SceneError, "malformed"):
            parse_library(_document(_effect(speedInfo={"supSpeed": True, "config": config})))

    def test_scene_code_out_of_range_is_refused_at_load(self) -> None:
        with self.assertRaisesRegex(SceneError, "malformed"):
            parse_library(_document(_effect(sceneCode=70000)))

    def test_unknown_scene_type_is_refused_at_load(self) -> None:
        with self.assertRaisesRegex(SceneError, "malformed"):
            parse_library(_document(_effect(sceneType=9)))

    def test_non_object_speed_entries_are_ignored(self) -> None:
        config = json.dumps(["text", {"page": 0, "color": [1, 2, 3]}])
        (scene,) = parse_library(_document(_effect(speedInfo={"supSpeed": True, "config": config})))
        assert scene.speed is not None
        self.assertEqual(len(scene.speed.pages), 1)

    def test_empty_blob_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            Scene("x", "y", SceneCode(1), SceneType.V5, b"", None)


class PageSpeedValidation(unittest.TestCase):
    def test_levels_must_be_whole_bytes(self) -> None:
        for bad in ((1, 2, 300), (1, 2, 1.5), (1, 2, True), (1, 2)):
            with self.subTest(levels=bad), self.assertRaises(ValueError):
                PageSpeed(page=0, color=bad, move_in=None, move_all=None, brightness=())  # type: ignore[arg-type]

    def test_page_index_must_be_a_byte(self) -> None:
        with self.assertRaises(ValueError):
            PageSpeed(page=-1, color=None, move_in=None, move_all=None, brightness=())
        with self.assertRaises(ValueError):
            PageSpeed(page=True, color=None, move_in=None, move_all=None, brightness=())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
