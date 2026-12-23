"""Write-through conversation boundaries and safe provider projection after interruption."""

from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any

from rinari.models.types import ChatMessage
from rinari.storage.records import SessionMessageRecord, SessionRecord

#: The events that `completed_observations` reads, and those of `recover_legacy_turns`.
_ENDS = ("turn.started", "tool.completed", "tool.failed", "tool.cancelled")
_OF_CALLS = (
    *(*_ENDS, "turn.failed", "turn.cancelled", "AgentTurnStarted"),
    *("ToolRequested", "tool.requested"),
)


class DurableHistory(list[ChatMessage]):
    def __init__(self, messages: Iterable[ChatMessage], save: Callable[[ChatMessage], ChatMessage]):
        super().__init__(messages)
        self.save = save
        self.owner_seen = False
        # Compaction clears/extends the same list. Initial entries may be
        # recovery projections, which must never become newly authored records.
        self.known_ids = {message.message_id for message in self}
        self.saved_ids: set[str] = set()

    def append(self, message: ChatMessage) -> None:
        if message.message_id not in self.known_ids:
            message = self.save(message)
            self.known_ids.add(message.message_id)
            self.saved_ids.add(message.message_id)
        super().append(message)

    def extend(self, messages: Iterable[ChatMessage]) -> None:
        for message in messages:
            self.append(message)

    def read_again(self, messages: Iterable[ChatMessage]) -> int:
        """What the store holds now, in the place of all this: none of it is new.
        Says how many of them come from earlier turns."""
        self[:] = messages
        self.known_ids.update(message.message_id for message in self)
        return sum(message.message_id not in self.saved_ids for message in self)


class StoredResults:
    """The observations of `complete_tool_pairs`, from the events of a conversation.

    Those of a turn are read when a call of it turns out to have no result: a long
    conversation in which every call has its own reads none.
    """

    def __init__(self, ctx, session_id: str, records: Iterable[SessionMessageRecord]):
        self.ctx, self.session_id = ctx, session_id
        self.unread = {record.id: record for record in records if record.turn_id}
        self.found: dict[tuple[str, str], str] = {}

    def get(self, call: tuple[str, str]) -> str | None:
        """What the event of a call says: the call, by its message and its id."""
        if (record := self.unread.pop(call[0], None)) is not None:
            turn = (self.session_id, record.turn_id)
            found = completed_observations([record], self.ctx.event_repo.stored(*turn, _ENDS))
            # Some providers number the calls of each answer from the start: the evidence of
            # one is not that of another with its id.
            asked = self.ctx.message_repo.asked(*turn)
            self.found |= {key: said for key, said in found.items() if asked.count(key[1]) == 1}
        return self.found.get(call)


def lost_turns(ctx, session_id: str) -> dict[str, list[ChatMessage]]:
    """`recover_legacy_turns` of a conversation: only the events of the turns without any
    answer of the model are read."""
    silent = ctx.message_repo.silent_turns(session_id)
    return recover_legacy_turns((), ctx.event_repo.stored_during(session_id, silent, _OF_CALLS))


def left_by_the_summary(
    services, session: SessionRecord, running: str | None = None
) -> list[SessionMessageRecord] | None:
    """The messages of a conversation that its summary does not cover and that nobody had
    forgotten (`redact_history`), without reading the others.

    None when they may not tell by themselves what a request carries, and then the whole
    conversation is read: there is no summary, or it is of an old Engine, or it leaves out
    others than the requests that are kept word for word; messages that it names are not
    here, or there is a hole where some were; or some do not say their turn.
    """
    state = session.compact_state or {}
    covered = set(state.get("covered_message_ids") or ())
    if state.get("projection_version") != 1 or not covered:
        return None
    messages = services.ctx.message_repo
    places = messages.places(session.id)
    here = {message_id for _, message_id, _ in places}
    last = max((seq for seq, message_id, _ in places if message_id in covered), default=0)
    shown = services.memory.shown_rows(session.id, running)
    kept = {
        seq: role
        for seq, message_id, role in places
        if seq < last and message_id not in covered and (shown is None or shown[seq])
    }
    if (
        not last
        or places[-1][0] - places[0][0] + 1 != len(places)
        or any(not _never_stored(message_id, here) for message_id in covered - here)
        or any(role != "user" for role in kept.values())
        or messages.without_turn(session.id)
    ):
        return None
    records = messages.rows(session.id, list(kept))
    # An older picture goes as a note once a later one came (`select_visual_context`).
    pictured = next((record.seq for record in records if record.images), last)
    if any(seq not in kept for seq in messages.pictured(session.id, "user", pictured, last)):
        return None
    after = messages.after(session.id, last)
    return records + [row for row in after if shown is None or shown[row.seq]]


def _never_stored(message_id: str, stored: set[str]) -> bool:
    """Whether it is a result that `complete_tool_pairs` gave to a call of one of those."""
    return any(sign == "-" and message_id[:at] in stored for at, sign in enumerate(message_id))


def complete_tool_pairs(messages: Iterable[ChatMessage], observations=None) -> list[ChatMessage]:
    """Do not replay unresolved calls. Supply explicit unknown-outcome observations."""
    result = []
    pending = {}

    def finish():
        for call, owner in pending.values():
            observed = (observations or {}).get((owner, call.id))
            if observed is None:
                observed = (
                    '{"ok":false,"outcome":"unknown","message":"Previous turn was interrupted. '
                    "No durable result exists for this call. It may not have started, or may have "
                    "had external effects. Verify existing state before attempting it again; "
                    'do not automatically repeat this action."}'
                )
            made = ChatMessage.tool_result(call.id, call.name, observed)
            # The same one each time: a summary names the messages that it covers.
            result.append(replace(made, message_id=f"{owner}-{call.id}"))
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
    results, lost = StoredResults(ctx, session.id, records), lost_turns(ctx, session.id)
    covered = list(dict.fromkeys((state or {}).get("covered_message_ids") or ()))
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

    for at, record in enumerate(records):
        if record.role == "tool":
            pending.pop(record.tool_call_id, None)
        else:
            settle()
        rows.append(record)
        pending.update((call.get("id"), (record, call)) for call in record.tool_calls or ())
        if at + 1 == len(records) or records[at + 1].turn_id != record.turn_id:
            settle()
            for m in lost.get(record.turn_id, ()):
                asked = [
                    {"id": c.id, "name": c.name, "arguments": c.arguments} for c in m.tool_calls
                ]
                said = {"tool_calls": asked or None, "tool_call_id": m.tool_call_id, "name": m.name}
                add(record, m.message_id, m.role, m.content, **said)
    if covered:
        # A copy has these rows and no others: its summary names the ones that it covers.
        here = {row.id for row in rows}
        state = state | {"covered_message_ids": [item for item in covered if item in here]}
    return rows, state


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
    began = ended = other = False
    for row in events:
        try:
            data = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if row["type"] == "turn.started":
            current = data.get("turn_id")
            began = ended = other = False
        elif row["type"] in {"turn.failed", "turn.cancelled"}:
            ended = True
        elif row["type"] == "AgentTurnStarted" and not data.get("agent_session"):
            # A second one, or after the end: a turn of the terminal, which does not say
            # `turn.started` and whose calls have rows of their own.
            began, other = True, began or ended
        if other and not data.get("turn_id"):
            continue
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
    of_turn = {}
    for (turn, call), observation in found.items():
        if observation is not None:
            of_turn.setdefault(turn, {})[call] = observation
    return {
        (record.id, call): observation
        for record in records
        for call, observation in of_turn.get(record.turn_id, {}).items()
    }
