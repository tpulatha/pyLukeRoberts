"""Exceptions raised by pylukeroberts."""

from __future__ import annotations

from .const import (
    STATUS_BAD_COMMAND,
    STATUS_FILTERED_DUPLICATE,
    STATUS_FORBIDDEN,
    STATUS_INVALID_ID,
    STATUS_INVALID_PARAMETERS,
    STATUS_INVALID_VERSION,
)


class LukeRobertsError(Exception):
    """Base class for all pylukeroberts errors."""


class LukeRobertsConnectionError(LukeRobertsError):
    """The lamp could not be reached or the BLE operation failed or timed out."""


class LukeRobertsResponseError(LukeRobertsError):
    """The lamp answered a command with a non-success status code."""

    def __init__(self, status: int, message: str | None = None) -> None:
        self.status = status
        super().__init__(
            message or f"Lamp rejected the command with status 0x{status:02x}"
        )


class LukeRobertsForbiddenError(LukeRobertsResponseError):
    """Status FC: a Bluetooth security code is set in the Luke Roberts app."""


class LukeRobertsInvalidIdError(LukeRobertsResponseError):
    """Status 84: the scene id does not exist."""


class LukeRobertsInvalidParametersError(LukeRobertsResponseError):
    """Status 81: the command parameters were rejected."""


class LukeRobertsInvalidVersionError(LukeRobertsResponseError):
    """Status 87: the lamp firmware does not support this API version."""


class LukeRobertsBadCommandError(LukeRobertsResponseError):
    """Status BC: the lamp does not know this command."""


class LukeRobertsDuplicateError(LukeRobertsResponseError):
    """Status 88: the command was filtered by the deduplication buffer."""


_STATUS_EXCEPTIONS: dict[int, type[LukeRobertsResponseError]] = {
    STATUS_FORBIDDEN: LukeRobertsForbiddenError,
    STATUS_INVALID_ID: LukeRobertsInvalidIdError,
    STATUS_INVALID_PARAMETERS: LukeRobertsInvalidParametersError,
    STATUS_INVALID_VERSION: LukeRobertsInvalidVersionError,
    STATUS_BAD_COMMAND: LukeRobertsBadCommandError,
    STATUS_FILTERED_DUPLICATE: LukeRobertsDuplicateError,
}


def error_for_status(status: int) -> LukeRobertsResponseError:
    """Return the exception matching a response status code."""
    return _STATUS_EXCEPTIONS.get(status, LukeRobertsResponseError)(status)
