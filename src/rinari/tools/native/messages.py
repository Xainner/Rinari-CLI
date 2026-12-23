"""`messages.*`: «Rinari atiende tus mensajes» (plan 0.4.6 §11.2).

Only Presencia's conversation has them (the host is hers, like `orders.*`).
They are on demand: her prompt says they exist, and the turns the desk starts
load them. Sending itself goes through the page (her browser tools) or the
connector's own tools; these say what the rule is, keep what she proposes for
the owner, and record what she sent.
"""

from __future__ import annotations

from typing import Any

from rinari.presence_messages import EVERY_MINUTES, MODES, UNKNOWN
from rinari.tools.definition import ToolDefinition
from rinari.tools.native.autonomy import _tool

SETUP_DESCRIPTION = (
    "What you watch for the owner and how you answer. action list shows the inboxes and "
    "rules. Only from the owner's own message: add_inbox (inbox: name and url of a web "
    "messenger page kept open in your browser, or kind connector with server, tool, arguments "
    "and every_minutes, a connector tool that lists messages), remove_inbox (id), set_rule "
    "(rule: who is a person, a group with group true, or * for everyone else; inbox_id or none "
    "for every inbox; mode nothing, notify, propose or auto; instructions optional; until an "
    "ISO time for a rule that lapses, like «until 18:00, say I am in a meeting»), remove_rule "
    "(id), set_unknown (unknown: nothing, or judge to tell the owner about strangers only when "
    "it looks important)."
)
CHECK_DESCRIPTION = (
    "The owner's rule for someone who wrote in an inbox: mode nothing, notify, judge, propose "
    "or auto, its instructions, and may_send (true only for auto while you have not answered "
    "that person too many times on your own this hour). Check before answering anyone. With "
    "proposal_id, right before sending an approved reply: ready says whether the conversation "
    "open in your tab (target_id) is the one it was approved for; send only when it is true, "
    "and otherwise do what it says."
)
PROPOSE_DESCRIPTION = (
    "Leave a reply for the owner to approve: who it answers, incoming (the message, in short), "
    "text (the reply, as the owner would write it to that person), target_id (the tab with "
    "that conversation). The owner sends it as is, changes it or discards it; when they send "
    "it you are woken to send exactly that. Never send a proposed reply yourself before that."
)
SENT_DESCRIPTION = (
    "Record a reply you sent: who, text, inbox_id, or proposal_id for one you proposed that the "
    "owner approved (in the panel, or in their own message to you). "
    "failed: true with error when it could not be sent."
)

_ID = {"type": "string", "minLength": 1, "maxLength": 64}
#: Her tab, as the browser tools name it.
_TAB = {"type": "string", "minLength": 1, "maxLength": 200}
_WHO = {"type": "string", "minLength": 1, "maxLength": 120}
_TEXT = {"type": "string", "minLength": 1, "maxLength": 2000}
_SHORT = {"type": "string", "maxLength": 600}
_INBOX = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "maxLength": 60},
        "kind": {"type": "string", "enum": ["browser", "connector"]},
        "url": {"type": "string", "maxLength": 500},
        "server": {"type": "string", "maxLength": 120},
        "tool": {"type": "string", "maxLength": 120},
        "arguments": {"type": "object"},
        "every_minutes": {"type": "integer", "enum": list(EVERY_MINUTES)},
    },
}
_RULE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["who", "mode"],
    "properties": {
        "id": _ID,
        "who": _WHO,
        "group": {"type": "boolean"},
        "inbox_id": {"type": ["string", "null"], "maxLength": 64},
        "mode": {"type": "string", "enum": list(MODES)},
        "instructions": {"type": "string", "maxLength": 600},
        "until": {"type": ["string", "null"], "maxLength": 40},
    },
}


def message_tools(host: Any) -> list[ToolDefinition]:
    return [
        _tool(
            "messages.setup",
            "messages",
            SETUP_DESCRIPTION,
            {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "add_inbox",
                        "remove_inbox",
                        "set_rule",
                        "remove_rule",
                        "set_unknown",
                    ],
                },
                "inbox": _INBOX,
                "rule": _RULE,
                "id": _ID,
                "unknown": {"type": "string", "enum": list(UNKNOWN)},
            },
            ["action"],
            host,
            acts=True,
        ),
        _tool(
            "messages.check",
            "messages",
            CHECK_DESCRIPTION,
            {
                "inbox_id": _ID,
                "who": _WHO,
                "group": {"type": "boolean"},
                "proposal_id": _ID,
                "target_id": _TAB,
            },
            ["inbox_id", "who"],
            host,
            acts=False,
        ),
        _tool(
            "messages.propose",
            "messages",
            PROPOSE_DESCRIPTION,
            {
                "inbox_id": _ID,
                "who": _WHO,
                "group": {"type": "boolean"},
                "thread": {"type": "string", "maxLength": 200},
                "incoming": _SHORT,
                "text": _TEXT,
                "target_id": _TAB,
            },
            ["inbox_id", "who", "text"],
            host,
            acts=True,
        ),
        _tool(
            "messages.sent",
            "messages",
            SENT_DESCRIPTION,
            {
                "proposal_id": _ID,
                "inbox_id": _ID,
                "who": _WHO,
                "group": {"type": "boolean"},
                "thread": {"type": "string", "maxLength": 200},
                "incoming": _SHORT,
                "text": _TEXT,
                "failed": {"type": "boolean"},
                "error": {"type": "string", "maxLength": 300},
                "target_id": _TAB,
            },
            [],
            host,
            acts=True,
            ways=(("proposal_id",), ("inbox_id", "who", "text")),
        ),
    ]


__all__ = ["message_tools"]
