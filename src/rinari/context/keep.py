"""What every request keeps once trimming and compaction have shaped it.

The provider never receives the raw history: old tool results are settled
into notes (context.settle) and older messages are replaced by a summary
(context.preparation). Whatever must stay in force is therefore checked on
the request being built, never on the history it came from, which still
holds what the request no longer carries:

* the latest instruction survives a compaction word for word, wherever the
  runtime notes that follow it fall;
* a memory that was forgotten, replaced or edited leaves the state notes
  that carried it, once per change.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, MutableSequence, Sequence
from dataclasses import replace

from rinari.models.types import ChatMessage

#: Source of the harness state notes kept in the conversation (F42).
_TURN_STATE = "turn-state"
#: Header of the memory block in a state note (`## {SegmentKind.MEMORY}`).
_MEMORY_HEADER = "## memory"


def _kind(message: ChatMessage) -> str:
    return (getattr(message, "origin", None) or {}).get("kind", "user")


def owner_written(message: ChatMessage) -> bool:
    """A message the owner wrote. Runtime notes, other agents and automations
    travel as user messages too, under another `origin.kind`."""
    return message.role == "user" and _kind(message) == "user"


def instruction_indexes(history: Sequence[ChatMessage]) -> list[int]:
    """The messages a compaction keeps word for word wherever it cuts.

    The owner's latest message, and the latest one anyone but the harness
    sent: a scheduled task or another agent can start a turn after the owner
    last spoke. A clock or state note that follows them is never the
    instruction, even though it is the last user message.
    """
    owner = instruction = None
    for index, message in enumerate(history):
        if message.role != "user" or _kind(message) == "harness":
            continue
        instruction = index
        if _kind(message) == "user":
            owner = index
    return sorted({index for index in (owner, instruction) if index is not None})


def missing_instructions(history: Sequence[ChatMessage], messages: Iterable[ChatMessage]):
    """Ids of the protected messages of `history` that `messages` lack."""
    sent = {message.message_id for message in messages}
    return [
        history[index].message_id
        for index in instruction_indexes(history)
        if history[index].message_id not in sent
    ]


def _digest(text: str) -> str:
    """As `prompts.assembler._digest`: what a state note records it carries."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# -- memory -----------------------------------------------------------------------


def _held(line: str, held: frozenset[str]) -> bool:
    if not line.strip() or line in held:
        return True
    # A record cut to fit the memory budget ends with an ellipsis.
    return line.endswith("…") and any(item.startswith(line[:-1]) for item in held)


def held_memory(text: str, held: frozenset[str]) -> str:
    """The memory block without the lines no live record holds any more."""
    return "\n".join(line for line in text.split("\n") if _held(line, held)).strip()


def _scrub_note(content: str, held: frozenset[str]) -> tuple[str, str | None]:
    """(the note without retired memory lines, the memory it carried before)."""
    out: list[str] = []
    body: list[str] | None = None
    inside = False
    previous = ""
    for line in content.split("\n"):
        if line == _MEMORY_HEADER:
            inside, body = True, []
        elif inside and (
            line.startswith("</turn-context>")
            # Blocks are joined by a blank line (`turn_state_update`).
            or (not previous and (line.startswith("## ") or line.startswith("No longer current:")))
        ):
            inside = False
        elif inside:
            body.append(line)
            if not _held(line, held):
                previous = line
                continue
        out.append(line)
        previous = line
    return "\n".join(out), ("\n".join(body) if body is not None else None)


def retire_memory(history: MutableSequence[ChatMessage], held: frozenset[str]) -> bool:
    """Take out of the state notes the memory lines no live record holds.

    The conversation keeps the memory it was shown in its state notes (F42),
    and a forgotten, replaced or edited record went out again with them in
    every request. The notes are rewritten in place, so the next request no
    longer carries it; each records the digest of the memory it now carries,
    which the assembler compares with the current block. A record still live
    keeps its line whatever the ranking shows: a note changes once per edit
    or forget, never per turn.
    """
    changed = False
    for index, message in enumerate(history):
        origin = message.origin or {}
        if origin.get("source") != _TURN_STATE or _MEMORY_HEADER not in (message.content or ""):
            continue
        content, body = _scrub_note(message.content or "", held)
        if content == message.content:
            continue
        segments = origin.get("segments")
        if isinstance(segments, dict) and isinstance(segments.get("memory"), str):
            block = f"{_MEMORY_HEADER}\n{held_memory(body or '', held)}"
            origin = {**origin, "segments": {**segments, "memory": _digest(block)}}
        history[index] = replace(message, content=content, origin=origin)
        changed = True
    return changed


__all__ = [
    "held_memory",
    "instruction_indexes",
    "missing_instructions",
    "owner_written",
    "retire_memory",
]
