"""`chat.*`: Presencia's hands on the owner's chats (plan 0.4.6 §9.2).

Only the Presencia conversation has them: the host (`ToolContext`
`presence_host`, `engine_protocol.chat_hands.ChatHands`) is bound to her turn,
never to an argument. They are on demand: `capability.search` finds them and
her prompt says they exist.
"""

from __future__ import annotations

from typing import Any

from rinari.tools.definition import (
    RISK_LOW,
    RISK_MEDIUM,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

PROJECTS_DESCRIPTION = (
    "List the owner's projects (id, name, folder), to choose where chat.open opens a chat. "
    "query filters by name or folder."
)
OPEN_DESCRIPTION = (
    "Open a new chat for the owner (a normal chat, not a child) and start it with your "
    "message: a separate piece of work («arregla el login del panel»). project: a project "
    "id, name or folder from chat.projects; without it, a loose chat. message must be "
    "self-contained: what, where, how to check it is done. model: the model it runs on when "
    "the owner names one (an alias or id from rinari.status with include_models; provider "
    "too when the alias is on more than one); without it, the owner's default model. It is "
    "watched: its report wakes you here when its turn ends, so end your turn instead of "
    "waiting (watch: false to skip that)."
)
SEND_DESCRIPTION = (
    "Write to one of the owner's chats (session_id from rinari.sessions): more work, a "
    "correction, an answer it needs. If it is working, the message joins its running turn "
    "like one the owner writes (when: after waits for that turn to end instead); otherwise "
    "it starts a turn. Watched like chat.open. The chat sees it as a message from you, not "
    "from the owner."
)
STOP_DESCRIPTION = "Stop the turn a chat is running. Its report does not wake you."
WATCH_DESCRIPTION = (
    "Be told here when the turn a chat is running ends («avísame cuando acabe»): its report "
    "wakes you, so end your turn instead of waiting. stop: true stops watching it."
)

_SESSION = {"type": "string", "minLength": 1, "maxLength": 128}
_MESSAGE = {"type": "string", "minLength": 1, "maxLength": 8000}


def _run(host: Any, tool: str, args: dict[str, Any], ctx: Any) -> ToolResult:
    from rinari.engine_protocol.errors import EngineProtocolError
    from rinari.shared.errors import ConflictError, NotFoundError, RinariError

    try:
        return ToolResult(ok=True, data=host(tool, args or {}, ctx))
    except NotFoundError as exc:
        code, message = ToolErrorCode.NOT_FOUND, _with_hint(exc)
    except ConflictError as exc:
        code, message = ToolErrorCode.RESOURCE_EXHAUSTED, _with_hint(exc)
    except RinariError as exc:
        code, message = ToolErrorCode.INVALID_ARGUMENT, _with_hint(exc)
    except EngineProtocolError as exc:
        code, message = ToolErrorCode.DEPENDENCY_ERROR, exc.message
    return ToolResult(ok=False, error=ToolErrorInfo(code=code, message=message, retryable=False))


def _with_hint(exc: Exception) -> str:
    """The message and its hint: «Known models: …» is what lets her fix the call."""
    hint = getattr(exc, "hint", None)
    return f"{exc} ({hint})" if hint else str(exc)


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    host: Any,
    *,
    acts: bool,
) -> ToolDefinition:
    capability = "agent.delegate" if acts else "state.read"
    return ToolDefinition(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": required,
            "properties": properties,
        },
        risk=RISK_MEDIUM if acts else RISK_LOW,
        side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE if acts else SIDE_EFFECT_NONE,
        idempotent=not acts,
        handler=lambda args, ctx: _run(host, name, args, ctx),
        classify=lambda _args: ClassifiedAction(capability),
        capabilities=(capability,),
        namespace="chat",
        always_loaded=False,
        timeout_ms=120_000 if acts else 30_000,
        manifest={"source": "presence"},
    )


def chat_hand_tools(host: Any) -> list[ToolDefinition]:
    return [
        _tool(
            "chat.projects",
            PROJECTS_DESCRIPTION,
            {"query": {"type": "string", "maxLength": 200}},
            [],
            host,
            acts=False,
        ),
        _tool(
            "chat.open",
            OPEN_DESCRIPTION,
            {
                "title": {"type": "string", "minLength": 3, "maxLength": 80},
                "message": _MESSAGE,
                "project": {"type": "string", "maxLength": 1000},
                "model": {"type": "string", "minLength": 1, "maxLength": 200},
                "provider": {"type": "string", "minLength": 1, "maxLength": 200},
                "watch": {"type": "boolean"},
            },
            ["title", "message"],
            host,
            acts=True,
        ),
        _tool(
            "chat.send",
            SEND_DESCRIPTION,
            {
                "session_id": _SESSION,
                "message": _MESSAGE,
                "when": {"type": "string", "enum": ["now", "after"]},
                "watch": {"type": "boolean"},
            },
            ["session_id", "message"],
            host,
            acts=True,
        ),
        _tool(
            "chat.stop", STOP_DESCRIPTION, {"session_id": _SESSION}, ["session_id"], host, acts=True
        ),
        _tool(
            "chat.watch",
            WATCH_DESCRIPTION,
            {"session_id": _SESSION, "stop": {"type": "boolean"}},
            ["session_id"],
            host,
            acts=False,
        ),
    ]


__all__ = ["chat_hand_tools"]
