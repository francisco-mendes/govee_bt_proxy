"""Exception types shared by every layer. Imports nothing."""


class H601EError(Exception):
    """Base class for errors raised by this package."""


class HandshakeError(H601EError):
    """The lamp did not answer a handshake step."""


class NoReplyError(H601EError):
    """The lamp did not answer a request within its timeout."""


class NotConfirmedError(H601EError):
    """The lamp answered the confirming read, but the answer does not show the commanded state."""


class SceneError(H601EError):
    """A scene cannot be found, loaded, sent, or given the requested speed."""


class ConfigError(H601EError):
    """The lamp file cannot be read, or is not a valid lamp table."""


class CommandError(H601EError):
    """A command line cannot be turned into a command: bad arguments, or a name that does not resolve."""


class WireError(H601EError):
    """A message on the local server socket is malformed, or the connection ended before the replies did."""


class ServerError(H601EError):
    """The lamp server cannot start, for example because another server already listens on its socket."""
