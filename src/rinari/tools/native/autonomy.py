"""`orders.*` and `autonomy.*`: Presencia's standing orders and her brake
(idea-presencia.md §5, phase 4).

Only her conversation has them: the host (`ToolContext` `presence_host`,
`engine_protocol.autonomy.Autonomy`) is bound to her turn. They are on
demand; her prompt says they exist, and `autonomy.note` is loaded in the
turns she starts on her own.
"""

from __future__ import annotations

from typing import Any

from rinari.engine_protocol.autonomy import ATTENTION, CATEGORIES
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolDefinition,
)
from rinari.tools.native.chat_hands import _run

CREATE_DESCRIPTION = (
    "Make a standing order from what the owner asked you to keep an eye on or to do when "
    "something happens («cuando falle un chat, mira por qué», «avísame si se cae un "
    "conector»). It wakes you here when an event of its categories comes in containing all "
    "its words. categories: chat_finished, chat_failed, chat_waiting (a chat waits for an "
    "approval or an answer), schedule (a scheduled task ended, well or not, or waits for "
    "them), channel, repo, agency, system (connectors, models, usage limits), proposals. "
    "words: a few words that must appear (a project, a server); "
    "leave them out to take every event of the categories. text: the order in the owner's "
    "words. Only from the owner's own message. Timed work («cada mañana») is a scheduled "
    "task in this conversation (schedule.propose), not an order."
)
LIST_DESCRIPTION = "List the owner's standing orders, active and paused."
UPDATE_DESCRIPTION = (
    "Change a standing order: status (active or paused), text, categories or words. "
    "Outside the owner's own message you can only pause one."
)
CANCEL_DESCRIPTION = "Remove a standing order the owner no longer wants."
NOTE_DESCRIPTION = (
    "Tell the owner, in one line in their language (summary): attention now (a system notice "
    "right away), later (kept for when they are back) or log (nothing worth telling). Close "
    "every turn you started on your own with it. From any other turn, use it when the owner "
    "asked to be told («avísame cuando…») or something cannot wait."
)
PAUSE_DESCRIPTION = (
    "Stop acting on your own when the owner tells you to («para», «no hagas nada solo»): "
    "nothing wakes you until they turn it back on. paused: false turns it back on, only "
    "when the owner asks in their own message."
)

_ID = {"type": "string", "minLength": 1, "maxLength": 64}
_TEXT = {"type": "string", "minLength": 3, "maxLength": 500}
_CATEGORIES = {
    "type": "array",
    "items": {"type": "string", "enum": list(CATEGORIES)},
    "minItems": 1,
    "maxItems": len(CATEGORIES),
}
_WORDS = {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 8}


def _tool(
    name: str,
    namespace: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    host: Any,
    *,
    acts: bool,
    ways: tuple[tuple[str, ...], ...] = (),
) -> ToolDefinition:
    capability = "agent.delegate" if acts else "state.read"
    return ToolDefinition(
        name=name,
        ways=ways,
        description=description,
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": required,
            "properties": properties,
        },
        risk=RISK_LOW,
        side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE if acts else SIDE_EFFECT_NONE,
        idempotent=not acts,
        handler=lambda args, ctx: _run(host, name, args, ctx),
        classify=lambda _args: ClassifiedAction(capability),
        capabilities=(capability,),
        namespace=namespace,
        always_loaded=False,
        timeout_ms=30_000,
        manifest={"source": "presence"},
    )


def autonomy_tools(host: Any) -> list[ToolDefinition]:
    return [
        _tool(
            "orders.create",
            "orders",
            CREATE_DESCRIPTION,
            {"text": _TEXT, "categories": _CATEGORIES, "words": _WORDS},
            ["text", "categories"],
            host,
            acts=True,
        ),
        _tool("orders.list", "orders", LIST_DESCRIPTION, {}, [], host, acts=False),
        _tool(
            "orders.update",
            "orders",
            UPDATE_DESCRIPTION,
            {
                "id": _ID,
                "status": {"type": "string", "enum": ["active", "paused"]},
                "text": _TEXT,
                "categories": _CATEGORIES,
                "words": _WORDS,
            },
            ["id"],
            host,
            acts=True,
        ),
        _tool("orders.cancel", "orders", CANCEL_DESCRIPTION, {"id": _ID}, ["id"], host, acts=True),
        _tool(
            "autonomy.note",
            "autonomy",
            NOTE_DESCRIPTION,
            {
                "attention": {"type": "string", "enum": list(ATTENTION)},
                "summary": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            ["attention", "summary"],
            host,
            acts=False,
        ),
        _tool(
            "autonomy.pause",
            "autonomy",
            PAUSE_DESCRIPTION,
            {"paused": {"type": "boolean"}},
            [],
            host,
            acts=True,
        ),
    ]


__all__ = ["autonomy_tools"]
