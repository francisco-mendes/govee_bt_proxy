"""The socket messages: what a message carries, and that a malformed one is a WireError, not a crash."""

import asyncio
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401
from govee_h601e.client import is_listening, send
from govee_h601e.errors import WireError
from govee_h601e.wire import (
    LampReply,
    Rejected,
    Request,
    decode_reply,
    decode_request,
    encode_reply,
    encode_request,
)


class RoundTrips(unittest.TestCase):
    def test_a_request_keeps_its_arguments_in_order_including_spaces(self) -> None:
        request = Request(("L1,L2", "scene", "Cherry blossoms", "--speed", "2"))
        self.assertEqual(decode_request(encode_request(request)), request)

    def test_every_reply_kind_survives(self) -> None:
        for reply in (LampReply("L1"), LampReply("L2", "no reply within 2 s"), Rejected("not held: L9")):
            self.assertEqual(decode_reply(encode_reply(reply)), reply)

    def test_a_message_is_exactly_one_line(self) -> None:
        for line in (encode_request(Request(("a\nb",))), encode_reply(Rejected("two\nlines"))):
            self.assertEqual(line.count(b"\n"), 1)
            self.assertTrue(line.endswith(b"\n"))

    def test_only_a_reply_without_a_reason_is_ok(self) -> None:
        self.assertTrue(LampReply("L1").ok)
        self.assertFalse(LampReply("L1", "").ok)


class Malformed(unittest.TestCase):
    def test_bad_requests_are_refused(self) -> None:
        for line in (b"", b"not json\n", b"[]\n", b'{"arguments": "L1 on"}\n', b'{"arguments": ["L1", 5]}\n', b"\xff\n"):
            with self.subTest(line=line), self.assertRaises(WireError):
                decode_request(line)

    def test_a_request_nested_too_deep_for_the_parser_is_refused(self) -> None:
        with self.assertRaises(WireError):
            decode_request(b"[" * 100_000 + b"\n")

    def test_bad_replies_are_refused(self) -> None:
        for line in (b"\n", b'{"lamp": 1}\n', b'{"lamp": "L1", "reason": 3}\n', b'{"rejected": 7}\n', b"{}\n"):
            with self.subTest(line=line), self.assertRaises(WireError):
                decode_reply(line)


class OnTheSocket(unittest.IsolatedAsyncioTestCase):
    async def test_a_reply_longer_than_the_stream_limit_is_a_wire_error(self) -> None:
        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            writer.write(b"x" * (2**16 + 1) + b"\n")
            await writer.drain()
            writer.close()

        with tempfile.TemporaryDirectory() as directory:
            server = await asyncio.start_unix_server(answer, path=str(Path(directory) / "lamp.sock"))
            async with server:
                with self.assertRaises(WireError):
                    await send(("L1",), Path(directory) / "lamp.sock")


class UnreachableSocket(unittest.IsolatedAsyncioTestCase):
    async def test_a_path_no_socket_can_have_is_a_wire_error_and_a_missing_socket_is_not_a_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            too_long = Path(directory) / ("x" * 120)
            with self.assertRaises(WireError):
                await is_listening(too_long)
            with self.assertRaises(WireError):
                await send(("L1",), too_long)
            missing = Path(directory) / "missing.sock"
            self.assertFalse(await is_listening(missing))
            self.assertIsNone(await send(("L1",), missing))

            (Path(directory) / "file").write_text("", encoding="utf-8")
            with self.assertRaises(WireError):
                await send(("L1",), Path(directory) / "file" / "lamp.sock")


if __name__ == "__main__":
    unittest.main()
