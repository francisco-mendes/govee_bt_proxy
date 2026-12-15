"""The control CLI's side of the local socket: hand a command to a running lamp server and collect its replies."""

import asyncio
import contextlib
import os
import socket
import struct
from collections.abc import Sequence
from pathlib import Path

from .errors import WireError
from .wire import Request, ServerReply, decode_reply, encode_request

_CREDENTIALS = struct.Struct("3i")  # struct ucred on Linux: pid, uid, gid


def _peer_uid(writer: asyncio.StreamWriter) -> int:
    """The uid of the process at the other end of a connected Unix socket."""
    sock = writer.get_extra_info("socket")
    _pid, uid, _gid = _CREDENTIALS.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _CREDENTIALS.size))
    return uid


async def _open(path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the socket at `path`. Raises FileNotFoundError or ConnectionRefusedError when nobody listens there,
    and WireError when the socket is not ours: another user owns it, or its server runs as another user."""
    try:
        reader, writer = await asyncio.open_unix_connection(str(path))
    except PermissionError as exc:
        raise WireError(f"permission denied on the lamp server socket {path}") from exc
    except (FileNotFoundError, ConnectionRefusedError):
        raise
    except OSError as exc:
        raise WireError(f"cannot reach the lamp server socket {path}: {exc.strerror or exc}") from exc
    if _peer_uid(writer) != os.getuid():
        writer.close()
        raise WireError(f"the lamp server on {path} runs as another user; refusing to send it commands")
    return reader, writer


async def is_listening(path: Path) -> bool:
    """True when a server accepts connections at `path`. A socket file nobody listens on is not a server."""
    try:
        _reader, writer = await _open(path)
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()
    return True


async def send(arguments: Sequence[str], path: Path) -> tuple[ServerReply, ...] | None:
    """Run the command on the server at `path` and return its replies, or None when no server is listening there.

    Raises WireError when the server's answer is malformed or ends without a reply, or when the socket is not ours.
    """
    try:
        reader, writer = await _open(path)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    try:
        writer.write(encode_request(Request(tuple(arguments))))
        await writer.drain()
        replies = tuple([decode_reply(line) async for line in reader])
    except ConnectionError as exc:
        raise WireError(f"the server closed the connection: {exc}") from exc
    except ValueError as exc:  # the stream refuses a line longer than its limit
        raise WireError(f"the server's reply is too long: {exc}") from exc
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()
    if not replies:
        raise WireError("the server closed the connection without a reply")
    return replies
