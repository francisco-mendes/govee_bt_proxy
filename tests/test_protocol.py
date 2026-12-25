"""Wire level: frame bytes, encryption, uploads, and the readers of the lamp's answers."""

import pytest

from custom_components.govee_h601e.core import frames, protocol
from custom_components.govee_h601e.core.errors import ReplyError
from custom_components.govee_h601e.core.frames import ColorMode, SceneMode, brightness_of, mode_state, power_state
from custom_components.govee_h601e.core.protocol import COMM_KEY, ProType, Reply
from custom_components.govee_h601e.core.values import KELVIN_MAX, KELVIN_MIN, Kelvin, Percent, Rgb, SceneCode, ZoneState


@pytest.mark.parametrize(
    ("built", "expected"),
    [
        (frames.power(True), "3301010000000000000000000000000000000033"),
        (frames.power(False), "3301000000000000000000000000000000000032"),
        (frames.brightness(Percent(50)), "3304320000000000000000000000000000000005"),
        (frames.color(Rgb(12, 34, 56)), "330515010c22380000000000ff3f0000000000f4"),
        (frames.temperature(Kelvin(2700)), "33051501ffffff0a8cffd0a5ff3f000000000011"),
        (frames.temperature(Kelvin(4000)), "33051501ffffff0fa0ffe0c4ff3f000000000069"),
        (frames.temperature(Kelvin(6500)), "33051501ffffff1964ffffffff3f00000000009f"),
        (frames.zone_baseline(), "3336010101000000000000000000000000000004"),
        (frames.zone(ZoneState.CENTER), "3336010000000000000000000000000000000004"),
        (frames.zone(ZoneState.RING), "3336000001000000000000000000000000000004"),
        (frames.scene_select(SceneCode(0x3600)), "3305040036000000000000000000000000000004"),
        (frames.heartbeat(), "aa3600000000000000000000000000000000009c"),
    ],
)
def test_frame_bytes(built: bytes, expected: str) -> None:
    """Captured from code that worked on the lamps. A mismatch means the wire changed: do not edit the bytes."""
    assert built.hex() == expected


def test_encryption_bytes() -> None:
    assert protocol.encrypt(frames.power(True), COMM_KEY).hex() == "7e23fe355df5017a39440e3574a16ab868ee406c"
    plain = protocol.frame(ProType.WRITE, 5, bytes(range(17)))
    encrypted = protocol.encrypt(plain, bytes(range(16)))
    assert encrypted.hex() == "d5bdedeb9a0a8fdbcde496ab0c8ae734e79350df"
    assert protocol.decrypt(encrypted, bytes(range(16))) == plain


def checksum_ok(packet: bytes) -> bool:
    result = 0
    for byte in packet:  # the last byte is the XOR of the others
        result ^= byte
    return len(packet) == 20 and result == 0


@pytest.mark.parametrize("step", [1, 2])
def test_handshake_frames_carry_the_step_and_a_valid_checksum(step: int) -> None:
    plain = protocol.decrypt(protocol.handshake(step), COMM_KEY)
    assert plain[:2] == bytes((0xE7, step))
    assert checksum_ok(plain)


def test_a_payload_that_does_not_fit_is_refused() -> None:
    with pytest.raises(ValueError):
        protocol.frame(ProType.WRITE, 4, bytes(18))


def test_an_upload_of_any_length_can_be_put_together_again() -> None:
    for length in range(1, 301):
        upload = bytes((i * 31 + length) & 255 for i in range(length))
        packets = protocol.multi_packets(upload)
        first, middle, last = packets[0], packets[1:-1], packets[-1]
        assert all(checksum_ok(packet) for packet in packets), length
        assert first[:4] == bytes((0xA3, 0, 1, len(packets))), length
        assert [packet[:2] for packet in middle] == [bytes((0xA3, i)) for i in range(1, len(packets) - 1)], length
        assert last[:2] == b"\xa3\xff", length
        joined = first[4:19] + b"".join(packet[2:19] for packet in middle) + last[2:19]
        assert joined == upload.ljust(len(joined), b"\0"), length


def test_an_upload_with_more_packets_than_the_count_byte_holds_is_refused() -> None:
    with pytest.raises(ValueError):
        protocol.multi_packets(bytes(17 * 300))


@pytest.mark.parametrize(
    ("kind", "arguments"),
    [
        (Rgb, (256, 0, 0)),
        (Rgb, (0, -1, 0)),
        (Percent, (101,)),
        (Percent, (1.5,)),
        (Percent, (True,)),
        (Kelvin, (KELVIN_MIN - 1,)),
        (Kelvin, (KELVIN_MAX + 1,)),
        (SceneCode, (0x10000,)),
    ],
)
def test_out_of_range_values_are_refused(kind: type, arguments: tuple[object, ...]) -> None:
    with pytest.raises(ValueError):
        kind(*arguments)


def reply(cmd: int, *payload: int, pro: ProType = ProType.READ) -> Reply:
    return Reply(pro, cmd, bytes(payload).ljust(17, b"\0"))


def test_replies_decode() -> None:
    assert power_state(reply(0x01, 1)) is True
    assert power_state(reply(0x01, 0)) is False
    assert brightness_of(reply(0x04, 60)) == Percent(60)
    assert mode_state(reply(0x05, 0x15, 0x0A, 0x8C)) == ColorMode(Kelvin(2700))  # big-endian
    assert mode_state(reply(0x05, 0x15, 0, 0)) == ColorMode(None)
    assert mode_state(reply(0x05, 0x04, 0xFD, 0x35)) == SceneMode(SceneCode(0x35FD))  # little-endian


@pytest.mark.parametrize(
    ("decode", "answer"),
    [
        (power_state, reply(0x01, pro=ProType.WRITE)),
        (power_state, reply(0x01, 2)),
        (brightness_of, reply(0x01)),
        (brightness_of, reply(0x04, 200)),
        (mode_state, reply(0x05, 0x07)),
    ],
)
def test_readers_refuse_other_replies(decode, answer: Reply) -> None:
    with pytest.raises(ReplyError):
        decode(answer)


def test_a_notification_that_is_not_a_known_frame_is_a_reply_error() -> None:
    key = b"0123456789abcdef"
    good = protocol.encrypt(protocol.frame(ProType.READ, 0x01), key)
    assert Reply.from_wire(good, key) == reply(0x01)
    unknown_type = protocol.encrypt(bytes((0x77,)) + bytes(19), key)
    for raw in (good[:-1], good[:5], good + b"\x00", b"", unknown_type):
        with pytest.raises(ReplyError):
            Reply.from_wire(raw, key)
