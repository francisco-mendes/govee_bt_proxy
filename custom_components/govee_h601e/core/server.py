"""The lamp server: holds every lamp's session open and runs the control CLI's commands on them.

    python -m govee_h601e.server [TARGETS]

Reaching a lamp takes seconds, so the server connects once and the control CLI hands its commands over a local socket:
a command on a held lamp then takes the time of the command itself. TARGETS names the lamps to hold (lamp names and/or
device addresses); by default it is every lamp in the lamp file. While the server runs it owns those lamps, because a
lamp allows one connection: stop it before running a program that connects directly, such as the diagnostics.
"""

import argparse
import asyncio
import contextlib
import os
import signal
import stat
from collections.abc import Callable, Sequence
from pathlib import Path

from .arguments import targets_type, verbose_parent
from .client import is_listening
from .commands import parse_command
from .config import LampTable, Light, ScanAll, load_lamp_table, socket_path
from .console import configure_logging, lamp_replies, print_fail
from .errors import CommandError, ConfigError, ServerError, WireError
from .pool import LampPool
from .runner import failure_reason, run_on_lights
from .wire import Rejected, ServerReply, decode_request, encode_reply

SOCKET_MODE_MASK = 0o177  # the socket is created readable and writable by its owner only
DIRECTORY_MODE = 0o700  # the socket's directory is private too: another user must not reach or replace the socket
REQUEST_TIMEOUT = 10.0  # seconds a client may take to send its request line
_READ_SIZE = 65536
MAX_REQUEST_BYTES = 65536  # a request line longer than this is rejected


class LampServer:
    """Answers control commands on a local socket, one command per connection, on the lamps' pooled sessions.

    `listen` starts accepting; `close` cancels the commands in progress, then disconnects every lamp.
    """

    def __init__(self, lights: Sequence[Light], table: LampTable, pool: LampPool | None = None) -> None:
        self._lights = tuple(lights)
        self._table = table
        self._pool = LampPool() if pool is None else pool
        self._served = {light.address for light in self._lights}
        self._listener: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()
        self._closing = False

    async def listen(self, path: Path) -> None:
        """Start accepting commands at `path`. Raises ServerError when the socket's directory is not private to its
        owner, when another server already listens there, or when the socket cannot be created."""
        _prepare_directory(path.parent)
        try:
            listening = await is_listening(path)
        except WireError as exc:
            raise ServerError(str(exc)) from exc
        if listening:
            raise ServerError(f"another lamp server already listens on {path}")
        previous = os.umask(SOCKET_MODE_MASK)
        try:
            self._listener = await asyncio.start_unix_server(self._handle, path=str(path))
        except OSError as exc:
            raise ServerError(f"cannot listen on {path}: {exc.strerror or exc}") from exc
        finally:
            os.umask(previous)

    async def warm(self, report: Callable[[str], None]) -> None:
        """Connect the lamps one after another. A lamp that cannot be reached is reported and tried again by the
        first command that needs it."""
        for light in self._lights:
            try:
                await self._pool.open(light.address, light.name)
            except Exception as exc:
                report(f"{light.name}: not connected: {failure_reason(exc)}")
            else:
                report(f"{light.name}: connected")

    async def close(self) -> None:
        """Stop accepting, cancel the commands in progress and wait for them to end, then disconnect every lamp."""
        self._closing = True
        if self._listener is not None:
            self._listener.close()
        handlers = tuple(self._handlers)
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if self._listener is not None:
            await self._listener.wait_closed()
        await self._pool.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:
            writer.close()
            return
        task = asyncio.current_task()
        assert task is not None  # asyncio runs every connection in its own task
        self._handlers.add(task)
        try:
            for reply in await self._replies(reader):
                writer.write(encode_reply(reply))
            await writer.drain()
        except ConnectionError:
            pass  # the client hung up, for example a probe that only checks that the server is there
        finally:
            self._handlers.discard(task)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def _replies(self, reader: asyncio.StreamReader) -> Sequence[ServerReply]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                line = await _request_line(reader)
        except TimeoutError:
            return [Rejected("no request line within the time limit")]
        if line is None:
            return [Rejected("request line too long")]
        return await self._answer_unless_hung_up(line, reader)

    async def _answer_unless_hung_up(self, line: bytes, reader: asyncio.StreamReader) -> Sequence[ServerReply]:
        """The replies to `line`, or none when the client hangs up first: its command is then cancelled, so no lamp
        keeps running a command nobody waits for. A client sends one request line and then only waits."""
        answer = asyncio.create_task(self._answer(line))
        hangup = asyncio.create_task(_until_eof(reader))
        try:
            await asyncio.wait((answer, hangup), return_when=asyncio.FIRST_COMPLETED)
            return answer.result() if answer.done() else []
        finally:
            answer.cancel()
            hangup.cancel()
            await asyncio.gather(answer, hangup, return_exceptions=True)

    async def _answer(self, line: bytes) -> Sequence[ServerReply]:
        try:
            request = decode_request(line)
            command = parse_command(request.arguments, self._table)
        except (WireError, CommandError) as exc:
            return [Rejected(str(exc))]
        if isinstance(command.targets, ScanAll):
            lights = self._lights
        else:
            lights = command.targets
            unserved = [light.name for light in lights if light.address not in self._served]
            if unserved:
                held = ", ".join(light.name for light in self._lights)
                return [Rejected(f"not held by this server: {', '.join(unserved)}; it holds {held}")]
        results = await run_on_lights(lights, command.program, self._pool)
        return lamp_replies(results)


def _prepare_directory(directory: Path) -> None:
    """Create the socket's directory when it is missing, then refuse one that is not a real directory of this user's
    with mode 0700: another user could otherwise reach the socket or replace it. Raises ServerError."""
    try:
        directory.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        status = directory.lstat()
    except OSError as exc:
        raise ServerError(f"cannot use the socket directory {directory}: {exc.strerror or exc}") from exc
    if not stat.S_ISDIR(status.st_mode):
        raise ServerError(f"the socket directory {directory} is a symbolic link or not a directory")
    if status.st_uid != os.getuid():
        raise ServerError(f"the socket directory {directory} belongs to another user")
    if stat.S_IMODE(status.st_mode) != DIRECTORY_MODE:
        raise ServerError(f"the socket directory {directory} must be private to its owner (mode 0700)")


async def _until_eof(reader: asyncio.StreamReader) -> None:
    while await reader.read(_READ_SIZE):
        pass


async def _request_line(reader: asyncio.StreamReader) -> bytes | None:
    """The request line without its newline, or None when it is longer than MAX_REQUEST_BYTES. An overlong line is
    still read to its end, so that closing the connection does not reset it before the client reads the rejection."""
    line = bytearray()
    overlong = False
    while True:
        chunk = await reader.read(_READ_SIZE)
        if not chunk:
            return None if overlong else bytes(line)
        end = chunk.find(b"\n")
        if not overlong:
            line += chunk if end < 0 else chunk[:end]
            overlong = len(line) > MAX_REQUEST_BYTES
        if end >= 0:
            return None if overlong else bytes(line)


async def serve(
    lights: Sequence[Light],
    table: LampTable,
    path: Path,
    stop: asyncio.Event,
    report: Callable[[str], None],
    pool: LampPool | None = None,
) -> None:
    """Serve until `stop` is set, then cancel the commands in progress, close the socket and disconnect every lamp."""
    server = LampServer(lights, table, pool)
    await server.listen(path)
    report(f"listening on {path}")
    warming = asyncio.create_task(server.warm(report))
    try:
        await stop.wait()
    finally:
        warming.cancel()
        await asyncio.gather(warming, return_exceptions=True)
        report("closing the lamps")
        await server.close()


async def _run(lights: Sequence[Light], table: LampTable, path: Path) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stop.set)
    await serve(lights, table, path, stop, lambda text: print(text, flush=True))


def main(argv: Sequence[str] | None = None, table: LampTable | None = None) -> int:
    try:
        lamp_table = load_lamp_table() if table is None else table
    except ConfigError as exc:
        return print_fail(str(exc))
    parser = argparse.ArgumentParser(
        prog="python -m govee_h601e.server",
        description="Hold the lamps' sessions open and run the control CLI's commands on them.",
        parents=[verbose_parent()],
    )
    parser.add_argument(
        "targets",
        nargs="?",
        default="all",
        type=targets_type(lamp_table),
        metavar="TARGETS",
        help="lamp names and/or device addresses to hold; 'all' (the default) is every lamp in the lamp file",
    )
    args = parser.parse_args(argv)
    configure_logging(vars(args).get("verbose", False))
    lights = lamp_table.lights if isinstance(args.targets, ScanAll) else args.targets
    if not lights:
        return print_fail("no lamps to hold: the lamp file names none (see the README)")
    try:
        asyncio.run(_run(lights, lamp_table, socket_path()))
    except ServerError as exc:
        return print_fail(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
