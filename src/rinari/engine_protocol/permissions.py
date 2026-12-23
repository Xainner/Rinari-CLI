"""What a conversation was allowed («in this conversation»), to see and take back.

Project grants (permission.grants.*), a scheduled task's and a connector's keep
their own management: a run of a task lists what the task gave it, and taking
it back there does not change the task.
"""

from __future__ import annotations

from typing import Any

from rinari.engine_protocol.messages import event
from rinari.policy.operations import coverage, reaches_children
from rinari.policy.session_grants import PARENT, SCHEDULE, copies, stored_grants
from rinari.shared.redaction import redact_value


def session_grants(ctx: Any, record: Any, machine: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The grants of a conversation, oldest first, as they are matched now."""
    given = copies(ctx.db, record.id)
    return [
        redact_value(
            {
                "id": grant.grant_id,
                "capability": grant.capability,
                "rule_id": grant.rule_id,
                "covers": coverage(grant.capability, grant.rule_id, grant.target),
                # A command that reaches another machine acts there, and this
                # covers whichever it reaches: no single one can be said.
                "machine": None if grant.rule_id == "shell_remote" else machine,
                "lasts": "conversation",
                "granted_at": grant.granted_at,
                "source": _source(ctx, record, grant),
                "children": {
                    "inherit": reaches_children(grant.capability),
                    "copies": given.get(grant.grant_id, []),
                },
            }
        )
        for grant in stored_grants(ctx.db, record.id)
    ]


def _source(ctx: Any, record: Any, grant: Any) -> dict[str, Any]:
    """Where it came from. `unknown`: kept from before that was written down."""
    source: dict[str, Any] = {"kind": grant.source or "unknown"}
    if grant.source == PARENT and grant.copied_from is not None:
        row = ctx.db.query_one(
            "SELECT g.session_id, s.title FROM session_approval_grants AS g "
            "JOIN sessions AS s ON s.id = g.session_id WHERE g.id = ?",
            (int(grant.copied_from),),
        )
        if row is not None:  # its mother may have been deleted since
            source.update(session_id=row["session_id"], title=row["title"] or "")
    elif grant.source == SCHEDULE:
        brief = record.brief if isinstance(record.brief, dict) else {}
        source.update(task_id=brief.get("task_id"), title=brief.get("title") or "")
    return source


def take_back(turns: Any, session_id: str, grant_id: str | None) -> dict[str, Any]:
    """Revoke one grant of a conversation, or all (None), and tell every window."""
    gone = turns.grants.revoke(session_id, grant_id)
    for holder, ids in gone.items():
        turns.emit_external(
            event("session.grants.changed", {"session_id": holder, "change": "revoked", "ids": ids})
        )
    return {
        "session_id": session_id,
        "revoked": gone.pop(session_id, []),
        "children": [{"session_id": holder, "ids": ids} for holder, ids in gone.items()],
    }
