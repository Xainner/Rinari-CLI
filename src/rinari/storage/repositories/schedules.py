"""Scheduled tasks, their runs and where each result got to (migrations 0037, 0089).

Rows only: validation and the meaning of each field live in
`rinari.schedule.service`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from rinari.storage.db import Database

_TASK_COLUMNS = (
    "name",
    "kind",
    "schedule_json",
    "prompt",
    "project_id",
    "mode",
    "permission_profile",
    "model",
    "skills_json",
    "grants_json",
    "command_json",
    "tool_json",
    "flow_json",
    "watch_json",
    "agent_id",
    "target",
    "session_id",
    "deliver_json",
    "paused_by",
    "notify",
    "use_last_result",
    "enabled",
    "next_run_at",
    "created_at",
    "updated_at",
)
_RUN_COLUMNS = (
    "task_id",
    "status",
    "trigger",
    "scheduled_for",
    "started_at",
    "finished_at",
    "session_id",
    "turn_id",
    "summary",
    "reason",
    "problem",
    "record_json",
    "times",
    "since",
    "missed",
    "waits",
    "waited_s",
    "unseen",
)
#: What a run says of a column nobody wrote.
_RUN_DEFAULTS = {
    "trigger": "schedule",
    "problem": 0,
    "times": 1,
    "missed": 0,
    "waits": 0,
    "waited_s": 0.0,
    "unseen": 0,
}
#: How many of a task's last runs are always kept, and are the ones its numbers are of.
KEEP_RUNS = 200
#: How many of the last runs that went well a task may go on from.
GOOD_RUNS = 20
# Problems whose result is kept whole; an older one keeps its start and its end.
FULL_PROBLEMS = 10
EXTRACT_HEAD, EXTRACT_TAIL = 500, 1500
_GAP = "\n[...]\n"
#: The most that is dropped at once: a history from before goes little by little.
_DROP = 500
#: Where a run goes in its task's history: when it began, or was to begin. One started by
#: hand that waits for its conversation has neither yet: it is the newest.
_WHEN = "COALESCE(started_at, scheduled_for, finished_at, 9e15)"
_ACTIVE = "status IN ('queued', 'running', 'needs_you')"
_DELIVERY_COLUMNS = (
    "status",
    "attempts",
    "reason",
    "receipt",
    "attempted_at",
    "delivered_at",
)


def _task(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["schedule"] = json.loads(item.pop("schedule_json"))
    item["skills"] = json.loads(item.pop("skills_json"))
    item["grants"] = json.loads(item.pop("grants_json"))
    raw_command = item.pop("command_json", None)
    item["command"] = json.loads(raw_command) if raw_command else None
    raw_tool = item.pop("tool_json", None)
    item["tool"] = json.loads(raw_tool) if raw_tool else None
    raw_flow = item.pop("flow_json", None)
    item["flow"] = json.loads(raw_flow) if raw_flow else None
    raw_watch = item.pop("watch_json", None)
    item["watch"] = json.loads(raw_watch) if raw_watch else None
    item["agent_id"] = item.get("agent_id")
    item["target"] = item.get("target") or "new_session"
    item["session_id"] = item.get("session_id")
    raw_deliver = item.pop("deliver_json", None)
    item["deliver_to"] = json.loads(raw_deliver) if raw_deliver else None
    item["paused_by"] = item.get("paused_by")
    item["notify"] = item.get("notify") or "all"
    item["use_last_result"] = bool(item["use_last_result"])
    item["enabled"] = bool(item["enabled"])
    return item


def _run(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["problem"] = bool(item["problem"])
    item["unseen"] = bool(item["unseen"])
    raw_record = item.pop("record_json", None)
    # None: a run from before 0.4.6, which kept none.
    item["record"] = json.loads(raw_record) if raw_record else None
    return item


def _sent(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["target"] = json.loads(item.pop("target_json"))
    return item


class ScheduleRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    # -- tasks -------------------------------------------------------------

    def get(self, task_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,))
        return _task(row) if row else None

    def list(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT * FROM scheduled_tasks ORDER BY created_at")
        return [_task(row) for row in rows]

    def due(self, now: float) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND next_run_at IS NOT NULL "
            "AND next_run_at <= ? ORDER BY next_run_at",
            (now,),
        )
        return [_task(row) for row in rows]

    def save(
        self, task_id: str, task: dict[str, Any], keep: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        """Write a task. The columns in `keep` stay as they are now in one that exists."""
        row = {
            "name": task["name"],
            "kind": task["kind"],
            "schedule_json": json.dumps(task["schedule"], sort_keys=True),
            "prompt": task.get("prompt") or "",
            "project_id": task.get("project_id"),
            "mode": task.get("mode") or "build",
            "permission_profile": task.get("permission_profile"),
            "model": task.get("model"),
            "skills_json": json.dumps(list(task.get("skills") or [])),
            "grants_json": json.dumps(list(task.get("grants") or []), sort_keys=True),
            "command_json": (
                json.dumps(task["command"], sort_keys=True) if task.get("command") else None
            ),
            "tool_json": json.dumps(task["tool"], sort_keys=True) if task.get("tool") else None,
            "flow_json": json.dumps(task["flow"], sort_keys=True) if task.get("flow") else None,
            "watch_json": (
                json.dumps(task["watch"], sort_keys=True) if task.get("watch") else None
            ),
            "agent_id": task.get("agent_id"),
            "target": task.get("target") or "new_session",
            "session_id": task.get("session_id"),
            "deliver_json": (
                json.dumps(task["deliver_to"], sort_keys=True) if task.get("deliver_to") else None
            ),
            # Kept only while the task stays off: switching it on clears it.
            "paused_by": None if task.get("enabled", True) else task.get("paused_by"),
            "notify": task.get("notify") or "all",
            "use_last_result": int(bool(task.get("use_last_result"))),
            "enabled": 1 if task.get("enabled", True) else 0,
            "next_run_at": task.get("next_run_at"),
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
        }
        written = [column for column in _TASK_COLUMNS if column not in keep]
        self._db.execute(
            f"""
            INSERT INTO scheduled_tasks (id, {", ".join(_TASK_COLUMNS)})
            VALUES (?, {", ".join("?" for _ in _TASK_COLUMNS)})
            ON CONFLICT(id) DO UPDATE SET
                {", ".join(f"{column} = excluded.{column}" for column in written)}
            """,
            (task_id, *(row[column] for column in _TASK_COLUMNS)),
        )
        return self.get(task_id) or {}

    def set_enabled(
        self, task_id: str, enabled: bool, updated_at: float, *, paused_by: str | None = None
    ) -> None:
        """Turn a task on or off without validating it again («Detener a todos»).

        `paused_by` says who switched it off when it was not the owner, so
        resuming switches back on only what that pause switched off. Switched
        off, its runs still waiting in a conversation's queue are cancelled.
        """
        with self._db.transaction():
            self._db.execute(
                "UPDATE scheduled_tasks SET enabled = ?, paused_by = ?, updated_at = ? "
                "WHERE id = ?",
                (int(enabled), None if enabled else paused_by, updated_at, task_id),
            )
            if not enabled:
                self.cancel_queued_runs(task_id, updated_at)

    def move_on(
        self, task_id: str, planned: float, next_run_at: float | None, updated_at: float
    ) -> None:
        """From the time a task was due for to its next one; without another, off.

        Only that, and only while `planned` is still its next time: somebody may
        have changed or removed the task since it was read as due.
        """
        self._db.execute(
            "UPDATE scheduled_tasks SET next_run_at = ?, updated_at = ?, "
            "enabled = CASE WHEN ? THEN enabled ELSE 0 END WHERE id = ? AND next_run_at = ?",
            (next_run_at, updated_at, int(next_run_at is not None), task_id, planned),
        )

    def cancel_queued_runs(
        self, task_id: str, finished_at: float, reason: str = "cancelled_by_owner"
    ) -> list[dict[str, Any]]:
        """A task cancelled, switched off or deleted: its runs that still wait in a
        conversation's queue end cancelled here, whatever process holds that
        queue (the terminal cannot reach the Engine's). Returns them as they were."""
        runs = self.queued_runs_of(task_id)
        if runs:
            self._db.execute(
                "UPDATE scheduled_runs SET status = 'cancelled', finished_at = ?, reason = ? "
                "WHERE task_id = ? AND status = 'queued'",
                (finished_at, reason, task_id),
            )
        return runs

    def set_watch_fingerprint(self, task_id: str, fingerprint: str) -> None:
        """What a watched folder looked like at its last check (kept across restarts)."""
        task = self.get(task_id)
        if task is None or not task.get("watch"):
            return
        watch = {**task["watch"], "fingerprint": fingerprint}
        self._db.execute(
            "UPDATE scheduled_tasks SET watch_json = ? WHERE id = ?",
            (json.dumps(watch, sort_keys=True), task_id),
        )

    def delete(self, task_id: str) -> bool:
        existed = self.get(task_id) is not None
        with self._db.transaction():
            self._db.execute("DELETE FROM scheduled_deliveries WHERE task_id = ?", (task_id,))
            self._db.execute("DELETE FROM scheduled_results WHERE task_id = ?", (task_id,))
            self._db.execute("DELETE FROM scheduled_runs WHERE task_id = ?", (task_id,))
            self._db.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
        return existed

    # -- runs --------------------------------------------------------------

    def run(self, run_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM scheduled_runs WHERE id = ?", (run_id,))
        return _run(row) if row else None

    def runs(
        self, task_id: str, limit: int = 50, after: tuple[float, int] | None = None
    ) -> list[dict[str, Any]]:
        """A task's runs, the newest first; the ones older than `after` (see `page`)."""
        rows = self._db.query(
            f"SELECT * FROM scheduled_runs WHERE task_id = ? AND ({_WHEN}, rowid) < (?, ?) "
            f"ORDER BY {_WHEN} DESC, rowid DESC LIMIT ?",
            (task_id, *(after or (9e18, 0)), limit),
        )
        return [_run(row) for row in rows]

    def page(
        self, task_id: str, limit: int, after: tuple[float, int] | None = None
    ) -> tuple[list[dict[str, Any]], tuple[float, int] | None]:
        """A part of a task's history, and where the next one begins (None: it ends here). A
        place and not a run, which may be gone by the time the next is asked for."""
        with self._db.transaction():
            runs = self.runs(task_id, limit + 1, after)
            if len(runs) <= limit:
                return runs, None
            last = self._db.query_one(
                f"SELECT {_WHEN} AS at, rowid AS number FROM scheduled_runs WHERE id = ?",
                (runs[limit - 1]["id"],),
            )
        return runs[:limit], (last["at"], last["number"])

    def run_for_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT * FROM scheduled_runs WHERE session_id = ? ORDER BY started_at DESC LIMIT 1",
            (session_id,),
        )
        return _run(row) if row else None

    def active_run(self, task_id: str) -> dict[str, Any] | None:
        """The run of the task still waiting, running or asking, however old it is."""
        row = self._db.query_one(
            f"SELECT * FROM scheduled_runs WHERE task_id = ? AND {_ACTIVE} "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        )
        return _run(row) if row else None

    def last_result_run(self, task_id: str) -> dict[str, Any] | None:
        """The last run of the task that did something and ended: not one that was skipped."""
        row = self._db.query_one(
            f"SELECT * FROM scheduled_runs WHERE task_id = ? AND NOT {_ACTIVE} "
            f"AND status != 'skipped' ORDER BY {_WHEN} DESC, rowid DESC LIMIT 1",
            (task_id,),
        )
        return _run(row) if row else None

    def completed_since(self, task_id: str, start: float, now: float) -> int:
        """How many of the task's own runs ended well from `start` on. One started by hand
        is not one of them, nor one dated after `now` by a clock that was ahead."""
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM scheduled_runs WHERE task_id = ? "
            "AND started_at BETWEEN ? AND ? AND status = 'completed' AND trigger = 'schedule'",
            (task_id, start, now),
        )
        return row["n"] if row else 0

    def completed_runs(self, task_id: str, limit: int = GOOD_RUNS) -> list[dict[str, Any]]:
        """A task's runs that ended well and said something, the newest first."""
        rows = self._db.query(
            "SELECT * FROM scheduled_runs WHERE task_id = ? AND status = 'completed' "
            "AND COALESCE(summary, '') != '' ORDER BY finished_at DESC, rowid DESC LIMIT ?",
            (task_id, limit),
        )
        return [_run(row) for row in rows]

    def queued_runs_of(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Runs waiting in a conversation's queue: a task's, or every task's."""
        if task_id is None:
            rows = self._db.query("SELECT * FROM scheduled_runs WHERE status = 'queued'")
        else:
            rows = self._db.query(
                "SELECT * FROM scheduled_runs WHERE task_id = ? AND status = 'queued'",
                (task_id,),
            )
        return [_run(row) for row in rows]

    def unfinished_runs(self) -> list[dict[str, Any]]:
        rows = self._db.query(f"SELECT * FROM scheduled_runs WHERE {_ACTIVE}")
        return [_run(row) for row in rows]

    def queued_runs(self, session_id: str) -> list[dict[str, Any]]:
        """Runs waiting in a conversation's queue («Repetir aquí»), oldest first."""
        rows = self._db.query(
            "SELECT * FROM scheduled_runs WHERE session_id = ? AND status = 'queued' "
            "ORDER BY scheduled_for, started_at",
            (session_id,),
        )
        return [_run(row) for row in rows]

    def save_run(self, run_id: str, **fields: Any) -> dict[str, Any]:
        if "record" in fields:
            fields["record_json"] = json.dumps(
                fields.pop("record"), ensure_ascii=False, sort_keys=True
            )
        unknown = set(fields) - set(_RUN_COLUMNS)
        if unknown:
            raise ValueError(f"unknown run fields: {sorted(unknown)}")
        if "problem" in fields:
            # Nobody has seen a problem as it is said.
            fields.setdefault("unseen", fields["problem"])
        # Read and written at once: a turn that fails as it starts ends its run on its
        # own thread, while the one that started it still writes where it runs.
        with self._db.transaction():
            found = self._db.query_one("SELECT * FROM scheduled_runs WHERE id = ?", (run_id,))
            if found is None and "task_id" not in fields:
                return {}  # deleted with its task: what it still says does not bring it back
            current = dict(found) if found else {}
            row = {column: fields.get(column, current.get(column)) for column in _RUN_COLUMNS}
            for column, default in _RUN_DEFAULTS.items():
                row[column] = row[column] or default
            row["problem"], row["unseen"] = int(row["problem"]), int(row["unseen"])
            self._db.execute(
                f"""
                INSERT INTO scheduled_runs (id, {", ".join(_RUN_COLUMNS)})
                VALUES (?, {", ".join("?" for _ in _RUN_COLUMNS)})
                ON CONFLICT(id) DO UPDATE SET
                    {", ".join(f"{column} = excluded.{column}" for column in _RUN_COLUMNS)}
                """,
                (run_id, *(row[column] for column in _RUN_COLUMNS)),
            )
            return self.run(run_id) or {}

    def note(self, run_id: str, change: Callable[[dict[str, Any]], None]) -> None:
        """Add to a run's record what is known of it by now (`change` edits it)."""
        with self._db.transaction():
            run = self.run(run_id)
            if run is None:
                return
            record = dict(run["record"] or {})
            change(record)
            self.save_run(run_id, record=record)

    def fold_skip(self, run_id: str) -> None:
        """A run skipped for the same reason as the one before it is told with it: one row,
        this one, that says how many times and since when. By hand, each is its own."""
        with self._db.transaction():
            run = self.run(run_id)
            if run is None or run["trigger"] != "schedule" or run["problem"]:
                return
            row = self._db.query_one(
                "SELECT * FROM scheduled_runs WHERE task_id = ? "
                "AND rowid < (SELECT rowid FROM scheduled_runs WHERE id = ?) "
                "ORDER BY rowid DESC LIMIT 1",
                (run["task_id"], run_id),
            )
            before = _run(row) if row else None
            same = ("status", "reason", "trigger", "problem")
            if before is None or any(run[key] != before[key] for key in same):
                return
            self.save_run(
                run_id,
                times=run["times"] + before["times"],
                missed=run["missed"] + before["missed"],
                since=before["since"] or before["scheduled_for"] or before["started_at"],
            )
            self._drop([before["id"]])

    def prune(self, task_id: str, counted_from: float | None = None) -> None:
        """Drop the runs of a task past its last `KEEP_RUNS`, with what they made.

        Never one in progress, one of the last `KEEP_RUNS` whose problem the owner has not seen
        (of one from before 0.4.6 it is not known), one whose result is still on its way, the
        last that did
        something, the last ones that went well (the next may go on from them) or, from
        `counted_from` on, the ones that count for the limit of a day. The last as they were
        made: a clock set back changes nothing."""
        rows = self._db.query(
            f"SELECT id FROM scheduled_runs WHERE task_id = ? AND NOT {_ACTIVE} "
            "AND id NOT IN (SELECT id FROM scheduled_runs WHERE task_id = ? "
            "AND COALESCE(unseen, problem) = 1 ORDER BY rowid DESC LIMIT ?) "
            "AND NOT (status = 'completed' AND trigger = 'schedule' "
            "AND COALESCE(started_at, 0) >= ?) "
            "AND NOT EXISTS (SELECT 1 FROM scheduled_deliveries "
            "WHERE run_id = scheduled_runs.id AND status = 'pending') "
            "AND id NOT IN (SELECT id FROM scheduled_runs WHERE task_id = ? "
            "ORDER BY rowid DESC LIMIT ?) "
            f"AND id NOT IN (SELECT id FROM scheduled_runs WHERE task_id = ? AND NOT {_ACTIVE} "
            f"AND status != 'skipped' ORDER BY {_WHEN} DESC, rowid DESC LIMIT 1) "
            "AND id NOT IN (SELECT id FROM scheduled_runs WHERE task_id = ? "
            "AND status = 'completed' AND COALESCE(summary, '') != '' "
            "ORDER BY finished_at DESC, rowid DESC LIMIT ?) ORDER BY rowid LIMIT ?",
            (
                task_id,
                task_id,
                KEEP_RUNS,
                9e15 if counted_from is None else counted_from,
                task_id,
                KEEP_RUNS,
                task_id,
                task_id,
                GOOD_RUNS,
                _DROP,
            ),
        )
        if rows:
            self._drop([row["id"] for row in rows])
        self._shorten(task_id)

    def _shorten(self, task_id: str) -> None:
        """A task that keeps failing says much the same each time: past the last few, the
        start and the end of it. Not of one with a destination, which may be sent again."""
        self._db.execute(
            "UPDATE scheduled_results SET cut = 1, "
            "text = substr(text, 1, ?) || ? || substr(text, -?) "
            "WHERE LENGTH(text) > ? AND run_id IN (SELECT id FROM scheduled_runs "
            f"WHERE task_id = ? AND problem = 1 AND NOT {_ACTIVE} "
            "ORDER BY rowid DESC LIMIT -1 OFFSET ?) "
            "AND NOT EXISTS (SELECT 1 FROM scheduled_deliveries "
            "WHERE run_id = scheduled_results.run_id)",
            (
                EXTRACT_HEAD,
                _GAP,
                EXTRACT_TAIL,
                EXTRACT_HEAD + len(_GAP) + EXTRACT_TAIL,
                task_id,
                FULL_PROBLEMS,
            ),
        )

    def _drop(self, run_ids: list[str]) -> None:
        these = f"({', '.join('?' for _ in run_ids)})"
        with self._db.transaction():
            self._db.execute(f"DELETE FROM scheduled_deliveries WHERE run_id IN {these}", run_ids)
            self._db.execute(f"DELETE FROM scheduled_results WHERE run_id IN {these}", run_ids)
            self._db.execute(f"DELETE FROM scheduled_runs WHERE id IN {these}", run_ids)

    def seen(self, task_id: str, run_id: str | None = None) -> bool:
        """The owner saw how these runs ended. Whether any was still to be seen."""
        one = " AND id = ?" if run_id else ""
        params = (task_id, run_id) if run_id else (task_id,)
        found = self._db.execute(
            "UPDATE scheduled_runs SET unseen = 0 "
            f"WHERE task_id = ? AND COALESCE(unseen, problem) = 1{one}",
            params,
        )
        return found.rowcount > 0

    def unseen(self, task_id: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM scheduled_runs "
            "WHERE task_id = ? AND unseen = 1 AND problem = 1",
            (task_id,),
        )
        return row["n"] if row else 0

    def last_run(self, task_id: str) -> dict[str, Any] | None:
        runs = self.runs(task_id, limit=1)
        return runs[0] if runs else None

    def stats(self, task_id: str | None = None) -> dict[str, Any]:
        """How the last runs went, a task's or everyone's: numbers, and nothing of what any
        of them said. Of the ones before the last `KEEP_RUNS` of a task only some are left,
        those with a problem above all: counted too, it would look worse than it goes."""
        whose, params = ("WHERE task_id = ?", (task_id,)) if task_id else ("", ())
        ran = "status IN ('completed', 'failed', 'blocked', 'cancelled')"
        late = f"CASE WHEN {ran} AND trigger = 'schedule' THEN started_at - scheduled_for END"
        took = f"CASE WHEN {ran} THEN finished_at - started_at END"
        overlap = "reason = 'previous_run_active'"
        counts = {
            **{
                name: f"status = '{name}'"
                for name in ("completed", "failed", "blocked", "cancelled")
            },
            "missed": "missed",
            "overlaps": f"CASE WHEN status = 'skipped' AND {overlap} THEN times END",
            "skipped_other": (
                f"CASE WHEN status = 'skipped' AND NOT {overlap} AND reason != 'missed' "
                "THEN times END"
            ),
            "waits": "waits",
        }
        times = {
            "delay_avg_s": f"AVG({late})",
            "delay_max_s": f"MAX({late})",
            "duration_avg_s": f"AVG({took})",
            "duration_max_s": f"MAX({took})",
            "waited_s": "SUM(waited_s)",
        }
        asked = [f"SUM({what}) AS {name}" for name, what in counts.items()]
        asked += [f"{what} AS {name}" for name, what in times.items()]
        row = self._db.query_one(
            "SELECT MIN(COALESCE(since, scheduled_for, started_at, finished_at)) AS since, "
            f"{', '.join(asked)} FROM (SELECT *, ROW_NUMBER() OVER "
            "(PARTITION BY task_id ORDER BY rowid DESC) AS nth "
            f"FROM scheduled_runs {whose}) WHERE nth <= ?",
            (*params, KEEP_RUNS),
        )
        sent = {name: 0 for name in ("pending", "delivered", "failed", "unknown", "repeated")}
        for found in self._db.query(
            "SELECT status, COUNT(*) AS n, SUM(attempts > 1) AS again "
            f"FROM scheduled_deliveries {whose} GROUP BY status",
            params,
        ):
            sent[found["status"]] = found["n"]
            sent["repeated"] += found["again"]
        said = dict(row) if row else {}
        return {
            "since": said.get("since"),
            **{name: said.get(name) or 0 for name in counts},
            **{
                name: round(said[name], 1) if said.get(name) is not None else None for name in times
            },
            "deliveries": sent,
        }

    # -- results and deliveries ----------------------------------------------

    def hand_over(
        self,
        run_id: str,
        task_id: str,
        *,
        record: dict[str, Any],
        targets: list[tuple[str, dict[str, Any]]],
        at: float,
        **fields: Any,
    ) -> list[dict[str, Any]]:
        """A run's work is over and its result still has to get somewhere: both facts at
        once, before anything goes out. Returns its deliveries, none of them tried."""
        with self._db.transaction():
            self.save_run(run_id, record=record, **fields)
            for destination, target in targets:
                self._db.execute(
                    "INSERT INTO scheduled_deliveries "
                    "(run_id, destination, task_id, target_json, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending', ?) ON CONFLICT DO NOTHING",
                    (run_id, destination, task_id, json.dumps(target, sort_keys=True), at),
                )
        return self.deliveries(run_id)

    def deliveries(self, run_id: str) -> list[dict[str, Any]]:
        return self.deliveries_of([run_id]).get(run_id, [])

    def deliveries_of(self, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Each run's deliveries, in the order they go out. A run without any is absent."""
        found: dict[str, list[dict[str, Any]]] = {}
        for start in range(0, len(run_ids), 500):
            some = run_ids[start : start + 500]
            rows = self._db.query(
                "SELECT * FROM scheduled_deliveries WHERE run_id IN "
                f"({', '.join('?' for _ in some)}) ORDER BY rowid",
                some,
            )
            for row in rows:
                found.setdefault(row["run_id"], []).append(_sent(row))
        return found

    def pending_deliveries(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT * FROM scheduled_deliveries WHERE status = 'pending'")
        return [_sent(row) for row in rows]

    def save_delivery(self, run_id: str, destination: str, **fields: Any) -> None:
        unknown = set(fields) - set(_DELIVERY_COLUMNS)
        if unknown:
            raise ValueError(f"unknown delivery fields: {sorted(unknown)}")
        self._db.execute(
            f"UPDATE scheduled_deliveries SET {', '.join(f'{name} = ?' for name in fields)} "
            "WHERE run_id = ? AND destination = ?",
            (*fields.values(), run_id, destination),
        )

    def keep_result(self, run_id: str, task_id: str, text: str, *, cut: bool) -> None:
        self._db.execute(
            "INSERT INTO scheduled_results (run_id, task_id, text, cut) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET text = excluded.text, cut = excluded.cut",
            (run_id, task_id, text, int(cut)),
        )

    def forget_gone(self) -> None:
        """What a run said in a conversation the owner deleted goes with the conversation."""
        rows = self._db.query(
            "SELECT kept.run_id FROM scheduled_results kept "
            "JOIN scheduled_runs run ON run.id = kept.run_id "
            "WHERE run.session_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM sessions WHERE id = run.session_id)"
        )
        for row in rows:
            self._db.execute("DELETE FROM scheduled_results WHERE run_id = ?", (row["run_id"],))

    def result(self, run_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM scheduled_results WHERE run_id = ?", (run_id,))
        return {"text": row["text"], "cut": bool(row["cut"])} if row else None
