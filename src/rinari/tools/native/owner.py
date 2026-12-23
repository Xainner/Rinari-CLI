"""`owner.deliver`: text and files to the owner's own chat (owner_delivery_v1).

It exists in every environment and goes through the Engine's ChannelBroker to
the host, which picks the owner's private chat on the platform asked for
(never a group or anyone else). When the host cannot reach a chat, the result
says why and where it can be done: the model explains it instead of failing
blind (plan «Entornos», section 5).
"""

from __future__ import annotations

from rinari.tools.definition import ToolDefinition, ToolErrorCode, ToolErrorInfo, ToolResult

OWNER_TOOL = "owner.deliver"
OWNER_CHANNELS = ("telegram", "discord", "whatsapp", "last")
MAX_DELIVERY_FILES = 5

DESCRIPTION = (
    "Send text and files to the owner's own chat on Telegram, Discord or WhatsApp "
    "(their private chat with the bot, never a group or anyone else). Use it when the "
    "owner asks to leave or send something there («déjamelo en Telegram»), from any "
    "conversation. `channel` is the platform they named; `last` (default) is the chat "
    "they used last. `files` are artifact:// URIs or paths of files in this "
    "conversation's folders (at most 5). Returns where it went, or why it cannot go "
    "from here; on an uncertain delivery do not resend without asking."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "channel": {"type": "string", "enum": list(OWNER_CHANNELS)},
        "text": {"type": "string", "minLength": 1, "maxLength": 4000},
        "files": {
            "type": "array",
            "maxItems": MAX_DELIVERY_FILES,
            "items": {"type": "string", "minLength": 1, "maxLength": 2048},
        },
    },
    "additionalProperties": False,
}


def _handler(args, ctx):
    host = getattr(ctx, "owner_host", None)
    if host is None:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                ToolErrorCode.UNSUPPORTED,
                "Delivering to the owner's chat needs the Rinari app or a Rinari server "
                "hosting this conversation; it is not available here.",
            ),
        )
    return host(args, ctx)


def owner_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=OWNER_TOOL,
            ways=(("text",), ("files",)),
            description=DESCRIPTION,
            input_schema=SCHEMA,
            output_schema={"type": "object"},
            handler=_handler,
            namespace="owner",
            always_loaded=False,
            side_effects="communication",
            idempotent=False,
            timeout_ms=150000,
            manifest={"source": "native"},
        )
    ]
