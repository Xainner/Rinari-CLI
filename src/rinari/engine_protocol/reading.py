"""«No leído» in the Engine (plan «Entornos», D13 and D14).

Each conversation keeps two marks in `sessions`: `result_seq`, the `seq` of the
event that ended its last turn with a result, and `read_seq`, how far the owner
read. It is unread while `result_seq > read_seq`. Both only rise.

- A turn that ends with something to read raises `result_seq`, whoever started
  it (the owner, a goal, a routine, a report).
- `session.read` raises `read_seq`, for one conversation or several at once.
- A message of the owner in a conversation reads what it had, from any window
  or chat.

Every change goes to all windows as one `session.unread.changed`, whether they
watch that conversation or not.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.engine_protocol.messages import event
from rinari.shared.clock import iso_utc

logger = logging.getLogger(__name__)

#: How many conversations one `session.read` may mark.
READ_ITEMS_MAX = 500

#: `operation.start` origins that are the owner writing (not an automation).
OWNER_ORIGINS = frozenset({"interactive", "owner_channel"})


def marks(session_id: str, read_seq: int, result_seq: int) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "read_seq": read_seq,
        "result_seq": result_seq,
        "unread": result_seq > read_seq,
    }


def is_result(event_name: str, payload: dict[str, Any], wrote: bool) -> bool:
    """Whether a turn's end leaves something to read.

    A failure always does. Otherwise the turn must have written a final text or
    changed files: a turn that only compacted, or that stopped or was cancelled
    before writing anything, is born read (the rule windows used until now).
    """
    if event_name == "turn.failed":
        return True
    if wrote:
        return True
    if event_name == "turn.completed":
        return bool(str(payload.get("content") or "").strip())
    if event_name == "turn.stopped":
        details = payload.get("details") or {}
        return isinstance(details, dict) and bool(str(details.get("content") or "").strip())
    return False


class ReadMarks:
    """The read marks of this Engine's conversations, and their event."""

    def __init__(self, services: Any, emit: Callable[[dict[str, Any]], None]) -> None:
        self._repo = services.ctx.session_repo
        self._clock = services.ctx.clock
        self._emit = emit

    def result_of(self, session_id: Any) -> int | None:
        """The conversation's `result_seq` now (None: no such conversation)."""
        if not isinstance(session_id, str) or not session_id:
            return None
        state = self._repo.read_state(session_id)
        return state[1] if state is not None else None

    def result(self, session_id: str, seq: int) -> None:
        """A turn ended with a result at `seq`."""
        try:
            if not self._repo.raise_result(session_id, seq):
                return
            state = self._repo.read_state(session_id)
        except Exception:
            # Bookkeeping: it never breaks the turn that just ended.
            logger.exception("could not raise result_seq of %s", session_id)
            return
        if state is not None:
            self._announce([marks(session_id, *state)])

    def owner_wrote(self, session_id: str, upto: int) -> None:
        """The owner wrote in the conversation: what it had until `upto` is read."""
        try:
            self.read([(session_id, upto)])
        except Exception:
            logger.exception("could not mark %s read", session_id)

    def read(self, items: list[tuple[str, int]]) -> list[dict[str, Any]]:
        """Read each conversation up to its seq; one event for what changed."""
        now = iso_utc(self._clock.now())
        current: list[dict[str, Any]] = []
        changed: list[dict[str, Any]] = []
        for session_id, seq in items:
            moved = self._repo.mark_read(session_id, seq, now)
            state = self._repo.read_state(session_id)
            if state is None:
                continue  # gone meanwhile: nothing to mark
            view = marks(session_id, *state)
            current.append(view)
            if moved:
                changed.append(view)
        self._announce(changed)
        return current

    def handle(self, params: dict[str, Any]) -> dict[str, Any]:
        """`session.read {items: [{session_id, seq}]}`."""
        raw = params.get("items")
        if not isinstance(raw, list) or not 1 <= len(raw) <= READ_ITEMS_MAX:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Param 'items' must be a list of 1..{READ_ITEMS_MAX} items."
            )
        items: list[tuple[str, int]] = []
        for item in raw:
            session_id = item.get("session_id") if isinstance(item, dict) else None
            seq = item.get("seq") if isinstance(item, dict) else None
            if not isinstance(session_id, str) or not session_id:
                raise EngineProtocolError(
                    INVALID_PARAMS, "Each item needs a non-empty string 'session_id'."
                )
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                raise EngineProtocolError(INVALID_PARAMS, "Each item needs an int 'seq' >= 0.")
            items.append((session_id, seq))
        return {"items": self.read(items)}

    def _announce(self, items: list[dict[str, Any]]) -> None:
        if items:
            self._emit(event("session.unread.changed", {"items": items}))
