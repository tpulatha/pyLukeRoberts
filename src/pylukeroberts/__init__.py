"""Control Luke Roberts lamps over Bluetooth Low Energy."""

from __future__ import annotations

import warnings
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from .exceptions import (
    LukeRobertsBadCommandError,
    LukeRobertsConnectionError,
    LukeRobertsDuplicateError,
    LukeRobertsError,
    LukeRobertsForbiddenError,
    LukeRobertsInvalidIdError,
    LukeRobertsInvalidParametersError,
    LukeRobertsInvalidVersionError,
    LukeRobertsResponseError,
)
from .pylukeroberts import (
    Downlight,
    LampInfo,
    LampState,
    LuvoLamp,
    Scene,
    Uplight,
    discover_lamps,
    find_lamp,
)

try:
    __version__ = version("pylukeroberts")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0.0.0"

__all__ = [
    "Downlight",
    "LampInfo",
    "LampState",
    "LukeRobertsBadCommandError",
    "LukeRobertsConnectionError",
    "LukeRobertsDuplicateError",
    "LukeRobertsError",
    "LukeRobertsForbiddenError",
    "LukeRobertsInvalidIdError",
    "LukeRobertsInvalidParametersError",
    "LukeRobertsInvalidVersionError",
    "LukeRobertsResponseError",
    "LuvoLamp",
    "Scene",
    "Uplight",
    "discover_lamps",
    "find_lamp",
]


def __getattr__(name: str) -> Any:
    if name == "LUVOLAMP":
        warnings.warn(
            "LUVOLAMP is deprecated, use LuvoLamp", DeprecationWarning, stacklevel=2
        )
        return LuvoLamp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
