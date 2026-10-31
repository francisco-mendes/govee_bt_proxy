"""Scene library: whole-library resolution, pinned sender and speed sets, speed behaviour, and load-time checks."""

import base64
import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401
from golden_data import GOLDEN
from govee_h601e import scenes
from govee_h601e.errors import SceneError
from govee_h601e.scenes import SceneType, load_library
from govee_h601e.speed import apply_speed
from govee_h601e.values import SpeedLevel

import hashlib

REFUSED_LABELS = {
    "Forest",
    "Christmas Bell B",
    "Stacking",
    "Spin",
    "Refresh",
    "Windmill",
    "Day and Night",
    "Light",
    "Mysterious",
}
SPEED_LABELS = {"Wave", "Cherry blossoms", "Fall", "Karst Cave", "Ghost", "Starry Sky", "Mars"}


def _library_file(directory: str, categories: list[dict]) -> Path:
    path = Path(directory) / "library.json"
    path.write_text(json.dumps({"data": {"categories": categories}}), encoding="utf-8")
    return path


def _entry(name: str, effect: dict) -> dict:
    return {"sceneName": name, "lightEffects": [effect]}


def _effect(**overrides: object) -> dict:
    base = {"scenceParam": base64.b64encode(b"\x0a\x00").decode(), "sceneCode": 1, "sceneType": 6}
    base.update(overrides)
    return base


class WholeLibrary(unittest.TestCase):
    def test_counts(self) -> None:
        library = load_library()
        self.assertEqual(len(library), 76)
        self.assertEqual(len({s.label.lower() for s in library}), 76)

    def test_sendable_and_refused_scenes_are_pinned(self) -> None:
        refused = set()
        for scene in load_library():
            try:
                scenes.scene_frames(scene)
            except SceneError:
                refused.add(scene.label)
        self.assertEqual(refused, REFUSED_LABELS)

    def test_refused_scenes_are_the_type_five_scenes(self) -> None:
        type_five = {s.label for s in load_library() if s.scene_type is SceneType.DIY_BLOB}
        self.assertEqual(type_five, REFUSED_LABELS)

    def test_every_sendable_scene_frames_are_well_formed(self) -> None:
        for scene in load_library():
            if scene.label in REFUSED_LABELS:
                continue
            sent = scenes.scene_frames(scene)
            self.assertTrue(all(len(p) == 20 for p in (*sent.packets, sent.select)), scene.label)
            self.assertEqual(sent.select[:3], bytes([0x33, 0x05, 0x04]), scene.label)

    def test_speed_capability_is_pinned(self) -> None:
        usable = {s.label for s in load_library() if s.speed_usable}
        self.assertEqual(usable, SPEED_LABELS)

    def test_speed_levels_are_distinct_and_match_recorded_digests(self) -> None:
        for scene in load_library():
            if not scene.speed_usable:
                continue
            assert scene.speed is not None
            blobs = [apply_speed(scene.blob, scene.speed, level) for level in SpeedLevel]
            self.assertEqual(len(set(blobs)), 3, scene.label)
            digests = [hashlib.sha256(blob).hexdigest()[:16] for blob in blobs]
            self.assertEqual(digests, GOLDEN["speed_all"][scene.label], scene.label)

    def test_default_level_is_the_library_blob_only_for_some_scenes(self) -> None:
        # Recorded facts about the library data: the stored blob equals level 1 for these, level 0 for Mars.
        default_matches = set()
        for scene in load_library():
            if scene.speed_usable:
                assert scene.speed is not None
                if apply_speed(scene.blob, scene.speed, SpeedLevel.DEFAULT) == scene.blob:
                    default_matches.add(scene.label)
        self.assertEqual(default_matches, {"Wave", "Cherry blossoms", "Fall", "Karst Cave", "Starry Sky"})


class SpeedRefusals(unittest.TestCase):
    def test_speed_on_scene_without_speed_is_refused(self) -> None:
        with self.assertRaisesRegex(SceneError, "does not support speed"):
            scenes.scene_frames(scenes.find("Deep sea"), SpeedLevel.FAST)

    def test_speed_on_other_layout_is_refused_with_the_layout(self) -> None:
        with self.assertRaisesRegex(SceneError, "layout 0x0a; this one is 0x05"):
            scenes.scene_frames(scenes.find("Thunderstorm"), SpeedLevel.FAST)

    def test_speed_is_applied_for_a_usable_scene(self) -> None:
        wave = scenes.find("Wave")
        self.assertNotEqual(scenes.scene_frames(wave, SpeedLevel.FAST), scenes.scene_frames(wave, SpeedLevel.SLOW))


class Lookup(unittest.TestCase):
    def test_find_ignores_case(self) -> None:
        self.assertEqual(scenes.find("deep SEA").label, "Deep sea")

    def test_unknown_name_suggests_close_matches(self) -> None:
        with self.assertRaisesRegex(SceneError, "closest matches: .*Deep sea"):
            scenes.find("Deep")

    def test_ambiguous_label_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            twin = _entry("Twin", _effect(sceneCode=7))
            path = _library_file(directory, [{"categoryName": "x", "scenes": [twin, twin]}])
            with self.assertRaisesRegex(SceneError, "ambiguous"):
                scenes.find("twin", path)

    def test_library_is_read_once_per_path(self) -> None:
        self.assertIs(load_library(), load_library())


class LoadTimeChecks(unittest.TestCase):
    def _load(self, effect: dict) -> object:
        with tempfile.TemporaryDirectory() as directory:
            path = _library_file(directory, [{"categoryName": "x", "scenes": [_entry("Bad", effect)]}])
            return load_library(path)

    def test_speed_value_out_of_byte_range_is_refused_at_load(self) -> None:
        config = json.dumps([{"page": 0, "color": [1, 2, 300]}])
        effect = _effect(speedInfo={"supSpeed": True, "config": config})
        with self.assertRaisesRegex(SceneError, "malformed"):
            self._load(effect)

    def test_speed_config_with_wrong_number_of_levels_is_refused_at_load(self) -> None:
        config = json.dumps([{"page": 0, "moveIn": [1, 2]}])
        with self.assertRaisesRegex(SceneError, "malformed"):
            self._load(_effect(speedInfo={"supSpeed": True, "config": config}))

    def test_scene_code_out_of_range_is_refused_at_load(self) -> None:
        with self.assertRaisesRegex(SceneError, "malformed"):
            self._load(_effect(sceneCode=70000))

    def test_unknown_scene_type_is_refused_at_load(self) -> None:
        with self.assertRaisesRegex(SceneError, "malformed"):
            self._load(_effect(sceneType=9))

    def test_non_object_speed_entries_are_ignored(self) -> None:
        config = json.dumps(["text", {"page": 0, "color": [1, 2, 3]}])
        scene = self._load(_effect(speedInfo={"supSpeed": True, "config": config}))
        assert isinstance(scene, tuple) and scene[0].speed is not None
        self.assertEqual(len(scene[0].speed.pages), 1)

    def test_empty_blob_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            scenes.Scene("x", "y", scenes.SceneCode(1), SceneType.V5, b"", None)


if __name__ == "__main__":
    unittest.main()
