"""Protocol properties that hold for any input: crypto, handshake, checksum, multi-packet framing, values."""

import random
import unittest

import support  # noqa: F401
from govee_h601e import protocol
from govee_h601e import frames
from govee_h601e.errors import ReplyError
from govee_h601e.frames import ColorMode, SceneMode, ZoneFlags, brightness_of, mode_state, power_state
from govee_h601e.protocol import COMM_KEY, ProType, Reply
from govee_h601e.values import Kelvin, Percent, Rgb, Seconds, SceneCode, Segments, SpeedByte, SpeedLevel


def checksum_ok(packet: bytes) -> bool:
    return len(packet) == 20 and protocol.xor_checksum(packet[:19]) == packet[19]


class CryptoAndHandshake(unittest.TestCase):
    def test_round_trip(self) -> None:
        rng = random.Random(1234)
        for _ in range(50):
            plain = bytes(rng.randrange(256) for _ in range(20))
            key = bytes(rng.randrange(256) for _ in range(16))
            self.assertEqual(protocol.decrypt(protocol.encrypt(plain, key), key), plain)

    def test_handshake_frames_carry_step_and_valid_checksum(self) -> None:
        for step in (1, 2):
            for _ in range(5):
                plain = protocol.decrypt(protocol.handshake(step), COMM_KEY)
                self.assertEqual(plain[:2], bytes([0xE7, step]))
                self.assertTrue(checksum_ok(plain))


class FrameLayout(unittest.TestCase):
    def test_checksum_and_payload_limit(self) -> None:
        self.assertTrue(checksum_ok(protocol.frame(ProType.WRITE, 4, bytes(range(17)))))
        with self.assertRaises(ValueError):
            protocol.frame(ProType.WRITE, 4, bytes(18))

    def test_header_reads_pro_and_cmd(self) -> None:
        self.assertEqual(protocol.header(protocol.frame(ProType.READ, 0x36)), (ProType.READ, 0x36))
        with self.assertRaises(ValueError):
            protocol.header(bytes(19))
        with self.assertRaises(ValueError):
            protocol.header(bytes([0x11]) + bytes(19))

    def test_reply_parse_keeps_payload(self) -> None:
        plain = protocol.frame(ProType.READ, 1, b"\x01")
        self.assertEqual(Reply.parse(plain), Reply(ProType.READ, 1, plain[2:19]))

    def test_reply_parse_rejects_bad_length_and_unknown_type(self) -> None:
        plain = protocol.frame(ProType.READ, 1, b"\x01")
        with self.assertRaises(ReplyError):
            Reply.parse(plain[:19])
        with self.assertRaises(ReplyError):
            Reply.parse(bytes([0x11]) + plain[1:])


class MultiPacketUploads(unittest.TestCase):
    def test_reassembly_for_every_length_up_to_300(self) -> None:
        for header in (b"\x0a", b"\x02"):
            for length in range(0, 301):
                upload = header + bytes((i * 31 + length) & 255 for i in range(length))
                packets = protocol.multi_packets(upload)
                count = len(packets)
                first, middle, last = packets[0], packets[1:-1], packets[-1]
                self.assertGreaterEqual(count, 2)
                self.assertTrue(all(checksum_ok(p) for p in packets), (header, length))
                self.assertEqual(first[:3], bytes([0xA3, 0, 1]))
                self.assertEqual(first[3], count)
                self.assertEqual([p[1] for p in middle], list(range(1, count - 1)))
                self.assertTrue(all(p[0] == 0xA3 for p in packets))
                self.assertEqual((last[0], last[1]), (0xA3, 0xFF))
                joined = first[4:19] + b"".join(p[2:19] for p in middle) + last[2:19]
                self.assertEqual(joined[: len(upload)], upload, (header, length))
                self.assertEqual(joined[len(upload) :], bytes(len(joined) - len(upload)), (header, length))

    def test_first_packet_holds_the_upload_start_at_byte_four(self) -> None:
        packets = protocol.multi_packets(bytes([0x0A, 1, 2, 3]))
        self.assertEqual(packets[0][4:8], bytes([0x0A, 1, 2, 3]))

    def test_oversized_upload_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            protocol.multi_packets(bytes(17 * 300))


class ValueTypes(unittest.TestCase):
    def test_out_of_range_values_are_refused(self) -> None:
        refused = (
            lambda: Rgb(256, 0, 0),
            lambda: Rgb(0, -1, 0),
            lambda: Rgb(True, 0, 0),
            lambda: Percent(101),
            lambda: Percent(True),
            lambda: Percent(1.5),  # type: ignore[arg-type]
            lambda: Kelvin(2199),
            lambda: Kelvin(6501),
            lambda: SpeedByte(256),
            lambda: SceneCode(0x10000),
            lambda: SceneCode(-1),
            lambda: Segments.ring_segment(6),
        )
        for build in refused:
            with self.subTest(build=build), self.assertRaises(ValueError):
                build()

    def test_zone_flags_must_be_bools(self) -> None:
        with self.assertRaises(TypeError):
            ZoneFlags(2, False, False)  # type: ignore[arg-type]
        self.assertEqual(ZoneFlags(True, False, True).to_bytes(), bytes([1, 0, 1]))

    def test_seconds_rejects_non_positive_and_non_finite(self) -> None:
        for bad in (0, -1, float("inf"), float("nan")):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                Seconds(bad)
        self.assertEqual(Seconds(0.5).value, 0.5)

    def test_segments_allow_the_empty_set_for_algebra_but_no_frame_can_carry_it(self) -> None:
        empty = Segments(0)
        self.assertFalse(empty)
        self.assertEqual(Segments.RING & Segments.CENTER, empty)
        with self.assertRaisesRegex(ValueError, "at least one segment"):
            empty.mask_bytes()
        with self.assertRaisesRegex(ValueError, "at least one segment"):
            frames.color(Rgb(1, 2, 3), empty)
        with self.assertRaises(ValueError):
            Segments(1 << 14)

    def test_segment_masks_match_the_wire(self) -> None:
        self.assertEqual(Segments.RING.mask_bytes(), bytes([0x3F, 0, 0]))
        self.assertEqual(Segments.CENTER.mask_bytes(), bytes([0xC0, 0x3F, 0]))
        self.assertEqual(Segments.ALL.mask_bytes(), bytes([0xFF, 0x3F, 0]))
        self.assertEqual(Segments.RING | Segments.CENTER, Segments.ALL)

    def test_speed_level_range(self) -> None:
        self.assertEqual([int(level) for level in SpeedLevel], [0, 1, 2])
        with self.assertRaises(ValueError):
            SpeedLevel(3)


class ReplyShape(unittest.TestCase):
    def test_a_reply_payload_is_always_seventeen_bytes(self) -> None:
        # A short payload used to reach the readers, where payload[0] raised IndexError instead of ReplyError.
        for payload in (b"", b"\x01", bytes(16), bytes(18)):
            with self.subTest(length=len(payload)), self.assertRaises(ReplyError):
                Reply(ProType.READ, 0x01, payload)


class TypedReplies(unittest.TestCase):
    def test_power_and_brightness_decode(self) -> None:
        self.assertTrue(power_state(Reply(ProType.READ, 0x01, b"\x01" + bytes(16))))
        self.assertFalse(power_state(Reply(ProType.READ, 0x01, bytes(17))))
        self.assertEqual(brightness_of(Reply(ProType.READ, 0x04, bytes([60]) + bytes(16))), Percent(60))

    def test_color_mode_reads_the_big_endian_temperature_field(self) -> None:
        self.assertEqual(mode_state(Reply(ProType.READ, 0x05, bytes([0x15, 0x0A, 0x8C]) + bytes(14))), ColorMode(Kelvin(2700)))
        self.assertEqual(mode_state(Reply(ProType.READ, 0x05, bytes([0x15, 0x0F, 0xA0]) + bytes(14))), ColorMode(Kelvin(4000)))

    def test_color_mode_with_zero_field_has_no_temperature(self) -> None:
        self.assertEqual(mode_state(Reply(ProType.READ, 0x05, bytes([0x15, 0x00, 0x00]) + bytes(14))), ColorMode(None))

    def test_scene_mode_reads_the_little_endian_code(self) -> None:
        self.assertEqual(mode_state(Reply(ProType.READ, 0x05, bytes([0x04, 0xFD, 0x35]) + bytes(14))), SceneMode(SceneCode(0x35FD)))
        self.assertEqual(mode_state(Reply(ProType.READ, 0x05, bytes([0x04, 0xFE, 0x35]) + bytes(14))), SceneMode(SceneCode(0x35FE)))

    def test_readers_refuse_other_replies_with_a_reply_error(self) -> None:
        for decode, reply in (
            (power_state, Reply(ProType.WRITE, 0x01, bytes(17))),
            (brightness_of, Reply(ProType.READ, 0x01, bytes(17))),
            (mode_state, Reply(ProType.READ, 0x05, bytes([0x07]) + bytes(16))),
            (power_state, Reply(ProType.READ, 0x01, bytes([2]) + bytes(16))),
            (brightness_of, Reply(ProType.READ, 0x04, bytes([200]) + bytes(16))),
        ):
            with self.subTest(reply=reply), self.assertRaises(ReplyError):
                decode(reply)

    def test_a_notification_that_is_not_a_known_frame_is_a_reply_error(self) -> None:
        key = b"0123456789abcdef"
        good = protocol.encrypt(protocol.frame(ProType.READ, 0x01), key)
        self.assertEqual(Reply.from_wire(good, key), Reply(ProType.READ, 0x01, bytes(17)))
        unknown_type = protocol.encrypt(bytes([0x77]) + bytes(19), key)
        for raw in (good[:-1], good[:5], good + b"\x00", b"", unknown_type):
            with self.subTest(raw=raw), self.assertRaises(ReplyError):
                Reply.from_wire(raw, key)


if __name__ == "__main__":
    unittest.main()
