"""What every request keeps once trimming and compaction have shaped it.

The provider never receives the raw history: old tool results are settled
into notes (context.settle) and older messages are replaced by a summary
(context.preparation). Whatever must stay in force is therefore checked on
the request being built, never on the history it came from, which still
holds what the request no longer carries:

* the latest instruction survives a compaction word for word, wherever the
  runtime notes that follow it fall.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from rinari.models.types import ChatMessage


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


__all__ = ["instruction_indexes", "missing_instructions", "owner_written"]
