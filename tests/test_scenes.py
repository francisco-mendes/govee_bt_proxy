"""The bundled scene library: what it offers, and the frames its scenes send."""

import hashlib

import pytest

from custom_components.govee_h601e.core.scenes import Scene, SceneType, bundled_library, scene_blob, scene_frames
from custom_components.govee_h601e.core.values import SpeedLevel

LIBRARY = bundled_library()
RAINBOW = """
a30001030a012b000000050001ffff0080141405 a301037f1405ff0000ffff0000ff000000ff8bbb
a3ff00ff1000f70000800001020001ff00000039 330504fd350000000000000000000000000000fa
"""


def scene(label: str) -> Scene:
    return next(scene for scene in LIBRARY if scene.label == label)


def test_the_frames_of_a_scene() -> None:
    sent = scene_frames(scene("Rainbow"), SpeedLevel.MEDIUM)
    assert [frame.hex() for frame in (*sent.packets, sent.select)] == RAINBOW.split()


def test_the_frames_of_every_scene_at_every_speed() -> None:
    """The digest was taken from code that worked on the lamps. It may change only when scenes.json does."""
    digest = hashlib.sha256()
    for scene in LIBRARY:
        for level in SpeedLevel:
            sent = scene_frames(scene, level)
            digest.update(b"".join((*sent.packets, sent.select)))
    assert digest.hexdigest() == "042714f5df6b436839a5d1917c6a4a4f7ff64c95f73a944f8b5daee58c6e59cf"


def test_which_scenes_offer_speed() -> None:
    assert len(LIBRARY) == 76
    offered = {kind: {s.label for s in LIBRARY if s.scene_type is kind and s.speed is not None} for kind in SceneType}
    assert len(offered[SceneType.RGBIC]) == 25
    assert offered[SceneType.V5] == {
        "Wave", "Cherry blossoms", "Fall", "Karst Cave", "Ghost", "Starry Sky", "Mars",
    }  # fmt: skip
    # The other four type-5 scenes list speed but give no speed values, so the app offers none either.
    assert offered[SceneType.DIY_BLOB] == {"Forest", "Stacking", "Refresh", "Day and Night", "Light"}


@pytest.mark.parametrize(
    ("label", "at", "values"),
    [
        # Block bodies start at bytes 4 and 31 of the blob; byte 3 of each body is the speed.
        ("Forest", (7, 34), ((10, 15), (30, 40), (40, 70))),
        # Page 0 sets the in-area move speed (byte 29), page 1 the color speed (byte 48).
        ("Summer", (29, 48), ((0xC9, 0xED), (0xF2, 0xED), (0xFC, 0xF7))),
    ],
)
def test_speed_changes_exactly_the_configured_bytes(
    label: str, at: tuple[int, int], values: tuple[tuple[int, int], ...]
) -> None:
    for level, want in zip(SpeedLevel, values, strict=True):
        expected = bytearray(scene(label).blob)
        expected[at[0]], expected[at[1]] = want
        assert scene_blob(scene(label), level) == expected
