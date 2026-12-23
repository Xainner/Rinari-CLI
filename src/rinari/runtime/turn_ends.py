"""How the turns of a conversation ended: completed, failed, cancelled, stopped or cut.

The last event of a turn says it. A copy of a conversation (a branch, one that came from
another computer or out of an exported document) has the messages of its turns and none of
their events, and by its messages alone a turn that was stopped looks like one that was cut:
work to go on with. So the first event of a copy says it (`ends`): `to_tell` in the
conversation that is copied, and `as_told` in the copy, when it comes from another Engine.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from rinari.sessions.turn_lock import is_held, lock_path
from rinari.storage.records import SessionMessageRecord, SessionRecord

#: The first event of a copy that came from another Engine. That of a branch is `SessionForked`.
EVENT_SESSION_IMPORTED = "SessionImported"

CUT = "cut"
#: It goes on in the conversation that was copied: nobody left it.
RUNNING = "running"
#: The Engine that it came from did not say.
UNKNOWN = "unknown"
_ENDS = {
    "turn.completed": "completed",
    "turn.failed": "failed",
    "turn.cancelled": "cancelled",
    "turn.stopped": "stopped",
}


def turn_ended(
    ctx,
    session_id: str,
    turn_id: str,
    *,
    partial: bool = False,
    told: Mapping[str, str] | None = None,
) -> str:
    """How a turn ended. `cut`: the Engine closed or went down in it, or nothing says that it
    ended, and its answer is not there. `partial`: look also whether an answer was left half
    way. `told`: what the copy was told, if it was read already."""
    ends = ctx.event_repo.stored(session_id, turn_id, ("turn.started", *_ENDS))
    if ends:
        end, said = _ENDS.get(ends[-1]["type"]), json_object(ends[-1]["payload_json"])
        error = said.get("error") if end == "failed" else None
        details = (error.get("details") or {}) if isinstance(error, dict) else said
        if end is not None and details.get("reason") != "engine_exited":
            return end
    else:
        told = _told_here(ctx, session_id) if told is None else told
        if turn_id in told:
            return told[turn_id]
    last = ctx.message_repo.shape(session_id, turn_id)[-1:]
    ended = _by_message(last[0]["role"], last[0]["calls"]) if last else CUT
    # The terminal stores no such events, and a conversation that was moved has none.
    if ends or (ended == "completed" and not partial):
        return ended
    failed = ctx.event_repo.latest(session_id, ("TurnInterrupted",))
    if failed is None or (failed.payload or {}).get("turn_id") != turn_id:
        return ended
    reason = str((failed.payload or {}).get("reason") or "")
    return "cancelled" if reason in ("KeyboardInterrupt", "CancelledError") else "failed"


def to_tell(ctx, record: SessionRecord, messages: Iterable[SessionMessageRecord]) -> dict[str, str]:
    """How the turns of these messages ended, for a copy of them: the ones that by their
    messages alone ended in another way. `messages`: all of them, the last one last."""
    last = {message.turn_id: message for message in messages if message.turn_id}
    newest, told = next(reversed(last), None), _told_here(ctx, record.id)
    ends = {}
    for turn_id, message in last.items():
        ended = turn_ended(ctx, record.id, turn_id, partial=turn_id == newest, told=told)
        if ended == CUT and turn_id == newest:
            lock = lock_path(ctx.layout.dir("sessions"), record.id)
            ended = RUNNING if is_held(lock, record.id) else CUT
        if ended != _by_message(message.role, message.tool_calls):
            ends[turn_id] = ended
    return ends


def as_told(
    said: Any, turns: Mapping[str, str], messages: Iterable[SessionMessageRecord]
) -> dict[str, str]:
    """What another Engine said (`to_tell`) of the turns that came, by their new ids. An
    earlier version said nothing: how the ones without an answer ended is not known."""
    if isinstance(said, dict):
        known = {*_ENDS.values(), CUT, RUNNING}
        return {
            turns[turn_id]: str(ended) if str(ended) in known else UNKNOWN
            for turn_id, ended in said.items()
            if turn_id in turns
        }
    last = {message.turn_id: message for message in messages if message.turn_id}
    return {
        turn_id: UNKNOWN
        for turn_id, message in last.items()
        if _by_message(message.role, message.tool_calls) == CUT
    }


def _by_message(role: str, calls: Any) -> str:
    """How a turn ended by its last message: with an answer, or without one."""
    return "completed" if role == "assistant" and not calls else CUT


def _told_here(ctx, session_id: str) -> dict[str, str]:
    said = ctx.event_repo.opening(session_id, ("SessionForked", EVENT_SESSION_IMPORTED))
    return json_object(said).get("ends") or {}


def json_object(text: Any) -> dict[str, Any]:
    """The JSON object that it is or says; an empty one if it is neither."""
    if isinstance(text, str):
        try:
            text = json.loads(text)
        except ValueError:
            return {}
    return text if isinstance(text, dict) else {}


__all__ = [
    "CUT",
    "EVENT_SESSION_IMPORTED",
    "RUNNING",
    "UNKNOWN",
    "as_told",
    "json_object",
    "to_tell",
    "turn_ended",
]
