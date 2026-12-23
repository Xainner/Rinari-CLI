"""What the owner has in front of them when they write (plan 0.4.6 §11.1).

From a chat's side panel or `@Rinari`, the app sends `context: {session_id}`
with the chat that is open, so «esto» or «this» means that chat. In Presencia's
conversation, when the owner lets her use this PC, the turn also says which
other window they used last (never Rinari's own: they are typing in it).

It goes in the model's copy of the message, as one or two facts before the
owner's words; the chat shows only what the owner wrote.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError

logger = logging.getLogger(__name__)

#: Longest title kept for a chat or a window.
TITLE_CHARS = 160


def parse_context(raw: Any) -> dict[str, str] | None:
    """`context` as the protocol takes it: null, or `{session_id}`."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'context' must be an object or null.")
    unknown = set(raw) - {"session_id"}
    if unknown:
        raise EngineProtocolError(
            INVALID_PARAMS, f"Param 'context' takes only session_id, not {sorted(unknown)}."
        )
    session_id = raw.get("session_id")
    if session_id is None:
        return {}
    if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
        raise EngineProtocolError(
            INVALID_PARAMS, "Param 'context.session_id' must be a session id."
        )
    return {"session_id": session_id}


def _clip(text: Any) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= TITLE_CHARS else value[: TITLE_CHARS - 1] + "…"


def chat_fact(services: Any, turns: Any, session_id: str, target_id: str) -> str | None:
    """One line on the chat the owner has open; None when it is the same
    conversation or it no longer exists."""
    if session_id == target_id:
        return None
    try:
        record = services.sessions.show(session_id)
    except Exception:
        return None
    parts = [f"session {record.id}"]
    project_id = getattr(record, "project_id", None)
    if project_id:
        with contextlib.suppress(Exception):
            project = services.projects.get(project_id)
            name = getattr(project, "name", None)
            if name:
                parts.append(f"project «{_clip(name)}»")
    with contextlib.suppress(Exception):
        if turns.has_active_turn(record.id):
            parts.append("working now")
    title = _clip(getattr(record, "title", "") or "untitled")
    _, reads = services.memory.conversations_for(target_id)
    how = (
        "read it with rinari.session when you need what it says"
        if reads(record.id)
        else "it is a Rinari Agency agent's or team's and only they read it, so ask the owner "
        "for what you need of it"
    )
    return (
        f"The owner has the chat «{title}» open in front of them ({', '.join(parts)}). "
        f"«Esto», «this» or «este chat» means that chat: {how}."
    )


def window_fact(services: Any, turns: Any) -> str | None:
    """The last window the owner used besides Rinari's own, when they let her
    use this PC; None otherwise or when it cannot be read."""
    from rinari.desktop import allowed

    if not allowed(services.ctx.config_repo):
        return None
    try:
        backend = turns.desktop_backend_now()
        if backend is None:
            return None
        rows = backend.windows()
    except Exception:
        logger.debug("the owner's windows could not be read", exc_info=True)
        return None
    from rinari.tools.native.desktop_hands import _own_pids

    own = _own_pids()
    theirs = [row for row in rows if row.extra.get("pid") not in own and not row.minimized]
    focused = next((row for row in theirs if row.focused), None)
    row = focused or (theirs[0] if theirs else None)
    if row is None:
        return None
    where = "in front of them" if focused else "they used last, behind Rinari"
    app = f" ({_clip(row.app)})" if row.app else ""
    return f"The window {where}: «{_clip(row.title)}»{app}."


def context_note(
    services: Any, turns: Any, target_id: str, context: dict[str, str] | None
) -> str | None:
    """The facts for this turn, or None when there are none."""
    facts: list[str] = []
    session_id = (context or {}).get("session_id")
    if session_id:
        fact = chat_fact(services, turns, session_id, target_id)
        if fact:
            facts.append(fact)
    try:
        record = services.sessions.show(target_id)
    except Exception:
        record = None
    if record is not None and getattr(record, "lineage_kind", None) == "presence":
        fact = window_fact(services, turns)
        if fact:
            facts.append(fact)
    if not facts:
        return None
    return "[What the owner has in front of them, not their words: " + " ".join(facts) + "]"
