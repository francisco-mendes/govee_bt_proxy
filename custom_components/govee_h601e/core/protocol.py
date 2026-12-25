"""Wire level: frame layout, checksum, AES/RC4 envelope, handshake frames and multi-packet uploads.

Knows bytes and the protocol's type numbers, not what a command means. The only module that imports Crypto.
"""

import enum
import os
from dataclasses import dataclass
from functools import lru_cache

from Crypto.Cipher import AES

from .errors import ReplyError

WRITE_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
NOTIFY_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"
COMM_KEY = b"MakingLifeSmarte"

FRAME_SIZE = 20
CHECKSUM_INDEX = FRAME_SIZE - 1
MAX_PAYLOAD = CHECKSUM_INDEX - 2  # bytes 2..18
AES_BLOCK = 16
SESSION_KEY_SIZE = 16

MULTI_FIRST_MARKER = 1  # byte 2 of the first packet of an upload
MULTI_COUNT_INDEX = 3  # byte 3 of the first packet: total packet count
MULTI_DATA_OFFSET = 4  # first packet: upload data starts here
MULTI_LAST_TAG = 0xFF  # byte 1 of the last packet
MAX_PACKETS = 0xFF  # the packet count is one byte


class ProType(enum.IntEnum):
    WRITE = 0x33
    READ = 0xAA
    MULTI = 0xA3
    HANDSHAKE = 0xE7


def xor_checksum(data: bytes) -> int:
    result = 0
    for byte in data:
        result ^= byte
    return result


def seal(buf: bytearray) -> bytes:
    """Store the XOR of bytes 0..18 in byte 19 and return the finished frame."""
    if len(buf) != FRAME_SIZE:
        raise ValueError(f"frame must be {FRAME_SIZE} bytes, got {len(buf)}")
    buf[CHECKSUM_INDEX] = xor_checksum(buf[:CHECKSUM_INDEX])
    return bytes(buf)


def frame(pro: ProType, cmd: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload of {len(payload)} bytes does not fit in a frame (max {MAX_PAYLOAD})")
    buf = bytearray(FRAME_SIZE)
    buf[0] = pro
    buf[1] = cmd
    buf[2 : 2 + len(payload)] = payload
    return seal(buf)


def header(plain: bytes) -> tuple[ProType, int]:
    """(proType, cmd) of a plaintext frame: the key a reply is matched on. Raises ValueError if unknown."""
    if len(plain) != FRAME_SIZE:
        raise ValueError(f"frame must be {FRAME_SIZE} bytes, got {len(plain)}")
    return ProType(plain[0]), plain[1]


@dataclass(frozen=True)
class Reply:
    """A decrypted frame received from the lamp."""

    pro: ProType
    cmd: int
    payload: bytes  # bytes 2..18

    @property
    def key(self) -> tuple[ProType, int]:
        return self.pro, self.cmd

    @classmethod
    def parse(cls, plain: bytes) -> "Reply":
        """Raises ReplyError unless `plain` is a 20-byte frame with a known proType.

        The checksum is not checked: the lamp's replies are not known to carry a valid one.
        """
        try:
            pro, cmd = header(plain)
        except ValueError as exc:
            raise ReplyError(str(exc)) from exc
        return cls(pro, cmd, bytes(plain[2:CHECKSUM_INDEX]))

    @classmethod
    def from_wire(cls, raw: bytes, key: bytes) -> "Reply":
        """Decrypt and parse a notification from the lamp. Raises ReplyError for anything that is not a frame."""
        if len(raw) != FRAME_SIZE:
            raise ReplyError(f"frame must be {FRAME_SIZE} bytes, got {len(raw)}")
        return cls.parse(decrypt(raw, key))


@lru_cache
def _keystream(key: bytes) -> bytes:
    """The RC4 keystream for the bytes of a frame after the AES block. It restarts with every frame."""
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) % 256
        state[i], state[j] = state[j], state[i]
    out = bytearray()
    j = 0
    for i in range(1, FRAME_SIZE - AES_BLOCK + 1):
        j = (j + state[i]) & 255
        state[i], state[j] = state[j], state[i]
        out.append(state[(state[i] + state[j]) & 255])
    return bytes(out)


def _rc4(data: bytes, key: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, _keystream(key)))


def encrypt(plain: bytes, key: bytes) -> bytes:
    """The first AES block under AES-ECB, the remainder under RC4."""
    return AES.new(key, AES.MODE_ECB).encrypt(plain[:AES_BLOCK]) + _rc4(plain[AES_BLOCK:], key)


def decrypt(data: bytes, key: bytes) -> bytes:
    return AES.new(key, AES.MODE_ECB).decrypt(data[:AES_BLOCK]) + _rc4(data[AES_BLOCK:], key)


def handshake(step: int) -> bytes:
    """Encrypted handshake frame for `step`, under COMM_KEY. The filler bytes are random."""
    buf = bytearray(os.urandom(FRAME_SIZE))
    buf[0] = ProType.HANDSHAKE
    buf[1] = step
    return encrypt(seal(buf), COMM_KEY)


def multi_packets(data: bytes) -> list[bytes]:
    """Split an upload into 0xA3 packets. `data` is the whole upload, its first bytes included.

    Packet 0 carries the packet count and the first data bytes. Packets 1..n-2 carry 17 data bytes each and
    are indexed from 1. The last packet is tagged 0xFF and carries the remainder.
    """
    room = CHECKSUM_INDEX - MULTI_DATA_OFFSET  # data bytes that fit in the first packet
    first = bytearray(FRAME_SIZE)
    first[0] = ProType.MULTI
    first[2] = MULTI_FIRST_MARKER
    first[MULTI_DATA_OFFSET : MULTI_DATA_OFFSET + min(room, len(data))] = data[:room]
    rest = data[room:]
    pieces = [rest[i : i + MAX_PAYLOAD] for i in range(0, len(rest), MAX_PAYLOAD)]
    tail = pieces.pop() if pieces else b""
    middle = [frame(ProType.MULTI, index, piece) for index, piece in enumerate(pieces, start=1)]
    count = len(middle) + 2
    if count > MAX_PACKETS:
        raise ValueError(f"upload needs {count} packets; at most {MAX_PACKETS} fit")
    first[MULTI_COUNT_INDEX] = count
    return [seal(first), *middle, frame(ProType.MULTI, MULTI_LAST_TAG, tail)]
