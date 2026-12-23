"""Session export/import (commands.md 30/55/56, SESSION_EXPORT_VERSION = "1").

The document is a plain JSON file. It contains the session record, the full
message history, and the event trace. Secrets never appear: only references.
What the owner had forgotten never leaves either: the messages its memory
privacy actions hid, the events of their turns and an automatic title made
from them stay out (memory/forgotten.py), and importing a document of this
home drops what has been forgotten since it was written. A conversation that
was deleted comes back from its document: deleting it is not forgetting what
it said.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rinari.memory.forgotten import Readable, readable
from rinari.runtime.durable_history import whole_conversation
from rinari.runtime.turn_ends import EVENT_SESSION_IMPORTED, as_told, to_tell
from rinari.shared.errors import ConfigurationError, InvalidUsageError

EXPORT_VERSION = "1"


def export_session(s, ref: str | None) -> dict:
    if ref is None:
        records = s.ctx.session_repo.list(limit=1)
        if not records:
            raise InvalidUsageError("No sessions to export")
        record = records[0]
    else:
        record = s.sessions.show(ref)
    memory = getattr(s, "memory", None)
    messages, _ = whole_conversation(s.ctx, record)
    events = s.ctx.event_repo.list(record.id)
    view = (
        memory.redact_for_export(record, messages, events)
        if memory is not None
        else Readable(messages, events)
    )
    ends = to_tell(s.ctx, record, messages)
    return {
        "version": EXPORT_VERSION,
        "session": {
            "id": record.id,
            "kind": record.kind,
            "title": None if view.title_hidden else record.title,
            "project_root": record.project_root_snapshot,
            "created_cwd": record.created_cwd,
            "current_cwd": record.current_cwd,
            "provider_id": record.provider_id,
            "model_id": record.model_id,
            "profile_id": record.profile_id,
            "mode": record.mode,
            "state": record.state,
            "created_at": record.created_at,
            "forked_from": record.forked_from,
            "git_branch": record.git_branch,
            "active_skills": list(record.active_skills or ()),
            "ends": {turn: how for turn, how in ends.items() if turn not in view.hidden_turns},
        },
        "messages": [
            {
                # Who it was in this home: a re-import here leaves out what was
                # forgotten after the export.
                "id": getattr(m, "id", None),
                "turn_id": getattr(m, "turn_id", None),
                "role": m.role,
                "content": m.content,
                "display_content": getattr(m, "display_content", None),
                "tool_call_id": m.tool_call_id,
                "name": m.name,
                "tool_calls": [
                    {
                        "id": tc.get("id", ""),
                        "name": tc.get("name", ""),
                        "arguments": tc.get("arguments") or {},
                    }
                    for tc in (m.tool_calls or ())
                ],
                "created_at": m.created_at,
                "origin": m.origin,
            }
            for m in view.messages
        ],
        "events": [
            {"seq": e.seq, "type": e.type, "payload": e.payload, "created_at": e.created_at}
            for e in view.events
        ],
    }


def _as_it_stands(s, data: dict[str, Any], document: dict[str, Any]) -> Readable:
    """A document written in this home: what its conversation forgot stays out.

    The suppression ledger outlives the conversation itself, so a document
    exported before the owner forgot something does not bring it back.
    """
    rows = [
        SimpleNamespace(
            id=str(m.get("id") or f"imported-{index}"),
            turn_id=m.get("turn_id") if isinstance(m.get("turn_id"), str) else None,
            role=m.get("role", "user"),
            content=m.get("content") if isinstance(m.get("content"), str) else "",
            created_at=m.get("created_at") or "",
            origin=m.get("origin") if isinstance(m.get("origin"), dict) else None,
            message=m,
        )
        for index, m in enumerate(document.get("messages") or [])
        if isinstance(m, dict)
    ]
    names = [
        SimpleNamespace(
            type=e.get("type"),
            payload=e.get("payload"),
            created_at=e.get("created_at") or "",
            turn_id=None,
        )
        for e in document.get("events") or []
        if isinstance(e, dict) and e.get("type") == "SessionRenamed"
    ]
    memory = getattr(s, "memory", None)
    source_id = data.get("id")
    forgotten = (
        memory.repo.forgotten_before_deletion(source_id)
        if memory is not None and isinstance(source_id, str) and source_id
        else set()
    )
    return readable(rows, names, forgotten, data.get("title"))


@dataclass(frozen=True, slots=True)
class ImportedSession:
    record: Any
    #: Messages left out: forgotten in this home after the document was written.
    forgotten: int = 0


def forgotten_note(count: int) -> list[str]:
    """What an import says of the messages it left out."""
    if not count:
        return []
    messages = "1 message" if count == 1 else f"{count} messages"
    return [f"left out {messages} you had forgotten since that export"]


def import_session(s, text: str):
    return import_document(s, text).record


def import_document(s, text: str) -> ImportedSession:
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidUsageError(f"Not a valid JSON document: {exc}") from exc
    version = document.get("version")
    if version != EXPORT_VERSION:
        raise ConfigurationError(
            f"Unsupported export version: {version!r}",
            hint=f"Current import version: {EXPORT_VERSION}.",
        )
    data = document.get("session") or {}
    from rinari.shared.clock import now_iso
    from rinari.storage.records import SessionEventRecord, SessionMessageRecord, SessionRecord

    now = now_iso(s.ctx.clock)
    view = _as_it_stands(s, data, document)
    record = SessionRecord(
        id=s.ctx.ids.new("ses"),
        kind=data.get("kind", "CHAT"),
        title=(None if view.title_hidden else data.get("title")) or "imported session",
        project_id=None,
        project_root_snapshot=data.get("project_root"),
        created_cwd=data.get("created_cwd") or data.get("current_cwd") or str(Path.cwd()),
        current_cwd=data.get("current_cwd") or data.get("created_cwd") or str(Path.cwd()),
        provider_id=data.get("provider_id"),
        model_id=data.get("model_id"),
        profile_id=data.get("profile_id") or "default",
        # Only the modes and the state a session can have: «auto» and «idle»
        # are no such thing, and the imported session could not be opened.
        mode=data.get("mode")
        if data.get("mode") in ("plan", "build", "review", "ask")
        else "build",
        state="active",
        compact_state=None,
        created_at=data.get("created_at") or now,
        updated_at=now,
        last_active_at=now,
        git_branch=data.get("git_branch"),
        forked_from=data.get("forked_from"),
        active_skills=tuple(data.get("active_skills") or ()),
    )
    s.ctx.session_repo.insert(record)
    messages = []
    turns: dict[str, str] = {}
    for i, m in enumerate((row.message for row in view.messages), start=1):
        # The wire shape the message rows store: dicts, never ToolCall objects
        # (json.dumps could not write those, and the import failed).
        tool_calls = [
            {
                "id": tc.get("id", ""),
                "name": tc.get("name", ""),
                "arguments": tc.get("arguments") or {},
            }
            for tc in (m.get("tool_calls") or [])
            if isinstance(tc, dict)
        ]
        turn_id, shown = m.get("turn_id"), m.get("display_content")
        if isinstance(turn_id, str) and turn_id not in turns:
            turns[turn_id] = s.ctx.ids.new("turn")
        messages.append(
            SessionMessageRecord(
                id=s.ctx.ids.new("msg"),
                session_id=record.id,
                seq=i,
                role=m.get("role", "user"),
                content=m.get("content", ""),
                tool_calls=tool_calls or None,
                tool_call_id=m.get("tool_call_id"),
                name=m.get("name"),
                created_at=m.get("created_at") or now,
                turn_id=turns.get(turn_id) if isinstance(turn_id, str) else None,
                display_content=shown if isinstance(shown, str) else None,
                origin=m.get("origin") if isinstance(m.get("origin"), dict) else None,
            )
        )
    if messages:
        s.ctx.message_repo.append_many(record.id, messages)
    s.ctx.event_repo.insert(
        SessionEventRecord(
            id=s.ctx.ids.new("evt"),
            session_id=record.id,
            seq=1,
            type=EVENT_SESSION_IMPORTED,
            payload={"from": data.get("id"), "ends": as_told(data.get("ends"), turns, messages)},
            created_at=now,
        )
    )
    return ImportedSession(record, forgotten=len(document.get("messages") or []) - len(messages))


__all__ = [
    "EXPORT_VERSION",
    "ImportedSession",
    "export_session",
    "forgotten_note",
    "import_document",
    "import_session",
]
