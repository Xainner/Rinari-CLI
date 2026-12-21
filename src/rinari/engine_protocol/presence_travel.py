"""What travels with Presencia when she moves or is copied (living on the
server, piece 5; idea-presencia §7.1).

Her conversation travels in the package of ``session.export`` like any other.
What makes her herself lives outside it, in this Engine's tables and settings:
her standing orders, what she kept for the owner, what she did on her own
(«Hice sola»), the replies she proposed or sent, her diary, her settings and
the owner's memory. The package of her conversation carries all of that as
``presence.json``.

``session.import`` keeps it aside for the conversation it made; it takes effect
only when ``presence.adopt`` makes that conversation the Presencia here. Then
her orders, inbox, actions, replies and diary become exactly the ones that
arrived (they belonged to the Presencia that moved: the one that was here, if
any, becomes a chat), her settings are taken except whether she is on, and the
memory is merged: duplicates are skipped and a record this Engine already has
under the same topic wins.

What only made sense where she came from is dropped on arrival: an action's
undo steps act on that Engine's files and chats, so they do not travel, and an
action still running there is interrupted here.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from rinari import presence
from rinari.application import diary
from rinari.engine_protocol.message_desk import NOT_CONFIRMED
from rinari.shared.clock import now_iso

STATE_FILE = "presence.json"
STATE_VERSION = 1
_ARRIVING = "presence.arriving."

#: What she did on her own and the replies she proposed or sent: the newest.
ACTIONS_KEPT = 200
REPLIES_KEPT = 300

#: name in the state -> (table, column that orders it, newest first, how many).
_TABLES: dict[str, tuple[str, str, int | None]] = {
    "orders": ("presence_orders", "created_at", None),
    "inbox": ("presence_inbox", "created_at", None),
    "actions": ("presence_actions", "started_at", ACTIONS_KEPT),
    "replies": ("presence_messages", "created_at", REPLIES_KEPT),
    "diary": ("presence_diary", "day", None),
}


def _columns(ctx: Any, table: str) -> list[str]:
    return [str(row["name"]) for row in ctx.db.query(f"PRAGMA table_info({table})")]


def _rows(ctx: Any, table: str, order: str, limit: int | None) -> list[dict[str, Any]]:
    sql = f"SELECT * FROM {table} ORDER BY {order} DESC"
    rows = ctx.db.query(sql + " LIMIT ?", (limit,)) if limit else ctx.db.query(sql)
    return [dict(row) for row in rows]


def collect(ctx: Any, memory: Any) -> dict[str, Any]:
    """Everything that is her outside her conversation, to put in the package."""
    with contextlib.suppress(Exception):
        diary.drop_forgotten(ctx)
    state: dict[str, Any] = {"version": STATE_VERSION}
    for name, (table, order, limit) in _TABLES.items():
        state[name] = _rows(ctx, table, order, limit)
    settings = dict(presence._settings(ctx))
    settings.pop("enabled", None)
    state["settings"] = settings
    state["memory"] = None
    if memory is not None:
        with contextlib.suppress(Exception):
            bundle = memory.export_bundle()
            state["memory"] = {"bundle": bundle, "digest": memory.memory_bundle_digest(bundle)}
    return state


def counts(state: dict[str, Any] | None) -> dict[str, int] | None:
    """What the check says travels with her (``travels.presence``)."""
    if not state:
        return None
    memory = state.get("memory") or {}
    records = (memory.get("bundle") or {}).get("records") or []
    return {
        "orders": len(state.get("orders") or []),
        "inbox": len(state.get("inbox") or []),
        "actions": len(state.get("actions") or []),
        "replies": len(state.get("replies") or []),
        "diary": len(state.get("diary") or []),
        "memories": len(records),
    }


def keep_arriving(ctx: Any, session_id: str, state: Any) -> None:
    """Kept aside for the conversation made from the package until she is adopted."""
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return
    ctx.config_repo.set_json(_ARRIVING + session_id, state, now_iso(ctx.clock))


def forget_arriving(ctx: Any, session_id: str) -> None:
    with contextlib.suppress(Exception):
        ctx.config_repo.delete(_ARRIVING + session_id)


def _list(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def apply_arriving(ctx: Any, memory: Any, session_id: str) -> dict[str, int] | None:
    """She is the Presencia here now: what arrived with her takes effect.

    Returns what was taken, or ``None`` when nothing arrived with her (a package
    from an Engine before this, or a conversation that was never Presencia).
    """
    state = ctx.config_repo.get_json(_ARRIVING + session_id)
    if not isinstance(state, dict):
        return None
    old_session_id = state.get("from_session_id") or None
    taken: dict[str, int] = {}
    with ctx.db.transaction():
        for name, (table, _order, _limit) in _TABLES.items():
            rows = _list(state.get(name))
            known = set(_columns(ctx, table))
            ctx.db.execute(f"DELETE FROM {table}")
            for row in rows:
                row = _arrived(name, dict(row), session_id, old_session_id)
                cols = [col for col in row if col in known]
                if not cols:
                    continue
                ctx.db.execute(
                    f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' for _ in cols)})",
                    [row[col] for col in cols],
                )
            taken[name] = len(rows)
        settings = state.get("settings")
        if isinstance(settings, dict):
            settings = {key: value for key, value in settings.items() if key != "enabled"}
            presence._save(ctx, **settings)
    taken["memories"] = _merge_memory(memory, state.get("memory"))
    forget_arriving(ctx, session_id)
    return taken


def _arrived(
    name: str, row: dict[str, Any], session_id: str, old_session_id: str | None
) -> dict[str, Any]:
    """A row as it can live here: her conversation has its new id, and what
    only made sense there (undo steps, a running action) does not come."""
    if old_session_id and row.get("session_id") == old_session_id:
        row["session_id"] = session_id
    if name == "actions":
        row["undo_json"] = "[]"
        if row.get("status") == "running":
            row["status"] = "interrupted"
    if name == "replies" and row.get("status") == "sending":
        # It may or may not have gone before she moved: never sent again on
        # its own, the owner decides (presence_reply_check_v1).
        row["status"] = "unconfirmed"
        row["error"] = NOT_CONFIRMED["moved"]
    return row


def _merge_memory(memory: Any, arrived: Any) -> int:
    if memory is None or not isinstance(arrived, dict):
        return 0
    bundle, digest = arrived.get("bundle"), arrived.get("digest")
    if not isinstance(bundle, dict) or not isinstance(digest, str):
        return 0
    try:
        summary = memory.import_bundle(bundle, digest, dry_run=False)
    except Exception:
        # The memory is the owner's own and is not lost: it stays where it was.
        return 0
    return int(summary.get("imported", 0)) if isinstance(summary, dict) else 0


def read_state(raw: bytes) -> dict[str, Any] | None:
    with contextlib.suppress(ValueError, UnicodeDecodeError):
        value = json.loads(raw.decode("utf-8"))
        if isinstance(value, dict):
            return value
    return None
