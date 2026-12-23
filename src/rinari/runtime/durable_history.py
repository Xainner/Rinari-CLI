"""Write-through conversation boundaries and safe provider projection after interruption."""

from collections.abc import Callable, Iterable
from typing import Any

from rinari.models.types import ChatMessage
from rinari.storage.records import SessionMessageRecord, SessionRecord

#: The events that `completed_observations` and `recover_legacy_turns` read.
_OF_CALLS = (
    *("turn.started", "turn.failed", "turn.cancelled", "ToolRequested", "tool.requested"),
    *("tool.completed", "tool.failed", "tool.cancelled"),
)


class DurableHistory(list[ChatMessage]):
    def __init__(self, messages: Iterable[ChatMessage], save: Callable[[ChatMessage], ChatMessage]):
        super().__init__(messages)
        self.save = save
        self.owner_seen = False
        # Compaction clears/extends the same list. Initial entries may be
        # recovery projections, which must never become newly authored records.
        self.known_ids = {message.message_id for message in self}

    def append(self, message: ChatMessage) -> None:
        if message.message_id not in self.known_ids:
            message = self.save(message)
            self.known_ids.add(message.message_id)
        super().append(message)

    def extend(self, messages: Iterable[ChatMessage]) -> None:
        for message in messages:
            self.append(message)


def complete_tool_pairs(messages: Iterable[ChatMessage], observations=None) -> list[ChatMessage]:
    """Do not replay unresolved calls. Supply explicit unknown-outcome observations."""
    result = []
    pending = {}

    def finish():
        for call, owner in pending.values():
            observed = (observations or {}).get((owner, call.id))
            if observed is not None:
                result.append(ChatMessage.tool_result(call.id, call.name, observed))
                continue
            result.append(
                ChatMessage.tool_result(
                    call.id,
                    call.name,
                    '{"ok":false,"outcome":"unknown","message":"Previous turn was interrupted. '
                    "No durable result exists for this call. It may not have started, or may have "
                    "had external effects. Verify existing state before attempting it again; "
                    'do not automatically repeat this action."}',
                )
            )
        pending.clear()

    for message in messages:
        if message.role != "tool":
            finish()
        else:
            pending.pop(message.tool_call_id, None)
        result.append(message)
        for call in message.tool_calls:
            pending[call.id] = (call, message.message_id)
    finish()
    return result


def whole_conversation(
    ctx, session: SessionRecord
) -> tuple[list[SessionMessageRecord], dict[str, Any] | None]:
    """The messages of a conversation and its summary, for a copy: it takes no events.

    What a crash left only there comes as rows, where a resume puts it: the result of
    a call that ended before its row was saved, and the calls of an old failed turn.
    """
    records, state = ctx.message_repo.list(session.id), session.compact_state
    calls = {(r.turn_id, call.get("id")) for r in records for call in r.tool_calls or ()}
    calls -= {(r.turn_id, r.tool_call_id) for r in records if r.role == "tool"}
    silent = {r.turn_id for r in records} - {r.turn_id for r in records if r.role == "assistant"}
    if not calls and not silent - {None}:
        return records, state
    events = ctx.db.query(
        "SELECT type, payload_json FROM session_events WHERE session_id = ? "
        f"AND type IN ({', '.join('?' for _ in _OF_CALLS)}) ORDER BY seq",
        (session.id, *_OF_CALLS),
    )
    results, lost = completed_observations(records, events), recover_legacy_turns(records, events)
    covered = list((state or {}).get("covered_message_ids") or ())
    rows: list[SessionMessageRecord] = []
    pending: dict[str, tuple[SessionMessageRecord, dict[str, Any]]] = {}

    def add(beside: SessionMessageRecord, identity: str, role: str, content: str, **said) -> None:
        rows.append(
            SessionMessageRecord(
                id=identity,
                session_id=session.id,
                seq=beside.seq,
                role=role,
                content=content,
                created_at=beside.created_at,
                turn_id=beside.turn_id,
                **said,
            )
        )

    def settle() -> None:
        for call_id, (asked, call) in pending.items():
            if (said := results.get((asked.id, call_id))) is None:
                continue
            identity = f"{asked.id}-{call_id}"
            add(asked, identity, "tool", said, tool_call_id=call_id, name=call.get("name"))
            if asked.id in covered:
                covered.append(identity)
        pending.clear()

    for record, after in zip(records, [*records[1:], None], strict=True):
        if record.role == "tool":
            pending.pop(record.tool_call_id, None)
        else:
            settle()
        rows.append(record)
        pending.update((call.get("id"), (record, call)) for call in record.tool_calls or ())
        if after is None or after.turn_id != record.turn_id:
            settle()
            for m in lost.get(record.turn_id, ()):
                asked = [
                    {"id": c.id, "name": c.name, "arguments": c.arguments} for c in m.tool_calls
                ]
                said = {"tool_calls": asked or None, "tool_call_id": m.tool_call_id, "name": m.name}
                add(record, m.message_id, m.role, m.content, **said)
    return rows, state and state | {"covered_message_ids": covered} if covered else state


def recover_legacy_turns(records, events):
    """Read-only projection of tool evidence for old failed turns missing messages.

    No inferred execution: unknown results remain unknown. Original events survive.
    """
    import json
    import uuid

    from rinari.models.types import ToolCall

    turns_with_assistant = {r.turn_id for r in records if r.role == "assistant"}
    grouped = {}
    current = None
    for row in events:
        try:
            data = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if row["type"] == "turn.started":
            current = data.get("turn_id")
        if current and current not in turns_with_assistant:
            grouped.setdefault(current, []).append((row["type"], data))
    recovered = {}
    for turn, entries in grouped.items():
        if not any(kind in {"turn.failed", "turn.cancelled"} for kind, _ in entries):
            continue
        requests = {}
        results = {}
        for kind, data in entries:
            call = data.get("tool_call_id")
            if kind == "ToolRequested" and call and isinstance(data.get("arguments"), dict):
                requests.setdefault(call, data)
            if kind == "tool.requested" and call and isinstance(data.get("full_arguments"), dict):
                # Since 0.4.0 the Engine stores only this one (#91).
                requests.setdefault(call, {**data, "arguments": data["full_arguments"]})
            if kind in {"tool.completed", "tool.failed", "tool.cancelled"} and call:
                results[call] = data
        messages = []
        for call, data in requests.items():
            name = data.get("tool")
            if not name:
                continue

            def mid(suffix, turn=turn, call=call):
                return uuid.uuid5(uuid.NAMESPACE_URL, turn + call + suffix).hex

            messages.append(
                ChatMessage(
                    role="assistant",
                    content="",
                    message_id=mid("request"),
                    tool_calls=(ToolCall(id=call, name=name, arguments=data["arguments"]),),
                )
            )
            outcome = results.get(call, {})
            evidence = outcome.get("presentation")
            if evidence is None:
                evidence = {
                    "outcome": "unknown",
                    "message": "No recoverable result. Verify state before repeating this action.",
                }
            if isinstance(outcome.get("observation"), str):
                messages.append(
                    ChatMessage(
                        role="tool",
                        name=name,
                        tool_call_id=call,
                        message_id=mid("result"),
                        content=outcome["observation"],
                    )
                )
                continue
            evidence = {"legacy_presentation": evidence, "historical_evidence_incomplete": True}
            messages.append(
                ChatMessage(
                    role="tool",
                    name=name,
                    tool_call_id=call,
                    message_id=mid("result"),
                    content=json.dumps(
                        {
                            "recovered_from": "persisted activity event",
                            "evidence": evidence,
                            "note": (
                                "Historical evidence, not fresh verification. "
                                "No action was replayed."
                            ),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        if messages:
            recovered[turn] = messages
    return recovered


def completed_observations(records, events):
    """Recover a finished call after a crash before the tool-message transaction.

    Scope by turn and reject ambiguous repeated call IDs instead of attaching
    another invocation's evidence. No handler or presentation reconstruction.
    """
    import json

    found = {}
    current = None
    for row in events:
        try:
            data = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if row["type"] == "turn.started":
            current = data.get("turn_id")
        turn = data.get("turn_id") or current
        if row["type"] not in {"tool.completed", "tool.failed", "tool.cancelled"}:
            continue
        if not turn or not isinstance(data.get("observation"), str):
            continue
        key = (turn, data.get("tool_call_id"))
        observation = data["observation"]
        if (data.get("presentation") or {}).get("kind") == "image":
            parsed = json.loads(observation)
            parsed["visual_pixels_restored"] = False
            observation = json.dumps(parsed, ensure_ascii=False)
        found[key] = None if key in found else observation
    output = {}
    for record in records:
        for (turn, call), observation in found.items():
            if turn == record.turn_id and observation is not None:
                output[(record.id, call)] = observation
    return output
