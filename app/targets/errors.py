class TargetSessionError(Exception):
    """Base error for target-session failures."""


class TargetTimeoutError(TargetSessionError):
    """The target request exceeded its configured deadline."""


class TargetUnavailableError(TargetSessionError):
    """The target endpoint was unavailable."""


class TargetProtocolError(TargetSessionError):
    """The target response did not match the adapter protocol."""


class TargetSessionStateError(TargetSessionError):
    """A target lifecycle operation was called in an invalid state."""
