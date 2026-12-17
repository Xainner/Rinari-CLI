"""Channel capabilities are supplied by the trusted host, never by model arguments.

The first three exist in every channel turn. The native ones (buttons, edits,
reactions, polls, what the chat can show) come from the owner's chat app and
reach the model only when the host's binding grants them
(``channel_native_tools_v1``). All are on demand: the turn's prompt names
them, and the model loads them by name.
"""

from rinari.tools.definition import ToolDefinition

_MESSAGE_REF = {"type": "string", "minLength": 1, "maxLength": 128}
_BUTTONS = {
    "type": "array",
    "maxItems": 10,
    "items": {
        "type": "object",
        "required": ["label"],
        "properties": {
            "label": {"type": "string", "minLength": 1, "maxLength": 60},
            "value": {"type": "string", "minLength": 1, "maxLength": 1000},
        },
        "additionalProperties": False,
    },
}

BASE = {
    "channel.send_attachment": (
        "Send a current-session artifact to the originating conversation. Import an existing "
        "file first with artifact.import. Never regenerate a file to retry delivery. "
        "voice=true sends an audio (audio.speak makes one) as a voice note.",
        {
            "uri": {"type": "string"},
            "caption": {"type": "string", "maxLength": 2000},
            "voice": {"type": "boolean"},
        },
        ["uri"],
        "communication",
    ),
    "channel.reply": (
        "Quote a message in the originating conversation. Do not duplicate the final answer.",
        {
            "text": {"type": "string", "maxLength": 16000},
            "message_id": {"type": "string", "maxLength": 512},
        },
        ["text"],
        "communication",
    ),
    "channel.delivery_get": (
        "Check a prior delivery after timeout; uncertainty is not permission to resend.",
        {"delivery_id": {"type": "string", "maxLength": 128}},
        ["delivery_id"],
        "none",
    ),
}

NATIVE = {
    "channel.info": (
        "What the owner's chat app (Telegram, WhatsApp or Discord) can show natively "
        "and its limits, plus `current_message`, the ref of the owner's message that "
        "started this turn. Call it before using the other channel tools if unsure.",
        {},
        [],
        "none",
    ),
    "channel.send": (
        "Send a message to the owner's chat now, with native buttons when useful: "
        "each button's `value` (or its label) comes back to you as the owner's next "
        "message, so use them for quick choices instead of asking to type. "
        "`reply_to` quotes a message ref. Returns the new message's ref. "
        "The final answer is delivered by the host: do not repeat it here.",
        {
            "text": {"type": "string", "minLength": 1, "maxLength": 4000},
            "buttons": _BUTTONS,
            "reply_to": _MESSAGE_REF,
        },
        ["text"],
        "communication",
    ),
    "channel.edit": (
        "Replace the text (and buttons) of a message you sent with channel.send or "
        "channel.poll in this conversation, for example to update progress.",
        {
            "message_ref": _MESSAGE_REF,
            "text": {"type": "string", "minLength": 1, "maxLength": 4000},
            "buttons": _BUTTONS,
        },
        ["message_ref", "text"],
        "communication",
    ),
    "channel.react": (
        "React with one emoji to a message (by default the owner's message that "
        "started this turn); an empty emoji removes your reaction.",
        {
            "emoji": {"type": "string", "maxLength": 16},
            "message_ref": _MESSAGE_REF,
        },
        ["emoji"],
        "communication",
    ),
    "channel.poll": (
        "Send a native poll to the owner's chat. Their vote comes back to you as "
        "their next message. Use it for choosing among options, several at once "
        "with `multiple`.",
        {
            "question": {"type": "string", "minLength": 1, "maxLength": 255},
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 10,
                "items": {"type": "string", "minLength": 1, "maxLength": 100},
            },
            "multiple": {"type": "boolean"},
        },
        ["question", "options"],
        "communication",
    ),
}

#: Every capability a channel binding may grant.
CAPABILITIES = frozenset(BASE) | frozenset(NATIVE)


def channel_tools(host, granted=None):
    """The channel tools of a turn; native ones only when the binding grants them."""
    granted = set(granted) if granted is not None else set(BASE)
    definitions = {**BASE, **{name: item for name, item in NATIVE.items() if name in granted}}
    return [
        ToolDefinition(
            name=name,
            description=description,
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            output_schema={"type": "object"},
            handler=lambda args, ctx, name=name: host(name, args, ctx),
            namespace="channel",
            always_loaded=False,
            side_effects=effects,
            idempotent=False,
            timeout_ms=120000,
            manifest={"source": "channel"},
        )
        for name, (description, properties, required, effects) in definitions.items()
    ]
