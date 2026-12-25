"""The lamp server and its client, over a real Unix socket with fake lamps behind the pool; and the CLI handing a
command to it."""

import asyncio
import contextlib
import io
import os
import socket
import stat
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest import mock

import support  # noqa: F401
from support import L1, L2, TABLE, FakeLamp, connector_for, fast_timing
from govee_h601e import cli
from govee_h601e.client import is_listening, send
from govee_h601e.config import Light
from govee_h601e.errors import ServerError, WireError
from govee_h601e.frames import Command
from govee_h601e.pool import LampPool
from govee_h601e.server import LampServer, serve
from govee_h601e.wire import LampReply, Rejected, Request, encode_request


@contextlib.asynccontextmanager
async def running(
    lamps: dict[str, FakeLamp], held: tuple[Light, ...] = (L1, L2), **timing: float
) -> AsyncIterator[tuple[LampServer, Path]]:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "server.sock"
        server = LampServer(held, TABLE, LampPool(connector_for(lamps, fast_timing(**timing))))
        await server.listen(path)
        try:
            yield server, path
        finally:
            await server.close()


def _fresh_server(lamps: dict[str, FakeLamp] | None = None) -> LampServer:
    """A server that holds L1 and has not listened yet."""
    return LampServer((L1,), TABLE, LampPool(connector_for(lamps or {}, fast_timing())))


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


class Commands(unittest.IsolatedAsyncioTestCase):
    async def test_a_command_runs_on_a_held_lamp_and_the_connection_is_reused(self) -> None:
        one = FakeLamp()
        async with running({L1.address: one, L2.address: FakeLamp()}) as (_server, path):
            self.assertEqual(await send(["L1", "on"], path), (LampReply("L1"),))
            self.assertEqual(await send(["L1", "bright", "40"], path), (LampReply("L1"),))
        self.assertTrue(one.power)
        self.assertEqual(one.brightness, 40)
        self.assertEqual(one.connects, 1)

    async def test_all_means_every_held_lamp_without_scanning(self) -> None:
        one, two = FakeLamp(), FakeLamp()
        async with running({L1.address: one, L2.address: two}) as (_server, path):
            replies = await send(["all", "on"], path)
        self.assertEqual(replies, (LampReply("L1"), LampReply("L2")))
        self.assertTrue(one.power and two.power)

    async def test_one_failing_lamp_is_reported_and_does_not_change_the_others(self) -> None:
        one, two = FakeLamp(ignore_commands={Command.POWER}), FakeLamp()
        async with running({L1.address: one, L2.address: two}) as (_server, path):
            replies = await send(["L1,L2", "on"], path)
        assert replies is not None
        self.assertFalse(replies[0].ok)  # type: ignore[union-attr]
        self.assertEqual(replies[1], LampReply("L2"))
        self.assertTrue(two.power)

    async def test_a_lamp_the_server_does_not_hold_is_rejected_and_nothing_is_sent(self) -> None:
        other = FakeLamp()
        lamps = {L1.address: FakeLamp(), support.TABLE.lights[2].address: other}
        async with running(lamps, held=(L1,)) as (_server, path):
            replies = await send(["L1,L3", "on"], path)
        assert replies is not None and len(replies) == 1 and isinstance(replies[0], Rejected)
        self.assertIn("L3", replies[0].message)
        self.assertEqual(other.connects, 0)

    async def test_a_command_that_cannot_be_built_is_rejected_with_the_reason(self) -> None:
        async with running({L1.address: FakeLamp(), L2.address: FakeLamp()}) as (_server, path):
            for arguments, wanted in ((["L1", "bright", "200"], "200"), (["L1", "scene", "No such scene"], "scene")):
                with self.subTest(arguments=arguments):
                    replies = await send(arguments, path)
                    assert replies is not None and isinstance(replies[0], Rejected)
                    self.assertIn(wanted, replies[0].message)

    async def test_a_request_line_over_the_limit_is_rejected(self) -> None:
        async with running({L1.address: FakeLamp(), L2.address: FakeLamp()}) as (_server, path):
            replies = await send(["L1", "x" * 70_000], path)
        self.assertEqual(replies, (Rejected("request line too long"),))

    async def test_a_lamp_that_dropped_is_reconnected_by_the_next_command(self) -> None:
        one = FakeLamp()
        async with running({L1.address: one, L2.address: FakeLamp()}, heartbeat_interval=0.02) as (_server, path):
            self.assertEqual(await send(["L1", "on"], path), (LampReply("L1"),))
            one.fail_writes = True  # the link fails under the heartbeat, which drops the session
            with self.assertLogs("govee_h601e.session", "WARNING"):
                await asyncio.sleep(0.08)
            one.fail_writes = False
            self.assertEqual(await send(["L1", "off"], path), (LampReply("L1"),))
        self.assertEqual(one.connects, 2)
        self.assertFalse(one.power)

    async def test_a_client_that_hangs_up_cancels_its_command(self) -> None:
        one = FakeLamp()
        async with running({L1.address: one, L2.address: FakeLamp()}) as (_server, path):
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(encode_request(Request(("L1", "anim", "breathe", "255", "0", "0", "600", "1"))))
            await writer.drain()
            await _until(lambda: bool(one.writes))  # the animation is running on the lamp
            writer.close()
            await writer.wait_closed()
            async with asyncio.timeout(5):  # the lamp is free again: the animation was cancelled, not waited for
                self.assertEqual(await send(["L1", "off"], path), (LampReply("L1"),))
        self.assertFalse(one.power)


class Warming(unittest.IsolatedAsyncioTestCase):
    async def test_warm_connects_each_lamp_and_reports_one_that_cannot_be_reached(self) -> None:
        one, two = FakeLamp(), FakeLamp(fail_connect=TimeoutError("no advertisement"))
        reports: list[str] = []
        async with running({L1.address: one, L2.address: two}) as (server, path):
            await server.warm(reports.append)
            two.fail_connect = None
            replies = await send(["L2", "on"], path)
        self.assertEqual(reports, ["L1: connected", "L2: not connected: no advertisement"])
        self.assertEqual(replies, (LampReply("L2"),))
        self.assertTrue(two.power)


class Shutdown(unittest.IsolatedAsyncioTestCase):
    async def test_stop_ends_a_command_in_progress_and_an_idle_connection_promptly(self) -> None:
        one = FakeLamp()
        reports: list[str] = []
        stop = asyncio.Event()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "server.sock"
            pool = LampPool(connector_for({L1.address: one}, fast_timing()))
            serving = asyncio.create_task(serve((L1,), TABLE, path, stop, reports.append, pool))
            await _until(lambda: any(text.startswith("listening") for text in reports))
            idle_reader, idle_writer = await asyncio.open_unix_connection(str(path))
            command = asyncio.create_task(send(["L1", "anim", "breathe", "255", "0", "0", "600", "1"], path))
            await _until(lambda: bool(one.writes))
            stop.set()
            async with asyncio.timeout(5):
                await serving
                self.assertEqual(await idle_reader.read(), b"")
            idle_writer.close()
            with self.assertRaises(WireError):  # the server ended the command without a reply
                await command
        self.assertEqual(one.disconnects, 1)
        self.assertFalse(one.connected)


class Socket(unittest.IsolatedAsyncioTestCase):
    async def test_no_server_means_no_replies_rather_than_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "none.sock"
            self.assertFalse(await is_listening(path))
            self.assertIsNone(await send(["L1", "on"], path))

    async def test_a_second_server_on_the_same_socket_is_refused(self) -> None:
        async with running({L1.address: FakeLamp(), L2.address: FakeLamp()}) as (_server, path):
            with self.assertRaisesRegex(ServerError, "already listens"):
                await _fresh_server().listen(path)

    async def test_a_socket_file_nobody_listens_on_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stale.sock"
            stale = socket.socket(socket.AF_UNIX)
            stale.bind(str(path))
            stale.close()  # the file stays behind, as after a server that died
            server = _fresh_server({L1.address: FakeLamp()})
            await server.listen(path)
            try:
                self.assertEqual(await send(["L1", "on"], path), (LampReply("L1"),))
            finally:
                await server.close()

    async def test_a_server_run_by_another_user_is_refused_before_any_command_is_sent(self) -> None:
        # A stand-in for the other user's server. It records what the client sends: nothing, if the peer check works.
        received: list[bytes] = []
        writers: list[asyncio.StreamWriter] = []

        async def foreign(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writers.append(writer)
            received.append(await reader.read())

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "foreign.sock"
            listener = await asyncio.start_unix_server(foreign, path=str(path))
            try:
                with mock.patch("govee_h601e.client.os.getuid", return_value=os.getuid() + 1):
                    with self.assertRaisesRegex(WireError, "another user"):
                        await send(["L1", "on"], path)
                    with self.assertRaisesRegex(WireError, "another user"):
                        await is_listening(path)
                await _until(lambda: len(received) == 2)  # both connections are accepted before the server closes
            finally:
                for writer in writers:
                    writer.close()
                listener.close()
                await listener.wait_closed()
        self.assertEqual(received, [b"", b""])

    async def test_the_socket_is_private_to_its_owner(self) -> None:
        async with running({L1.address: FakeLamp(), L2.address: FakeLamp()}) as (_server, path):
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    async def test_a_directory_others_can_reach_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            with self.assertRaisesRegex(ServerError, "mode 0700"):
                await _fresh_server().listen(Path(directory) / "server.sock")

    async def test_a_symbolic_link_to_a_directory_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as real, tempfile.TemporaryDirectory() as holder:
            link = Path(holder) / "link"
            os.symlink(real, link)
            with self.assertRaisesRegex(ServerError, "symbolic link"):
                await _fresh_server().listen(link / "server.sock")

    async def test_a_missing_directory_is_created_private_with_its_parents(self) -> None:
        with tempfile.TemporaryDirectory() as holder:
            directory = Path(holder) / "cache" / "lamps"
            server = _fresh_server({L1.address: FakeLamp()})
            await server.listen(directory / "server.sock")
            try:
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                self.assertEqual(await send(["L1", "on"], directory / "server.sock"), (LampReply("L1"),))
            finally:
                await server.close()

    async def test_a_socket_the_user_may_not_open_is_a_wire_error(self) -> None:
        denied = PermissionError(13, "Permission denied")
        with mock.patch("govee_h601e.client.asyncio.open_unix_connection", side_effect=denied):
            with self.assertRaises(WireError):
                await send(["L1", "on"], Path("/nonexistent/server.sock"))

    async def test_a_server_that_hangs_up_without_answering_is_a_wire_error(self) -> None:
        async def hang_up(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.close()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mute.sock"
            listener = await asyncio.start_unix_server(hang_up, path=str(path))
            with self.assertRaises(WireError):
                await send(["L1", "on"], path)
            listener.close()
            await listener.wait_closed()


class ControlCli(unittest.IsolatedAsyncioTestCase):
    async def test_the_cli_hands_its_command_to_a_running_server_and_prints_its_replies(self) -> None:
        one = FakeLamp()
        async with running({L1.address: one, L2.address: FakeLamp()}) as (_server, path):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = await asyncio.to_thread(cli.main, ["L1", "on"], None, TABLE, path)
        self.assertEqual((code, out.getvalue()), (0, "ok L1\n"))
        self.assertTrue(one.power)

    async def test_a_rejection_is_printed_as_a_failure_with_exit_code_one(self) -> None:
        async with running({L1.address: FakeLamp(), L2.address: FakeLamp()}, held=(L1,)) as (_server, path):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = await asyncio.to_thread(cli.main, ["L2", "on"], None, TABLE, path)
        self.assertEqual(code, 1)
        self.assertRegex(out.getvalue(), r"^FAIL: not held by this server: L2")


if __name__ == "__main__":
    unittest.main()
