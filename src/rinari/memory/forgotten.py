"""What the owner had forgotten, kept out of whatever reads a conversation.

Forgetting marks the owner's message (`memory_source_suppressions`). Its reply,
the tool calls and the events of its turn repeat its words, so they leave with
it: from the next requests, the exports, `rinari.session` and the diary. The
messages of a turn share its id; those of an imported conversation have none,
and there a turn lasts until the next message someone sent. The runtime's own
events have none either (the terminal writes no others): they are told by the
message their turn starts with. What cannot be told stays out.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rinari.shared.redaction import redact_value

#: What `AgentTurnStarted` keeps of the message a turn starts with.
PREVIEW_CHARS = 200


@dataclass(frozen=True, slots=True)
class Readable:
    """A conversation without what the owner had forgotten."""

    messages: list[Any]
    events: list[Any]
    hidden_turns: frozenset[str] = frozenset()
    #: Something was left out.
    redacted: bool = False
    #: Its automatic title may repeat a forgotten message.
    title_hidden: bool = False


def readable(
    records: list[Any], events: list[Any], forgotten: set[str], title: str | None = None
) -> Readable:
    if not any(record.id in forgotten for record in records):
        return Readable(list(records), list(events))
    kept = visible_messages(records, forgotten)
    kept_ids = {record.id for record in kept}
    hidden = {str(r.turn_id) for r in records if r.id not in kept_ids and r.turn_id}
    names = [event for event in events if event.type == "SessionRenamed"]
    named = next((e for e in reversed(names) if _payload(e).get("title") == title), None)
    return Readable(
        kept,
        _visible_events(events, records, kept_ids, hidden, forgotten),
        frozenset(hidden),
        redacted=True,
        title_hidden=named is not None and _names_forgotten(named, records, forgotten),
    )


def visible_messages(
    records: list[Any], forgotten: set[str], running: str | None = None
) -> list[Any]:
    """`running`: a turn that reads its conversation again. It goes on with its own
    messages until it ends: one of them may ask to forget what it says itself."""
    kept = []
    hidden: set[str | None] = set()
    for record in records:
        starts = starts_turn(record)
        if record.id in forgotten and not (running and record.turn_id == running):
            hidden.add(record.turn_id)
            continue
        if record.turn_id in hidden and not starts:
            continue
        if starts:
            hidden -= {record.turn_id, None}
        kept.append(record)
    return kept


def starts_turn(record: Any) -> bool:
    """A message someone sent, not a note the harness added (the turn's clock, the
    tools it needs): that one belongs to its turn and must not reopen a hidden one."""
    origin = getattr(record, "origin", None) or {}
    return record.role == "user" and origin.get("kind") != "harness"


def _visible_events(
    events: list[Any],
    records: list[Any],
    kept_ids: set[str],
    hidden: set[str],
    forgotten: set[str],
) -> list[Any]:
    kept = []
    app_turn: str | None = None  # announced, and its `AgentTurnStarted` not seen yet
    out = False  # what comes without a turn id belongs to a hidden turn
    for event in events:
        payload = _payload(event)
        turn = event.turn_id or payload.get("turn_id")
        if event.type == "SessionRenamed":
            if not _names_forgotten(event, records, forgotten):
                kept.append(event)
            continue
        if event.type == "turn.started":
            app_turn, out = turn, turn in hidden
        elif event.type == "AgentTurnStarted" and not payload.get("agent_session"):
            # (A subagent's belongs to the turn that sent it.)
            message = _started_by(event, payload, records)
            out = (
                app_turn in hidden
                or (message is None and app_turn is None)
                or (message is not None and message.id not in kept_ids)
            )
            app_turn = None
        if not (turn in hidden if turn else out):
            kept.append(event)
    return kept


def _started_by(event: Any, payload: dict[str, Any], records: list[Any]) -> Any:
    """The message a turn started with: the nearest in time that begins like it."""
    preview = payload.get("preview")
    same = [
        record
        for record in records
        if starts_turn(record) and redact_value((record.content or "")[:PREVIEW_CHARS]) == preview
    ]
    at = _time(event.created_at)
    return min(same, key=lambda record: abs(_time(record.created_at) - at), default=None)


def _names_forgotten(event: Any, records: list[Any], forgotten: set[str]) -> bool:
    """Whether a title the runtime gave may repeat a forgotten message: one sent
    before it, or the one it was made from (the terminal names the conversation
    before storing that message)."""
    if _payload(event).get("source") == "manual":
        return False
    sent = [record for record in records if starts_turn(record)]
    before = sum(str(record.created_at) <= str(event.created_at) for record in sent)
    return any(record.id in forgotten for record in sent[: before + 1])


def _payload(event: Any) -> dict[str, Any]:
    return event.payload if isinstance(event.payload, dict) else {}


def _time(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


__all__ = ["PREVIEW_CHARS", "Readable", "readable", "starts_turn", "visible_messages"]
