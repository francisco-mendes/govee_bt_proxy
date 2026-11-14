"""Golden wire bytes: every frame family must still equal the bytes captured from the pre-refactor module.

The expected values live in golden_data.py. They were captured offline from the pre-refactor module, except the `temp`
entries, which carry the ALL mask on purpose after the hardware check (PROTOCOL.md, "Commands"). Otherwise a mismatch
means the port changed the wire: do not edit the expected values to make a failing test pass.
"""

import unittest

import support  # noqa: F401  (sets up the import path)
from golden_data import GOLDEN
from govee_h601e import frames, protocol, scenes
from govee_h601e.frames import RingEffect
from govee_h601e.protocol import COMM_KEY, ProType
from govee_h601e.scenes import bundled_library
from govee_h601e.speed import apply_speed_v5
from govee_h601e.values import DEFAULT_SPEED_BYTE, Kelvin, Percent, Rgb, SceneCode, Segments, SpeedByte, SpeedLevel, ZoneState


def hx(data: bytes) -> str:
    return data.hex()


def _rgb(text: str) -> Rgb:
    return Rgb(*(int(part) for part in text.split(",")))


def _scene(name: str):  # type: ignore[no-untyped-def]
    return scenes.find(bundled_library(), name)


class GoldenFrames(unittest.TestCase):
    def test_frame_builder(self) -> None:
        expected = GOLDEN["frame"]
        self.assertEqual(hx(protocol.frame(ProType.WRITE, 0x01)), expected["empty_33_01"])
        self.assertEqual(hx(protocol.frame(ProType.READ, 0x36)), expected["aa_36"])
        self.assertEqual(hx(protocol.frame(ProType.WRITE, 0x04, bytes([1, 2, 3]))), expected["payload3"])
        self.assertEqual(hx(protocol.frame(ProType.WRITE, 0x50, bytes(range(1, 18)))), expected["payload17"])

    def test_power(self) -> None:
        self.assertEqual(hx(frames.power(True)), GOLDEN["power"]["on"])
        self.assertEqual(hx(frames.power(False)), GOLDEN["power"]["off"])

    def test_brightness(self) -> None:
        for percent, want in GOLDEN["brightness"].items():
            self.assertEqual(hx(frames.brightness(Percent(int(percent)))), want, percent)

    def test_color_masks(self) -> None:
        masks = {"RING": Segments.RING, "CENTER": Segments.CENTER, "ALL": Segments.ALL}
        for name, cases in GOLDEN["color"].items():
            for key, want in cases.items():
                self.assertEqual(hx(frames.color(_rgb(key), masks[name])), want, (name, key))

    def test_single_segments(self) -> None:
        for index, want in GOLDEN["color_seg"].items():
            self.assertEqual(hx(frames.color(Rgb(1, 2, 3), Segments.ring_segment(int(index)))), want, index)

    def test_temperature_whole_lamp(self) -> None:
        for kelvin, want in GOLDEN["temp"].items():
            self.assertEqual(hx(frames.temperature(Kelvin(int(kelvin)))), want, kelvin)

    def test_solid_ignores_speed_and_matches_the_default(self) -> None:
        for key, want in GOLDEN["fx"].items():
            name, color, _speed_text = key.split("|")
            if name != "solid":
                continue
            self.assertEqual(hx(frames.solid(_rgb(color))), want, key)
            self.assertEqual(want, GOLDEN["fx"][f"solid|{color}|None"], key)

    def test_ring_effects(self) -> None:
        checked = 0
        for key, want in GOLDEN["fx"].items():
            name, color, speed_text = key.split("|")
            if name == "solid":
                continue
            speed = DEFAULT_SPEED_BYTE if speed_text == "None" else SpeedByte(int(speed_text))
            got = frames.ring_effect(RingEffect(name), _rgb(color), speed)
            self.assertEqual(hx(got), want, key)
            checked += 1
        self.assertEqual(checked, 36)

    def test_zone_flag_frames_and_power_off(self) -> None:
        for key, want in GOLDEN["zone_frames"].items():
            state = ZoneState(center=key[0] == "1", ring=key[1] == "1")
            if state.center or state.ring:
                got = [hx(frames.power(True)), *(hx(f) for f in frames.zone_flag_frames(state))]
            else:
                got = [hx(frames.power(False))]
            self.assertEqual(got, want, key)

    def test_multi_packets(self) -> None:
        for key, want in GOLDEN["multi"].items():
            header, length = key.split("|")
            data = bytes((i * 7 + 3) & 255 for i in range(int(length)))
            upload = bytes([int(header, 16)]) + data
            self.assertEqual([hx(p) for p in protocol.multi_packets(upload)], want, key)

    def test_encryption(self) -> None:
        plain = protocol.frame(ProType.WRITE, 1, b"\x01")
        self.assertEqual(hx(protocol.encrypt(plain, COMM_KEY)), GOLDEN["enc"]["comm"])
        plain = protocol.frame(ProType.WRITE, 5, bytes(range(17)))
        self.assertEqual(hx(protocol.encrypt(plain, bytes(range(16)))), GOLDEN["enc"]["key"])

    def test_scene_uploads_and_select(self) -> None:
        for name in ("Aurora", "Rainbow", "Wave", "Thunderstorm", "Sunset Glow", "Deep sea"):
            sent = scenes.scene_frames(_scene(name))
            self.assertEqual([hx(f) for f in (*sent.packets, sent.select)], GOLDEN["scene"][name], name)

    def test_scene_speed_levels(self) -> None:
        wave = _scene("Wave")
        for level in SpeedLevel:
            sent = scenes.scene_frames(wave, level)
            self.assertEqual([hx(f) for f in (*sent.packets, sent.select)], GOLDEN["scene"][f"Wave|speed{int(level)}"])

    def test_wave_blob_and_speed_bytes(self) -> None:
        wave = _scene("Wave")
        self.assertEqual(hx(wave.blob), GOLDEN["speed"]["blob"])
        assert wave.speed is not None
        for level in SpeedLevel:
            self.assertEqual(hx(apply_speed_v5(wave.blob, wave.speed, level)), GOLDEN["speed"][str(int(level))])

    def test_select_frame(self) -> None:
        code = GOLDEN["speed"]["code"]
        select = frames.scene_select(SceneCode(code))
        self.assertEqual(hx(select), GOLDEN["speed"]["select"])
        self.assertEqual(select[:7], bytes([0x33, 0x05, 0x04, code & 255, code >> 8, 0, 0]))


if __name__ == "__main__":
    unittest.main()
