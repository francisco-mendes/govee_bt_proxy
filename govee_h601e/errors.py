"""Exception types shared by every layer. Imports nothing."""


class H601EError(Exception):
    """Base class for errors raised by this package."""


class HandshakeError(H601EError):
    """The lamp did not answer a handshake step."""


class NoReplyError(H601EError):
    """The lamp did not echo a request within its timeout."""


class SceneError(H601EError):
    """A scene cannot be found, sent, or given the requested speed."""
