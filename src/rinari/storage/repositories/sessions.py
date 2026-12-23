from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

from rinari.shared.git_names import unquoted
from rinari.storage.db import Database
from rinari.storage.records import (
    SessionEventRecord,
    SessionMessageRecord,
    SessionRecord,
    WorktreeBaselineRecord,
)
from rinari.storage.words import fold

#: What `update_fields` may write, and how: the columns a turn, a compaction
#: or a skill changes while the owner may change others (title, mode,
#: permissions, model, folders) from another request.
_FIELDS: dict[str, tuple[str, Any]] = {
    "state": ("state", None),
    "updated_at": ("updated_at", None),
    "last_active_at": ("last_active_at", None),
    "git_branch": ("git_branch", None),
    "current_cwd": ("current_cwd", None),
    "provider_id": ("provider_id", None),
    "model_id": ("model_id", None),
    "compact_state": (
        "compact_state_json",
        lambda value: json.dumps(value, sort_keys=True) if value else None,
    ),
    "active_skills": (
        "active_skills_json",
        lambda value: json.dumps([list(pair) for pair in value]) if value else None,
    ),
}


class SessionRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(self, rec: SessionRecord) -> None:
        self._db.execute(
            """
            INSERT INTO sessions (
                id, kind, title, project_id, project_root_snapshot,
                created_cwd, current_cwd, provider_id, model_id,
                profile_id, mode, state, compact_state_json,
                created_at, updated_at, last_active_at, git_branch, forked_from,
                active_skills_json, permission_profile, soul_id, rinari_profile_id,
                parent_session_id, lineage_kind, brief_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.id,
                rec.kind,
                rec.title,
                rec.project_id,
                rec.project_root_snapshot,
                rec.created_cwd,
                rec.current_cwd,
                rec.provider_id,
                rec.model_id,
                rec.profile_id,
                rec.mode,
                rec.state,
                json.dumps(rec.compact_state, sort_keys=True) if rec.compact_state else None,
                rec.created_at,
                rec.updated_at,
                rec.last_active_at,
                rec.git_branch,
                rec.forked_from,
                (
                    json.dumps([list(pair) for pair in rec.active_skills])
                    if rec.active_skills
                    else None
                ),
                rec.permission_profile,
                rec.soul_id,
                rec.rinari_profile_id,
                rec.parent_session_id,
                rec.lineage_kind,
                json.dumps(rec.brief, sort_keys=True) if rec.brief else None,
            ),
        )

    def get(self, session_id: str) -> SessionRecord | None:
        row = self._db.query_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return _session_to_record(row) if row else None

    def conversation_of(self, session_id: str) -> SessionRecord | None:
        """The conversation of that id or, when it is a subagent's (it works by
        `<session>-<agent>`), the one it works for. None once deleted."""
        record = self.get(session_id)
        while record is None and "-" in session_id:
            session_id = session_id.rpartition("-")[0]
            record = self.get(session_id)
        return record

    def update(self, rec: SessionRecord) -> None:
        self._db.execute(
            """
            UPDATE sessions SET
                kind = ?, title = ?, project_id = ?, project_root_snapshot = ?,
                current_cwd = ?, provider_id = ?, model_id = ?, profile_id = ?,
                mode = ?, state = ?, compact_state_json = ?, updated_at = ?, last_active_at = ?,
                git_branch = ?, forked_from = ?, active_skills_json = ?, permission_profile = ?,
                soul_id = ?
            WHERE id = ?
            """,
            (
                rec.kind,
                rec.title,
                rec.project_id,
                rec.project_root_snapshot,
                rec.current_cwd,
                rec.provider_id,
                rec.model_id,
                rec.profile_id,
                rec.mode,
                rec.state,
                json.dumps(rec.compact_state, sort_keys=True) if rec.compact_state else None,
                rec.updated_at,
                rec.last_active_at,
                rec.git_branch,
                rec.forked_from,
                (
                    json.dumps([list(pair) for pair in rec.active_skills])
                    if rec.active_skills
                    else None
                ),
                rec.permission_profile,
                rec.soul_id,
                rec.id,
            ),
        )

    def update_fields(self, session_id: str, **fields: Any) -> None:
        """Writes only the named columns. `update` writes every column from a
        record that may be older than the row: a turn that saved the copy it
        started with undid the permissions, mode, title, model or folder the
        owner set while it ran."""
        unknown = sorted(set(fields) - set(_FIELDS))
        if unknown:
            raise ValueError(f"update_fields cannot write {', '.join(unknown)}")
        if not fields:
            return
        columns, values = [], []
        for name, value in fields.items():
            column, encode = _FIELDS[name]
            columns.append(f"{column} = ?")
            values.append(encode(value) if encode is not None else value)
        self._db.execute(
            f"UPDATE sessions SET {', '.join(columns)} WHERE id = ?", (*values, session_id)
        )

    def set_pinned_at(self, session_id: str, pinned_at: str | None) -> None:
        """Only writer of `pinned_at`: `update` leaves it alone, so a turn that
        saves an older copy of the record cannot undo a pin made meanwhile."""
        self._db.execute("UPDATE sessions SET pinned_at = ? WHERE id = ?", (pinned_at, session_id))

    def roots(self) -> list[tuple[str, str, str, str]]:
        """The project folder of every conversation that has one, the latest first: the
        folder, when it was last active, its id and its state."""
        rows = self._db.query(
            "SELECT project_root_snapshot, last_active_at, id, state FROM sessions "
            "WHERE project_root_snapshot != '' ORDER BY last_active_at DESC, id DESC"
        )
        return [tuple(row) for row in rows]

    def list(
        self,
        kind: str | None = None,
        project_id: str | None = None,
        state: str | None = None,
        limit: int | None = None,
        rinari_profile_id: str | None = None,
        agent_id: str | None = None,
        exclude_agents: bool = False,
        exclude_lineage: str | None = None,
        changed_since: str | None = None,
        before: tuple[str, str] | None = None,
        exclude_states: Sequence[str] = (),
        query: str | None = None,
        project_root: str | None = None,
        id_prefix: str | None = None,
    ) -> list[SessionRecord]:
        """Newest activity first. `before` = (last_active_at, id) of the last row of
        the previous page; `changed_since` keeps what changed after that moment;
        `query`, those whose title, project or folder has all of its words."""
        sql = "SELECT * FROM sessions WHERE 1=1"
        params: list[object] = []
        if changed_since is not None:
            # Read in another window counts as a change too (plan «Entornos», D13).
            sql += " AND (updated_at > ? OR last_active_at > ? OR read_at > ?)"
            params.extend((changed_since, changed_since, changed_since))
        if before is not None:
            sql += " AND (last_active_at < ? OR (last_active_at = ? AND id < ?))"
            params.extend((before[0], before[0], before[1]))
        if rinari_profile_id is not None:
            sql += " AND rinari_profile_id = ?"
            params.append(rinari_profile_id)
        if agent_id is not None:
            sql += " AND agent_id = ?"
            params.append(agent_id)
        elif exclude_agents:
            sql += " AND agent_id IS NULL"
        if exclude_lineage is not None:
            sql += " AND (lineage_kind IS NULL OR lineage_kind != ?)"
            params.append(exclude_lineage)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if project_id is not None:
            sql += " AND project_id = ?"
            params.append(project_id)
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        if project_root is not None:
            sql += " AND project_root_snapshot = ?"
            params.append(project_root)
        if id_prefix is not None:
            sql += " AND substr(id, 1, ?) = ?"
            params.extend((len(id_prefix), id_prefix))
        if exclude_states:
            sql += f" AND state NOT IN ({', '.join('?' for _ in exclude_states)})"
            params.extend(exclude_states)
        if words := fold(query or "").strip():
            sql += (
                " AND says(?, title, (SELECT name FROM projects WHERE id = sessions.project_id), "
                "folder_name(project_root_snapshot), folder_name(current_cwd))"
            )
            params.append(words)
        sql += " ORDER BY last_active_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_session_to_record(r) for r in self._db.query(sql, params)]

    def read_state(self, session_id: str) -> tuple[int, int] | None:
        """(read_seq, result_seq) of a conversation; None if it does not exist."""
        row = self._db.query_one(
            "SELECT read_seq, result_seq FROM sessions WHERE id = ?", (session_id,)
        )
        return (int(row["read_seq"]), int(row["result_seq"])) if row else None

    def raise_result(self, session_id: str, seq: int) -> bool:
        """Its last result is at `seq`; it only rises. True if it moved."""
        cursor = self._db.execute(
            "UPDATE sessions SET result_seq = ? WHERE id = ? AND result_seq < ?",
            (seq, session_id, seq),
        )
        return cursor.rowcount > 0

    def mark_read(self, session_id: str, seq: int, at: str) -> bool:
        """Read up to `seq`, never past its last event and never back. True if it moved."""
        last = "(SELECT COALESCE(MAX(seq), 0) FROM session_events WHERE session_id = sessions.id)"
        cursor = self._db.execute(
            f"UPDATE sessions SET read_seq = MIN(?, {last}), read_at = ? "
            f"WHERE id = ? AND read_seq < MIN(?, {last})",
            (seq, at, session_id, seq),
        )
        return cursor.rowcount > 0

    def reset_read(self, session_id: str) -> None:
        """Its events were cleared: the seqs start over, and so do the marks."""
        self._db.execute(
            "UPDATE sessions SET read_seq = 0, result_seq = 0 WHERE id = ?", (session_id,)
        )

    def set_lineage(
        self,
        session_id: str,
        parent_session_id: str | None,
        lineage_kind: str,
        brief: dict | None = None,
    ) -> None:
        """Only writer of a conversation's lineage after insert (plan 0.4.0 #40)."""
        self._db.execute(
            "UPDATE sessions SET parent_session_id = ?, lineage_kind = ?, brief_json = ? "
            "WHERE id = ?",
            (
                parent_session_id,
                lineage_kind,
                json.dumps(brief, sort_keys=True) if brief else None,
                session_id,
            ),
        )

    def clear_lineage(self, session_id: str) -> None:
        """An ordinary conversation again: a Presencia that stopped being it (R29)."""
        self._db.execute(
            "UPDATE sessions SET parent_session_id = NULL, lineage_kind = NULL, brief_json = NULL "
            "WHERE id = ?",
            (session_id,),
        )

    def set_continued_from(self, session_id: str, value: dict | None) -> None:
        """Where a conversation continued here came from (plan «Entornos», E6b)."""
        self._db.execute(
            "UPDATE sessions SET continued_from_json = ? WHERE id = ?",
            (json.dumps(value, sort_keys=True) if value else None, session_id),
        )

    def set_continued_to(self, session_id: str, value: dict | None) -> None:
        """Where a conversation went on in another environment (E6b)."""
        self._db.execute(
            "UPDATE sessions SET continued_to_json = ? WHERE id = ?",
            (json.dumps(value, sort_keys=True) if value else None, session_id),
        )

    def set_rinari_profile(self, session_ids: list[str], rinari_profile_id: str) -> None:
        """Only writer of a conversation's profile (see SessionRecord)."""
        for session_id in session_ids:
            self._db.execute(
                "UPDATE sessions SET rinari_profile_id = ? WHERE id = ?",
                (rinari_profile_id, session_id),
            )

    def for_project(self, project_id: str, root: str | None = None) -> list[SessionRecord]:
        """Todas las sesiones de un proyecto, sin tope.

        Por id **o** por el root que la sesión fotografió antes de que el
        proyecto estuviera registrado. Quien lo necesitaba lo resolvía pidiendo
        las 500 más recientes y filtrando en Python, así que un proyecto con
        sesiones más antiguas que ese corte quedaba truncado y nadie lo decía.
        """
        sql = "SELECT * FROM sessions WHERE project_id = ?"
        params: list[object] = [project_id]
        if root:
            sql += " OR project_root_snapshot = ?"
            params.append(root)
        sql += " ORDER BY last_active_at DESC"
        return [_session_to_record(r) for r in self._db.query(sql, params)]


def _session_to_record(row: dict) -> SessionRecord:
    compact = row["compact_state_json"]
    raw_skills = row["active_skills_json"]
    active_skills = None
    if raw_skills:
        active_skills = tuple((str(name), str(version)) for name, version in json.loads(raw_skills))
    return SessionRecord(
        id=row["id"],
        kind=row["kind"],
        title=row["title"],
        project_id=row["project_id"],
        project_root_snapshot=row["project_root_snapshot"],
        created_cwd=row["created_cwd"],
        current_cwd=row["current_cwd"],
        provider_id=row["provider_id"],
        model_id=row["model_id"],
        profile_id=row["profile_id"],
        mode=row["mode"],
        state=row["state"],
        compact_state=json.loads(compact) if compact else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_active_at=row["last_active_at"],
        git_branch=row["git_branch"],
        forked_from=row["forked_from"],
        active_skills=active_skills,
        permission_profile=row["permission_profile"] or "workspace",
        soul_id=row["soul_id"],
        pinned_at=row["pinned_at"],
        rinari_profile_id=row["rinari_profile_id"] or "default",
        parent_session_id=_column(row, "parent_session_id"),
        lineage_kind=_column(row, "lineage_kind"),
        brief=_brief(_column(row, "brief_json")),
        agent_id=_column(row, "agent_id"),
        team_id=_column(row, "team_id"),
        result_seq=int(_column(row, "result_seq") or 0),
        read_seq=int(_column(row, "read_seq") or 0),
        continued_from=_brief(_column(row, "continued_from_json")),
        continued_to=_brief(_column(row, "continued_to_json")),
    )


def _column(row, name: str):
    """A column that older homes (before migration 0053) do not have yet."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def _brief(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class SessionEventRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def next_seq(self, session_id: str) -> int:
        row = self._db.query_one(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM session_events WHERE session_id = ?",
            (session_id,),
        )
        return int(row["n"]) if row else 1

    def insert(self, rec: SessionEventRecord) -> int:
        """Store the event and return the `seq` it was given.

        seq is assigned under an IMMEDIATE transaction when no outer one is
        open, so concurrent writers (subagent worker threads) cannot collide
        on the (session_id, seq) unique key; rec.seq is the fallback.
        """
        if self._db.in_transaction():
            seq = self._next_seq_locked(rec.session_id, rec.seq)
            self._execute_insert(rec, seq)
        else:
            with self._db.transaction():
                seq = self._next_seq_locked(rec.session_id, rec.seq)
                self._execute_insert(rec, seq)
        return seq

    def _next_seq_locked(self, session_id: str, fallback: int) -> int:
        row = self._db.query_one(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM session_events WHERE session_id = ?",
            (session_id,),
        )
        return int(row["n"]) if row is not None else max(fallback, 1)

    def _execute_insert(self, rec: SessionEventRecord, seq: int) -> None:
        self._db.execute(
            """
            INSERT INTO session_events (
                id, session_id, seq, type, payload_json, created_at, turn_id, activity_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.id,
                rec.session_id,
                seq,
                rec.type,
                json.dumps(rec.payload, sort_keys=True),
                rec.created_at,
                rec.turn_id,
                rec.activity_seq,
            ),
        )

    def list(
        self,
        session_id: str,
        after_seq: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        turn_id: str | None = None,
    ) -> list[SessionEventRecord]:
        """Eventos de una sesión, opcionalmente sólo de ciertos tipos o de un turno.

        `types` existe para las proyecciones: cargar el historial entero para
        quedarse con seis tipos de evento hace que el coste crezca con toda la
        conversación, incluidos los deltas del modelo, que son los más
        numerosos y los que menos importan aquí.
        """
        sql = "SELECT * FROM session_events WHERE session_id = ?"
        params: list[object] = [session_id]
        if after_seq is not None:
            sql += " AND seq > ?"
            params.append(after_seq)
        if types:
            marcas = ", ".join("?" for _ in types)
            sql += f" AND type IN ({marcas})"
            params.extend(types)
        if turn_id is not None:
            sql += " AND turn_id = ?"
            params.append(turn_id)
        # `+`: the turn's events are looked for by their turn, not in the order of all.
        sql += " ORDER BY +seq ASC" if turn_id is not None else " ORDER BY seq ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_event_to_record(r) for r in self._db.query(sql, params)]

    def count(self, session_id: str, kind: str) -> int:
        """How many events of that type it has."""
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM session_events WHERE session_id = ? AND type = ?",
            (session_id, kind),
        )
        return int(row["n"]) if row else 0

    def first_of(self, session_id: str, turn_id: str) -> SessionEventRecord | None:
        """The first event of a turn; one of an old Engine names it only in what it says."""
        said = "turn_id IS NULL AND json_extract(payload_json, '$.turn_id') = ?"
        for named in ("turn_id = ?", said):
            row = self._db.query_one(
                f"SELECT * FROM session_events WHERE session_id = ? AND {named} "
                "ORDER BY +seq LIMIT 1",
                (session_id, turn_id),
            )
            if row is not None:
                return _event_to_record(row)
        return None

    def opening(self, session_id: str, types: Sequence[str]) -> str | None:
        """What the first event of those types says, as it is stored, when a conversation
        starts with one."""
        marks = ", ".join("?" for _ in types)
        row = self._db.query_one(
            "SELECT payload_json FROM session_events "
            f"WHERE session_id = ? AND seq <= 20 AND type IN ({marks}) ORDER BY seq LIMIT 1",
            (session_id, *types),
        )
        return row["payload_json"] if row else None

    def stored(self, session_id: str, turn_id: str, types: Sequence[str]) -> list[Any]:
        """The rows, as they are, of the events of those types that name the turn."""
        marks = ", ".join("?" for _ in types)
        return self._db.query(
            "SELECT type, payload_json FROM session_events "
            # `+`: the turn's events are looked for by their turn, not in the order of all.
            f"WHERE session_id = ? AND turn_id = ? AND type IN ({marks}) ORDER BY +seq",
            (session_id, turn_id, *types),
        )

    def stored_during(
        self, session_id: str, turn_ids: Iterable[str], types: Sequence[str]
    ) -> list[Any]:
        """The same, of all that was stored from the start of each of the turns to the start
        of the next one, whichever turn it names: an old Engine left out most of the names."""
        spans = []
        for turn_id in turn_ids:
            for start in self._db.query(
                "SELECT seq FROM session_events "
                "WHERE session_id = ? AND turn_id = ? AND type = 'turn.started'",
                (session_id, turn_id),
            ):
                after = self._db.query_one(
                    "SELECT seq FROM session_events "
                    "WHERE session_id = ? AND seq > ? AND type = 'turn.started' "
                    "ORDER BY seq LIMIT 1",
                    (session_id, start["seq"]),
                )
                spans.append((start["seq"], after["seq"] if after else self._END))
        marks = ", ".join("?" for _ in types)
        rows: list[Any] = []
        for first, end in sorted(spans):
            rows += self._db.query(
                "SELECT type, payload_json FROM session_events "
                f"WHERE session_id = ? AND seq >= ? AND seq < ? AND type IN ({marks}) "
                "ORDER BY seq",
                (session_id, first, end, *types),
            )
        return rows

    #: After any `seq`: the largest integer that SQLite holds.
    _END = 2**63 - 1

    def turn_order(self, session_id: str) -> list[str]:
        """Turn ids in the order they started, without reading their events."""
        rows = self._db.query(
            "SELECT turn_id, MIN(seq) AS first FROM session_events "
            "WHERE session_id = ? AND turn_id IS NOT NULL GROUP BY turn_id ORDER BY first",
            (session_id,),
        )
        return [str(row["turn_id"]) for row in rows]

    def list_for_turns(self, session_id: str, turn_ids: Sequence[str]) -> list[SessionEventRecord]:
        """Only the events of these turns: a page of the timeline, not all of it."""
        if not turn_ids:
            return []
        marks = ", ".join("?" for _ in turn_ids)
        rows = self._db.query(
            f"SELECT * FROM session_events WHERE session_id = ? AND turn_id IN ({marks}) "
            "ORDER BY seq ASC",
            (session_id, *turn_ids),
        )
        return [_event_to_record(r) for r in rows]

    def compact_tool_output(self, session_id: str, turn_id: str, tool_call_id: str) -> int:
        """Drop the live output chunks of a tool that ended (#91).

        The terminal event carries the output; the chunks only served the live
        view. Rows of a tool still running are never touched.
        """
        cursor = self._db.execute(
            "DELETE FROM session_events WHERE session_id = ? AND turn_id = ? "
            "AND type = 'tool.output.delta' "
            "AND json_extract(payload_json, '$.tool_call_id') = ?",
            (session_id, turn_id, tool_call_id),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)

    def latest(
        self, session_id: str, types: Sequence[str], besides: str | None = None
    ) -> SessionEventRecord | None:
        """The most recent event of these types, if any; a subagent's do not count, nor
        those of the turn `besides`."""
        marks = ", ".join("?" for _ in types)
        other = "AND turn_id IS NOT ? " if besides else ""
        row = self._db.query_one(
            f"SELECT * FROM session_events WHERE session_id = ? AND type IN ({marks}) "
            f"AND json_extract(payload_json, '$.agent_session') IS NULL {other}"
            "ORDER BY seq DESC LIMIT 1",
            [session_id, *types, *([besides] if besides else [])],
        )
        return _event_to_record(row) if row else None

    def started_since(
        self, session_id: str, since: str, besides: str | None
    ) -> SessionEventRecord | None:
        """The last turn that started in a session from then on, if any, but for that one."""
        row = self._db.query_one(
            # `+`: by when it was. A long session has many events, and most start no turn.
            "SELECT * FROM session_events WHERE type = 'turn.started' AND created_at >= ? "
            "AND +session_id = ? AND turn_id IS NOT ? "
            "AND json_extract(payload_json, '$.agent_session') IS NULL "
            "ORDER BY created_at DESC, seq DESC LIMIT 1",
            (since, session_id, besides),
        )
        return _event_to_record(row) if row else None

    def recent(
        self, session_id: str, types: Sequence[str], limit: int = 50
    ) -> list[SessionEventRecord]:
        """The most recent events of these types, newest first."""
        marks = ", ".join("?" for _ in types)
        rows = self._db.query(
            f"SELECT * FROM session_events WHERE session_id = ? AND type IN ({marks}) "
            "ORDER BY seq DESC LIMIT ?",
            [session_id, *types, limit],
        )
        return [_event_to_record(r) for r in rows]

    def last_seq(self, session_id: str) -> int:
        """Hasta dónde llegó esta sesión. Base barata de una revisión."""
        row = self._db.query_one(
            "SELECT COALESCE(MAX(seq), 0) AS n FROM session_events WHERE session_id = ?",
            (session_id,),
        )
        return int(row["n"]) if row else 0


def _event_to_record(row: dict) -> SessionEventRecord:
    return SessionEventRecord(
        id=row["id"],
        session_id=row["session_id"],
        seq=row["seq"],
        type=row["type"],
        payload=json.loads(row["payload_json"]) if row["payload_json"] else {},
        created_at=row["created_at"],
        turn_id=row["turn_id"],
        activity_seq=row["activity_seq"],
    )


class MessageOutline(NamedTuple):
    id: str
    seq: int
    role: str
    turn_id: str | None
    origin: dict[str, Any] | None


class SessionMessageRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def next_seq(self, session_id: str) -> int:
        row = self._db.query_one(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM session_messages WHERE session_id = ?",
            (session_id,),
        )
        return int(row["n"]) if row else 1

    def append_many(self, session_id: str, records: list[SessionMessageRecord]) -> None:
        start = self.next_seq(session_id)
        for offset, rec in enumerate(records):
            rec.seq = start + offset
            self._db.execute(
                """
                INSERT INTO session_messages (
                    id, session_id, seq, role, content,
                    tool_calls_json, tool_call_id, name, created_at, turn_id, images_json,
                    attachments_json, display_content, origin_json, continuation_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.id,
                    session_id,
                    rec.seq,
                    rec.role,
                    rec.content,
                    json.dumps(rec.tool_calls, sort_keys=True) if rec.tool_calls else None,
                    rec.tool_call_id,
                    rec.name,
                    rec.created_at,
                    rec.turn_id,
                    json.dumps(rec.images) if rec.images else None,
                    json.dumps(rec.attachments, ensure_ascii=False) if rec.attachments else None,
                    rec.display_content,
                    json.dumps(rec.origin, ensure_ascii=False, sort_keys=True)
                    if rec.origin
                    else None,
                    json.dumps(rec.continuation) if rec.continuation else None,
                ),
            )

    def list(self, session_id: str) -> list[SessionMessageRecord]:
        rows = self._db.query(
            "SELECT * FROM session_messages WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        )
        return [_message_to_record(r) for r in rows]

    def count(self, session_id: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM session_messages WHERE session_id = ?", (session_id,)
        )
        return int(row["n"]) if row else 0

    def any(self, session_id: str) -> bool:
        """Whether it has a message."""
        return bool(
            self._db.query_one(
                "SELECT 1 FROM session_messages WHERE session_id = ? LIMIT 1", (session_id,)
            )
        )

    def get(self, session_id: str, message_id: str) -> SessionMessageRecord | None:
        row = self._db.query_one(
            "SELECT * FROM session_messages WHERE id = ? AND session_id = ?",
            (message_id, session_id),
        )
        return _message_to_record(row) if row is not None else None

    def first_of(self, session_id: str, role: str) -> SessionMessageRecord | None:
        row = self._db.query_one(
            "SELECT * FROM session_messages WHERE session_id = ? AND role = ? "
            "ORDER BY seq ASC LIMIT 1",
            (session_id, role),
        )
        return _message_to_record(row) if row is not None else None

    def page(
        self, session_id: str, limit: int, before_seq: int | None = None
    ) -> list[SessionMessageRecord]:
        """The newest `limit` messages (before `before_seq`), oldest first (#70).

        A long conversation used to be read whole to keep its last 200 rows.
        """
        sql = "SELECT * FROM session_messages WHERE session_id = ?"
        params: list[object] = [session_id]
        if before_seq is not None:
            sql += " AND seq < ?"
            params.append(before_seq)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        rows = self._db.query(sql, params)
        return [_message_to_record(r) for r in reversed(rows)]

    def rows(self, session_id: str, seqs: Sequence[int]) -> list[SessionMessageRecord]:
        """These messages of a conversation, oldest first."""
        marks = ", ".join("?" for _ in seqs)
        rows = self._db.query(
            f"SELECT * FROM session_messages WHERE session_id = ? AND seq IN ({marks}) "
            "ORDER BY seq ASC",
            (session_id, *seqs),
        )
        return [_message_to_record(r) for r in rows]

    def after(self, session_id: str, seq: int) -> list[SessionMessageRecord]:
        """The messages that come after that one."""
        rows = self._db.query(
            "SELECT * FROM session_messages WHERE session_id = ? AND seq > ? ORDER BY seq ASC",
            (session_id, seq),
        )
        return [_message_to_record(r) for r in rows]

    def places(self, session_id: str) -> list[tuple[int, str, str]]:
        """`seq`, id and role of every message: what SQLite gives without reading the text."""
        return self._db.query(
            "SELECT seq, id, role FROM session_messages WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        )

    def asked(self, session_id: str, turn_id: str) -> list[str]:
        """The ids of the calls that a turn asked for, each as many times as it did."""
        rows = self._db.query(
            "SELECT tool_calls_json FROM session_messages "
            "WHERE session_id = ? AND turn_id = ? AND tool_calls_json IS NOT NULL",
            (session_id, turn_id),
        )
        return [call.get("id") for row in rows for call in json.loads(row["tool_calls_json"])]

    def pictured(self, session_id: str, role: str, after: int, before: int) -> list[int]:
        """The `seq` of the messages of that role with pictures between those two."""
        rows = self._db.query(
            "SELECT seq FROM session_messages WHERE session_id = ? AND seq > ? AND seq < ? "
            "AND role = ? AND images_json IS NOT NULL",
            (session_id, after, before, role),
        )
        return [row["seq"] for row in rows]

    def silent_turns(self, session_id: str) -> list[str]:
        """The turns of which no answer of the model was kept."""
        rows = self._db.query(
            "SELECT turn_id FROM session_messages WHERE session_id = ? AND turn_id IS NOT NULL "
            "GROUP BY turn_id HAVING SUM(role = 'assistant') = 0",
            (session_id,),
        )
        return [row["turn_id"] for row in rows]

    def last_worked(self, session_id: str, besides: str | None) -> str | None:
        """The last turn, but for that one, that no scheduled task started."""
        row = self._db.query_one(
            "SELECT turn_id FROM session_messages WHERE session_id = ? AND turn_id IS NOT ? "
            "AND role = 'user' AND COALESCE(json_extract(origin_json, '$.kind'), 'user') "
            "NOT IN ('schedule', 'harness') ORDER BY seq DESC LIMIT 1",
            (session_id, besides),
        )
        return row["turn_id"] if row is not None else None

    def turn_at(self, session_id: str, at: str) -> str | None:
        """The turn that a conversation was in at that moment: that of its last message."""
        row = self._db.query_one(
            "SELECT turn_id FROM session_messages WHERE session_id = ? AND created_at <= ? "
            "ORDER BY seq DESC LIMIT 1",
            (session_id, at),
        )
        return row["turn_id"] if row is not None else None

    def shape(self, session_id: str, turn_id: str) -> list[Any]:
        """The messages of a turn without what they say: role, how many calls, who (`kind`,
        empty for the model and its tools) and when."""
        return self._db.query(
            "SELECT role, created_at, COALESCE(json_array_length(tool_calls_json), 0) AS calls, "
            "COALESCE(json_extract(origin_json, '$.kind'), '') AS kind FROM session_messages "
            "WHERE session_id = ? AND turn_id = ? ORDER BY seq",
            (session_id, turn_id),
        )

    def by_owner(
        self, session_id: str, besides: str | None, limit: int
    ) -> list[SessionMessageRecord]:
        """The last messages that the owner wrote, or ordered with a plan's buttons, oldest
        first; not those of that turn. What others send as the user says its `source`."""
        rows = self._db.query(
            "SELECT * FROM session_messages WHERE session_id = ? AND turn_id IS NOT ? "
            "AND role = 'user' AND COALESCE(json_extract(origin_json, '$.kind'), 'user') = 'user' "
            "AND (json_extract(origin_json, '$.source') IS NULL "
            "OR json_extract(origin_json, '$.plan_turn_id') IS NOT NULL) "
            "ORDER BY seq DESC LIMIT ?",
            (session_id, besides, limit),
        )
        return [_message_to_record(r) for r in reversed(rows)]

    def without_turn(self, session_id: str) -> bool:
        """Whether some message of it does not say its turn."""
        return bool(
            self._db.query_one(
                "SELECT 1 FROM session_messages WHERE session_id = ? AND turn_id IS NULL LIMIT 1",
                (session_id,),
            )
        )

    def outline(self, session_id: str) -> list[MessageOutline]:
        """Every message, but only who sent it and in which turn."""
        rows = self._db.query(
            "SELECT id, seq, role, turn_id, CASE WHEN role = 'user' "
            "THEN json_extract(origin_json, '$.kind') END AS kind "
            "FROM session_messages WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        )
        return [MessageOutline(*row[:4], {"kind": row[4]} if row[4] else None) for row in rows]

    def list_for_turns(
        self, session_id: str, turn_ids: Sequence[str]
    ) -> list[SessionMessageRecord]:
        if not turn_ids:
            return []
        marks = ", ".join("?" for _ in turn_ids)
        rows = self._db.query(
            f"SELECT * FROM session_messages WHERE session_id = ? AND turn_id IN ({marks}) "
            "ORDER BY seq ASC",
            (session_id, *turn_ids),
        )
        return [_message_to_record(r) for r in rows]


#: The row that only says a session's baseline was taken. A clean tree has
#: no other row, and without it every build took a new one that counted the
#: agent's own edits as the owner's. Never a real path: git paths are relative.
BASELINE_TAKEN = "/"


class WorktreeBaselineRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def exists(self, session_id: str) -> bool:
        """Whether the session's baseline was taken, a clean one included."""
        return self.taken_at(session_id) is not None

    def taken_at(self, session_id: str) -> str | None:
        """When the session's baseline was taken (None: not yet)."""
        row = self._db.query_one(
            "SELECT MIN(created_at) AS taken_at FROM worktree_baselines WHERE session_id = ?",
            (session_id,),
        )
        return row["taken_at"] if row is not None else None

    def insert_many(
        self,
        session_id: str,
        records: list[WorktreeBaselineRecord],
        *,
        taken_at: str | None = None,
    ) -> None:
        """Replace the session's baseline; `taken_at` marks it taken even if empty."""
        with self._db.transaction():
            self._db.execute("DELETE FROM worktree_baselines WHERE session_id = ?", (session_id,))
            rows = [(rec.path, rec.git_status, rec.blob_sha, rec.created_at) for rec in records]
            if taken_at is not None:
                rows.append((BASELINE_TAKEN, "", None, taken_at))
            for path, git_status, blob_sha, created_at in rows:
                self._db.execute(
                    """
                    INSERT INTO worktree_baselines (
                        session_id, path, git_status, blob_sha, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (session_id, path, git_status, blob_sha, created_at),
                )

    def copy(self, source_id: str, target_id: str) -> None:
        """The target goes on from the source's baseline (a fork, a child in its folder)."""
        self.insert_many(
            target_id,
            [replace(rec, session_id=target_id) for rec in self.list(source_id)],
            taken_at=self.taken_at(source_id),
        )

    def list(self, session_id: str) -> list[WorktreeBaselineRecord]:
        rows = self._db.query(
            "SELECT * FROM worktree_baselines WHERE session_id = ? AND path != ? ORDER BY path",
            (session_id, BASELINE_TAKEN),
        )
        return [
            WorktreeBaselineRecord(
                session_id=row["session_id"],
                # Kept as git escaped it until 0.4.6.
                path=unquoted(row["path"]),
                git_status=row["git_status"],
                blob_sha=row["blob_sha"],
                created_at=row["created_at"],
            )
            for row in rows
        ]


def _message_to_record(row: dict) -> SessionMessageRecord:
    row = dict(row)
    return SessionMessageRecord(
        id=row["id"],
        session_id=row["session_id"],
        seq=row["seq"],
        role=row["role"],
        content=row["content"],
        tool_calls=json.loads(row["tool_calls_json"]) if row["tool_calls_json"] else None,
        tool_call_id=row["tool_call_id"],
        name=row["name"],
        created_at=row["created_at"],
        turn_id=row["turn_id"],
        images=json.loads(row["images_json"]) if row.get("images_json") else None,
        attachments=json.loads(row["attachments_json"]) if row.get("attachments_json") else None,
        display_content=row.get("display_content"),
        origin=json.loads(row["origin_json"]) if row.get("origin_json") else None,
        continuation=json.loads(row["continuation_json"]) if row.get("continuation_json") else None,
    )
