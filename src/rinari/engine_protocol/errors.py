"""Engine Protocol errors: stable machine codes for the desktop client."""

from __future__ import annotations

from typing import Any

from rinari.shared.errors import RinariError

UNKNOWN_METHOD = "UNKNOWN_METHOD"
DUPLICATE_REQUEST_ID = "DUPLICATE_REQUEST_ID"
MALFORMED_REQUEST = "MALFORMED_REQUEST"
BROKEN_FRAME = "BROKEN_FRAME"
INVALID_PARAMS = "INVALID_PARAMS"
PTY_UNSUPPORTED = "PTY_UNSUPPORTED"
TURN_RUNNING = "TURN_RUNNING"
NO_ACTIVE_TURN = "NO_ACTIVE_TURN"
APPROVAL_NOT_FOUND = "APPROVAL_NOT_FOUND"
# The resource changed identity (engine restart or id reuse) after the
# desktop observed it. Re-observe before acting; never retry blindly.
STALE_RESOURCE = "STALE_RESOURCE"
SESSION_CLOSED = "SESSION_CLOSED"
ENGINE_ERROR = "ENGINE_ERROR"
TURN_PREPARATION_TIMEOUT = "TURN_PREPARATION_TIMEOUT"
# The answer exists but would not fit one protocol line (frames.MAX_FRAME_BYTES).
RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"
# Rinari Agency: the conversation's agent spent its daily budget, or was archived.
AGENT_OVER_BUDGET = "AGENT_OVER_BUDGET"
AGENT_ARCHIVED = "AGENT_ARCHIVED"
# Presencia is turned off: only the owner's own typing starts a turn in her
# conversation (a channel message or an automation does not).
PRESENCE_OFF = "PRESENCE_OFF"


class EngineProtocolError(Exception):
    """A protocol-level failure with a stable machine code."""

    def __init__(
        self,
        code: str,
        message: str,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}


def from_rinari_error(err: RinariError) -> EngineProtocolError:
    """Map harness errors to protocol errors via their stable machine codes."""
    details: dict[str, Any] = {}
    if getattr(err, "hint", None):
        details["hint"] = err.hint
    error_details = getattr(err, "details", None)
    if isinstance(error_details, dict):
        details.update(error_details)
    return EngineProtocolError(
        code=err.machine_code,
        message=err.message,
        retryable=bool(getattr(err, "retryable", False)),
        details=details,
    )
