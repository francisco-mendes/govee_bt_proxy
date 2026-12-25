"""Exception types shared by every layer."""


class H601EError(Exception):
    """Base class of the lamp errors."""


class HandshakeError(H601EError):
    """The lamp did not answer a handshake step."""


class NoReplyError(H601EError):
    """The lamp did not answer a request within its timeout."""


class NotConfirmedError(H601EError):
    """The lamp answered the confirming read, but the answer does not show the commanded state."""


class ReplyError(H601EError):
    """A frame from the lamp cannot be decoded: wrong size, unknown type, or a value the reader does not know."""
