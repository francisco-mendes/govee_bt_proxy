"""The messages on the local socket between the control CLI and a running lamp server. Pure: no sockets here.

One message is one line of JSON. The client sends one Request. The server answers with one LampReply per lamp, or
with one Rejected when it could not run the command at all, and then closes the connection.
"""

import json
from dataclasses import dataclass
from typing import Any

from .errors import WireError


@dataclass(frozen=True)
class Request:
    """The command-line arguments of one control command, target first, exactly as the user typed them."""

    arguments: tuple[str, ...]


@dataclass(frozen=True)
class LampReply:
    """One lamp's outcome. `reason` is None when the command succeeded on that lamp."""

    lamp: str
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None


@dataclass(frozen=True)
class Rejected:
    """The server could not run the command on any lamp."""

    message: str


ServerReply = LampReply | Rejected


def _line(document: dict[str, Any]) -> bytes:
    return json.dumps(document, separators=(",", ":")).encode("utf-8") + b"\n"


def _document(line: bytes) -> dict[str, Any]:
    try:
        document = json.loads(line)
    except (ValueError, RecursionError) as exc:  # RecursionError: nested deeper than the parser allows
        raise WireError(f"malformed message: {exc}") from exc
    if not isinstance(document, dict):
        raise WireError(f"a message must be a JSON object, got {type(document).__name__}")
    return document


def encode_request(request: Request) -> bytes:
    return _line({"arguments": list(request.arguments)})


def decode_request(line: bytes) -> Request:
    arguments = _document(line).get("arguments")
    if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
        raise WireError("a request needs 'arguments': a list of strings")
    return Request(tuple(arguments))


def encode_reply(reply: ServerReply) -> bytes:
    if isinstance(reply, Rejected):
        return _line({"rejected": reply.message})
    return _line({"lamp": reply.lamp, "reason": reply.reason})


def decode_reply(line: bytes) -> ServerReply:
    document = _document(line)
    if "rejected" in document:
        message = document["rejected"]
        if not isinstance(message, str):
            raise WireError("'rejected' must be a string")
        return Rejected(message)
    lamp, reason = document.get("lamp"), document.get("reason")
    if not isinstance(lamp, str) or not (reason is None or isinstance(reason, str)):
        raise WireError("a lamp reply needs 'lamp': a string and 'reason': a string or null")
    return LampReply(lamp, reason)
