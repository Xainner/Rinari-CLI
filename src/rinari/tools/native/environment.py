"""`environment.errand`: ask another of the owner's environments to do a step there.

On demand and out of the core (plan «Entornos», E6a, D16): it exists in a turn
only when the Engine's host declares other environments it can reach. The
Engine keeps the errand and its host routes it; the call returns at once and
the report wakes the conversation later.
"""

from __future__ import annotations

from rinari.tools.definition import ToolDefinition, ToolErrorCode, ToolErrorInfo, ToolResult

ERRAND_TOOL = "environment.errand"

DESCRIPTION = (
    "Ask another of the owner's environments (the Rinari server, another of their "
    "computers) to do a step there: find or use files on that computer, run what only "
    "exists there. A conversation there gets your instruction and works on it; this call "
    "returns at once, and when the errand ends its report wakes this conversation, so end "
    "your turn instead of waiting. `environment` is its name as listed; `instruction` is "
    "self-contained: what to do, where, and what to report back (the owner's own message "
    "travels with it on its own). To an environment that is offline it waits and starts "
    "when that one connects, where the host can keep it; otherwise it says why it cannot go."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "environment": {"type": "string", "minLength": 1, "maxLength": 128},
        "instruction": {"type": "string", "minLength": 10, "maxLength": 8000},
    },
    "required": ["environment", "instruction"],
    "additionalProperties": False,
}


def _handler(args, ctx):
    host = getattr(ctx, "errand_host", None)
    if host is None:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                ToolErrorCode.UNSUPPORTED,
                "Asking another environment needs the Rinari app or a Rinari server hosting "
                "this conversation, linked to the owner's other environments; it is not "
                "available here.",
            ),
        )
    return host(args, ctx)


def environment_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=ERRAND_TOOL,
            description=DESCRIPTION,
            input_schema=SCHEMA,
            output_schema={"type": "object"},
            handler=_handler,
            namespace="environment",
            always_loaded=False,
            side_effects="communication",
            idempotent=False,
            timeout_ms=150000,
            manifest={"source": "native"},
        )
    ]
