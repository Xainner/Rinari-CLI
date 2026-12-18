"""Tools to reach the owner's other environments, on demand and out of the core.

- `environment.errand`: ask another of the owner's environments to do a step
  there (plan «Entornos», E6a, D16). It exists in a turn only when the Engine's
  host declares other environments it can reach. The Engine keeps the errand
  and its host routes it; the call returns at once and the report wakes the
  conversation later.
- `environment.use`: Presencia, living on a server, runs one of her tools on a
  computer whose owner lets her use it directly (idea-presencia §7.2, RC-17).
  It exists only in her conversation, when such a computer is declared; the
  call waits for the result.
"""

from __future__ import annotations

from rinari.tools.definition import ToolDefinition, ToolErrorCode, ToolErrorInfo, ToolResult

ERRAND_TOOL = "environment.errand"
USE_TOOL = "environment.use"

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


USE_DESCRIPTION = (
    "Run one of your tools on another of the owner's computers that lets you use it "
    "directly (marked «direct» in the environments listed), as if you lived there: its "
    "files, its terminal, git, documents, its browser and its desktop. `environment` is its "
    "name as listed; `tool` is the exact tool name (fs.read, shell.exec, browser.open, "
    "desktop.snapshot, ...) and `arguments` its arguments, following that tool's schema "
    "(paths are that computer's). The call waits for the result and returns what the tool "
    "returned there. That computer's permissions apply: what is irreversible asks the "
    "owner. For a whole task there, or a computer that is offline, use environment.errand."
)
USE_SCHEMA = {
    "type": "object",
    "properties": {
        "environment": {"type": "string", "minLength": 1, "maxLength": 128},
        "tool": {"type": "string", "minLength": 3, "maxLength": 128},
        "arguments": {"type": "object"},
    },
    "required": ["environment", "tool", "arguments"],
    "additionalProperties": False,
}


# Why a turn has no `direct_host` (DirectUse.refusal), in the words the model
# hears (2026-12 review, 2). One fixed text could not say which condition
# failed, so the model could not tell the owner what to change.
NOT_PRESENCE = "not_presence"
IN_ERRAND = "in_errand"
REMOTE_TARGET = "remote_target"
NO_COMPUTER = "no_computer"
SUBAGENT = "subagent"
DIRECT_REFUSALS = {
    NOT_PRESENCE: (
        "Using another computer directly is only for Presencia's own conversation, and this "
        "conversation is not hers."
    ),
    IN_ERRAND: (
        "This turn does an errand for another environment, and an errand does not use "
        "another computer directly."
    ),
    REMOTE_TARGET: (
        "This turn works on a remote destination over SSH, where using another computer "
        "directly is not offered."
    ),
    NO_COMPUTER: (
        "No computer of the owner lets you use it directly now: the owner turns on «Allow "
        "Rinari to use this computer from your server» in that computer's Settings."
    ),
    SUBAGENT: (
        "A sub-agent does not use other computers directly; the conversation that started it can."
    ),
}
DIRECT_UNAVAILABLE = (
    "Using another computer directly needs Presencia living on a Rinari server and a "
    "computer whose owner allowed it; it is not available here."
)
ERRAND_UNAVAILABLE = (
    "Asking another environment needs the Rinari app or a Rinari server hosting this "
    "conversation, linked to the owner's other environments; it is not available here."
)


def direct_use_unavailable(ctx, refusal: str | None = None) -> str:
    """Why environment.use cannot run in this turn, and what can (errands) if anything.

    `refusal` replaces the turn's own reason (`ctx.direct_refusal`).
    """
    code = refusal if refusal is not None else getattr(ctx, "direct_refusal", "") or ""
    reason = DIRECT_REFUSALS.get(code, DIRECT_UNAVAILABLE)
    if getattr(ctx, "errand_host", None) is not None:
        reason += f" For a step on another of the owner's environments, use {ERRAND_TOOL}."
    return reason


def _use_handler(args, ctx):
    host = getattr(ctx, "direct_host", None)
    if host is None:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(ToolErrorCode.UNSUPPORTED, direct_use_unavailable(ctx)),
        )
    return host(args, ctx)


def _handler(args, ctx):
    host = getattr(ctx, "errand_host", None)
    if host is None:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(ToolErrorCode.UNSUPPORTED, ERRAND_UNAVAILABLE),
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
        ),
        ToolDefinition(
            name=USE_TOOL,
            description=USE_DESCRIPTION,
            input_schema=USE_SCHEMA,
            output_schema={"type": "object"},
            handler=_use_handler,
            namespace="environment",
            always_loaded=False,
            # What it does there is that computer's to weigh (its policy asks there).
            side_effects="remote-reversible",
            idempotent=False,
            # The computer's own tool limits apply there; this bounds the wait here.
            timeout_ms=660000,
            manifest={"source": "native"},
        ),
    ]
