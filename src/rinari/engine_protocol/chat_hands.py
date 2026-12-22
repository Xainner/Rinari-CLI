"""Presencia's hands on the owner's chats (plan 0.4.6 §9.2, idea-presencia §9).

The tools (`rinari.tools.native.chat_hands`) exist only in the Presencia
conversation. The identity of who acts comes from the trusted turn, never
from the arguments. Presencia can:

- see the owner's projects and open a normal chat (not a child) in one, or a
  loose chat, starting it with her first message;
- write to any chat: it starts a turn, or joins the running one as a message
  the owner wrote would (or waits behind it, when she asks);
- stop a running turn;
- watch a chat: when the watched turn ends, its report wakes her, like a
  child's report wakes its mother. What she opens or sends is watched
  unless she says otherwise.

What she writes is not the owner's word in that chat: it goes with origin
`{kind: user, source: presence}`, which `_origin_kind` treats like a
mother's brief (it never counts as the owner asking for a rule, a quote or
a memory), and the app shows it as a message from Rinari.

A watched report waits in `chat_watches` until she reads it, so it survives
a restart of the Engine: `recover()` wakes her with what was left, and a
watched turn that died with the last process is reported as interrupted.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from pathlib import Path
from typing import Any

from rinari.engine_protocol import errors
from rinari.engine_protocol.errors import EngineProtocolError
from rinari.shared.clock import now_iso
from rinari.shared.errors import ConflictError, InvalidUsageError, NotFoundError

logger = logging.getLogger(__name__)

SOURCE = "presence"
REPORT_SOURCE = "chat_report"
PREFIX = (
    "[A message from Rinari, writing from the owner's Presencia conversation on the "
    "owner's behalf, not typed by the owner. Take it into account in this chat.]\n\n"
)
REPORT_TEXT_CHARS = 4000
SUMMARY_CHARS = 400
PROJECT_LIST_LIMIT = 50


class ChatHands:
    """Opens, writes to, stops and watches chats for the Presencia conversation."""

    def __init__(self, turns: Any) -> None:
        self._turns = turns
        self._services = turns._services
        self._lock = threading.Lock()
        # Reports steered into Presencia's running turn and not read yet.
        self._in_flight: dict[str, set[str]] = {}
        #: Set by the server: creates a session like `session.create`.
        self.create_session: Any = None

    # -- the tools -------------------------------------------------------------------

    def call(self, turn: Any, tool: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        watcher = turn.session_id
        if tool == "chat.projects":
            return self.projects(str(args.get("query") or ""))
        if tool == "chat.open":
            return self.open(watcher, args)
        if tool == "chat.send":
            return self.send(watcher, args)
        if tool == "chat.stop":
            return self.stop(watcher, str(args.get("session_id") or ""))
        if tool == "chat.watch":
            return self.watch(watcher, str(args.get("session_id") or ""), bool(args.get("stop")))
        raise InvalidUsageError(f"Unknown tool {tool}.")

    def projects(self, query: str = "") -> dict[str, Any]:
        needle = query.casefold().strip()
        rows = []
        for project in self._services.projects.list():
            if getattr(project, "archived", False):
                continue
            name = str(getattr(project, "name", "") or "")
            root = str(getattr(project, "canonical_root", "") or "")
            if needle and needle not in name.casefold() and needle not in root.casefold():
                continue
            rows.append({"id": project.id, "name": name, "root": root})
        return {
            "projects": rows[:PROJECT_LIST_LIMIT],
            "truncated": len(rows) > PROJECT_LIST_LIMIT,
            "note": "Without a project, chat.open opens a loose chat.",
        }

    def _project(self, ref: str) -> Any:
        """A project by id, name (any case) or folder."""
        ref = ref.strip()
        projects = [p for p in self._services.projects.list() if not getattr(p, "archived", False)]
        for project in projects:
            if project.id == ref:
                return project
        named = [p for p in projects if str(p.name or "").casefold() == ref.casefold()]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise InvalidUsageError(
                f"Several projects are called «{ref}»: "
                + ", ".join(f"{p.id} ({p.canonical_root})" for p in named)
                + ". Use its id."
            )
        with contextlib.suppress(OSError, ValueError):
            wanted = Path(ref).expanduser().resolve()
            for project in projects:
                if Path(project.canonical_root).resolve() == wanted:
                    return project
        names = ", ".join(f"«{p.name}»" for p in projects[:20]) or "none"
        raise NotFoundError(f"No project «{ref}». The owner's projects: {names}.")

    def open(self, watcher: str, args: dict[str, Any]) -> dict[str, Any]:
        from rinari import presence
        from rinari.application.model_selection import answers, require_selectable

        title = " ".join(str(args.get("title") or "").split())
        message = str(args.get("message") or "").strip()
        if not title or not message:
            raise InvalidUsageError("chat.open needs a title and a message.")
        # The model first: a wrong name leaves no empty chat behind.
        model = None
        if args.get("model"):
            model = self._services.models.resolve(
                str(args["model"]).strip(), str(args.get("provider") or "").strip() or None
            )
            require_selectable(
                self._services.ctx, model, self._services.providers.get(model.provider_id)
            )
        params: dict[str, Any] = {"title": title}
        project = None
        if args.get("project"):
            project = self._project(str(args["project"]))
            params["project_id"] = project.id
        else:
            params["chat"] = True
            me = self._services.sessions.show(watcher)
            if getattr(me, "rinari_profile_id", None):
                params["rinari_profile_id"] = me.rinari_profile_id
        if presence.chat_permissions(self._services.ctx) == "full-access":
            params["permission_profile"] = presence.PERMISSION_PROFILE
        if self.create_session is None:
            raise InvalidUsageError("Opening chats is not available here.")
        created = self.create_session(params)["session"]
        if model is not None:
            self._use_model(created["id"], model)
        delivered = self._deliver(watcher, created["id"], message, when="now")
        watching = args.get("watch", True) is not False
        if watching:
            self._watch(watcher, created["id"], delivered)
        result = {
            "session_id": created["id"],
            "title": created.get("title") or title,
            "project": project.name if project is not None else None,
            "permission_profile": created.get("permission_profile"),
            "turn_id": delivered.get("turn_id"),
            "watching": watching,
            "note": "It reports back here when its turn ends: end your turn."
            if watching
            else "Not watched: read it with rinari.session when you need it.",
        }
        if model is not None:
            provider = self._services.providers.get(model.provider_id)
            result["model"] = f"{provider.alias}/{model.alias}"
            if model.availability == "unavailable" and not answers(model):
                result["note"] += (
                    " Its provider did not list this model at the last refresh: if the "
                    "chat's turn fails, the model is not being served."
                )
        return result

    def _use_model(self, session_id: str, model: Any) -> None:
        """The chat runs on the model she was asked for, and the app's picker shows it."""
        from rinari.engine_protocol.messages import event

        record = self._services.sessions.set_model(session_id, model.id, model.provider_id)
        self._turns.emit_external(
            event(
                "session.model.changed",
                {
                    "session_id": record.id,
                    "provider_id": record.provider_id,
                    "model_id": record.model_id,
                },
            )
        )

    def _target(self, watcher: str, session_id: str) -> Any:
        if not session_id:
            raise InvalidUsageError("Give the chat's session_id (rinari.sessions lists them).")
        record = self._services.sessions.show(session_id)
        if record.id == watcher or getattr(record, "lineage_kind", None) == "presence":
            raise InvalidUsageError("That is this conversation.")
        if getattr(record, "agent_id", None):
            raise InvalidUsageError(
                "That chat belongs to an Agency agent: leave its team's chief an errand "
                "(agency.errand.create) instead of writing in it."
            )
        return record

    def send(self, watcher: str, args: dict[str, Any]) -> dict[str, Any]:
        record = self._target(watcher, str(args.get("session_id") or ""))
        message = str(args.get("message") or "").strip()
        if not message:
            raise InvalidUsageError("chat.send needs a message.")
        when = str(args.get("when") or "now")
        if when not in ("now", "after"):
            raise InvalidUsageError("when must be now or after.")
        delivered = self._deliver(watcher, record.id, message, when=when)
        watching = args.get("watch", True) is not False
        if watching:
            self._watch(watcher, record.id, delivered)
        return {
            "session_id": record.id,
            "title": record.title,
            **delivered,
            "watching": watching,
        }

    def _deliver(
        self, watcher: str, session_id: str, message: str, *, when: str, retry: bool = True
    ) -> dict[str, Any]:
        """Start a turn with the message, or join (now) or wait behind (after)
        the running one. Returns the delivery and the turn it belongs to."""
        origin = {"kind": "user", "source": SOURCE, "presence_session_id": watcher}
        if self._turns.has_active_turn(session_id):
            running = self._running_turn_id(session_id)
            if when == "after":
                self._turns.queue_add(
                    session_id,
                    PREFIX + message,
                    origin=origin,
                    display_message=message,
                )
                # The turn may have ended meanwhile: then the queue starts now.
                self._turns._start_next_queued(session_id)
                return {"delivery": "queued", "turn_id": None, "after_turn_id": running}
            result = self._turns.steer(
                session_id,
                message,
                prefix=PREFIX,
                source=SOURCE,
                origin_extra={"presence_session_id": watcher},
                queued_origin=origin,
            )
            delivery = result.get("delivery")
            if delivery == "steer":
                return {"delivery": "steer", "turn_id": result.get("turn_id") or running}
            return {"delivery": "queued", "turn_id": None, "after_turn_id": running}
        try:
            started = self._turns.start_turn(
                session_id,
                PREFIX + message,
                display_message=message,
                origin=origin,
            )
        except EngineProtocolError as exc:
            if exc.code == errors.TURN_RUNNING and retry:
                # A turn started meanwhile: join it (or wait behind it).
                return self._deliver(watcher, session_id, message, when=when, retry=False)
            raise ConflictError(exc.message) from exc
        return {"delivery": "turn", "turn_id": started.get("turn_id")}

    def _running_turn_id(self, session_id: str) -> str | None:
        with self._turns._lock:
            for active in self._turns._turns.values():
                if active.session_id == session_id and not active.done.is_set():
                    return active.turn_id
        return None

    def stop(self, watcher: str, session_id: str) -> dict[str, Any]:
        record = self._target(watcher, session_id)
        # She stopped it herself: no report of a cancelled turn wakes her.
        self._delete(watcher, record.id)
        try:
            result = self._turns.cancel_turn(record.id)
        except EngineProtocolError as exc:
            if exc.code == errors.NO_ACTIVE_TURN:
                return {"session_id": record.id, "status": "idle", "note": "Nothing was running."}
            raise
        return {"session_id": record.id, "status": result.get("status", "cancel_requested")}

    def watch(self, watcher: str, session_id: str, stop: bool = False) -> dict[str, Any]:
        record = self._target(watcher, session_id)
        if stop:
            self._delete(watcher, record.id)
            return {"session_id": record.id, "watching": False}
        running = self._running_turn_id(record.id)
        if running is None:
            raise InvalidUsageError(
                "That chat is not working now: there is nothing to wait for. Give it work "
                "with chat.send."
            )
        self._watch(watcher, record.id, {"turn_id": running})
        return {
            "session_id": record.id,
            "title": record.title,
            "turn_id": running,
            "watching": True,
            "note": "It reports back here when this turn ends: end your turn.",
        }

    # -- the store -------------------------------------------------------------------

    def _watch(self, watcher: str, session_id: str, delivered: dict[str, Any]) -> None:
        now = now_iso(self._services.ctx.clock)
        self._services.ctx.db.execute(
            "INSERT INTO chat_watches (watcher_session_id, session_id, turn_id, since_turn_id, "
            "state, report_json, created_at, updated_at) VALUES (?, ?, ?, ?, 'watching', NULL, "
            "?, ?) ON CONFLICT (watcher_session_id, session_id) DO UPDATE SET "
            "turn_id = excluded.turn_id, since_turn_id = excluded.since_turn_id, "
            "state = 'watching', report_json = NULL, updated_at = excluded.updated_at",
            (
                watcher,
                session_id,
                delivered.get("turn_id"),
                delivered.get("after_turn_id"),
                now,
                now,
            ),
        )

    def _delete(self, watcher: str, session_id: str) -> None:
        self._services.ctx.db.execute(
            "DELETE FROM chat_watches WHERE watcher_session_id = ? AND session_id = ?",
            (watcher, session_id),
        )

    def _rows(self, sql: str, params: tuple) -> list[dict[str, Any]]:
        rows = []
        for row in self._services.ctx.db.query(sql, params):
            item = dict(row)
            try:
                item["report"] = json.loads(item.get("report_json") or "null")
            except ValueError:
                item["report"] = None
            rows.append(item)
        return rows

    # -- reports ---------------------------------------------------------------------

    def report_turn(self, turn: Any) -> None:
        """Save the report of a watched turn as soon as it ends, before a queued
        turn starts in that chat."""
        try:
            rows = self._rows(
                "SELECT * FROM chat_watches WHERE session_id = ? AND state = 'watching'",
                (turn.session_id,),
            )
            origin = turn.origin or {}
            matched = [
                r
                for r in rows
                if r["turn_id"] == turn.turn_id
                # A message that waited: the turn it started, not one queued before it.
                or (
                    r["turn_id"] is None
                    and r["since_turn_id"] != turn.turn_id
                    and origin.get("source") == SOURCE
                    and origin.get("presence_session_id") == r["watcher_session_id"]
                )
            ]
            if not matched:
                return
            report = self._report_of(turn)
            now = now_iso(self._services.ctx.clock)
            for row in matched:
                self._services.ctx.db.execute(
                    "UPDATE chat_watches SET state = 'reported', report_json = ?, "
                    "turn_id = ?, updated_at = ? WHERE watcher_session_id = ? AND session_id = ?",
                    (
                        json.dumps(report, ensure_ascii=False),
                        turn.turn_id,
                        now,
                        row["watcher_session_id"],
                        row["session_id"],
                    ),
                )
            turn.chat_watchers = [row["watcher_session_id"] for row in matched]
        except Exception:
            logger.exception("chat watch report failed")

    def _report_of(self, turn: Any) -> dict[str, Any]:
        terminal = (turn.terminal_event or "turn.completed").removeprefix("turn.")
        result = getattr(turn, "goal_result", None)
        text = str(getattr(result, "content", "") or "").strip()
        report: dict[str, Any] = {
            "summary": " ".join(text.split())[:SUMMARY_CHARS],
            "text": text[:REPORT_TEXT_CHARS],
            "files": list(getattr(turn, "changed_paths", None) or [])[:50],
            "terminal": terminal,
            "turn_id": turn.turn_id,
        }
        left = getattr(result, "left", None)
        if left:
            report["left"] = list(left)[:10]
        error = getattr(turn, "goal_error", (None, None))
        if isinstance(error, tuple) and len(error) > 1 and error[1]:
            report["error"] = str(error[1])[:500]
        return report

    def after_turn(self, turn: Any) -> None:
        """Wake whoever watched this turn, and let a free Presencia read what
        waited for her."""
        try:
            for watcher in getattr(turn, "chat_watchers", None) or []:
                self.wake(watcher)
            with self._lock:
                self._in_flight.pop(turn.session_id, None)
            if (turn.terminal_event or "") != "turn.cancelled":
                self.wake(turn.session_id)
        except Exception:
            logger.exception("chat watch report failed")

    def wake(self, watcher: str) -> dict[str, Any] | None:
        """Presencia goes on once with the reports of the chats she watched."""
        if self._turns.presence_asleep(watcher):
            return None  # turned off: the reports wait for her (`presence_resumed`)
        pending = self._rows(
            "SELECT * FROM chat_watches WHERE watcher_session_id = ? AND state = 'reported' "
            "ORDER BY updated_at",
            (watcher,),
        )
        if not pending:
            return None
        titles: dict[str, str] = {}
        for row in pending:
            with contextlib.suppress(Exception):
                titles[row["session_id"]] = self._services.sessions.show(row["session_id"]).title
        reports = {row["session_id"]: _report_text(row["report"]) for row in pending}
        ids = [row["session_id"] for row in pending]
        names = ", ".join(f"«{titles.get(i, i)}»" for i in ids)
        if self._turns.has_active_turn(watcher):
            return self._steer_reports(watcher, pending, titles, reports)
        blocks = "\n\n".join(_block(row, titles.get(row["session_id"], "")) for row in pending)
        message = (
            f"[Harness: chats you were watching finished: {names}. A report is a claim, not "
            "proof: check it (rinari.session) before telling the owner it is done. Tell the "
            "owner what matters in a line or two, or carry on with what they asked that this "
            "unblocks.]\n\n" + blocks
        )
        try:
            started = self._turns.start_turn(
                watcher,
                message,
                display_message=names,
                origin={
                    "kind": "automation",
                    "source": REPORT_SOURCE,
                    "chats": ids,
                    "reports": reports,
                },
                memory_origin="automation",
            )
        except EngineProtocolError:
            return None
        self.reports_read(watcher, ids)
        return started

    def _steer_reports(
        self,
        watcher: str,
        pending: list[dict[str, Any]],
        titles: dict[str, str],
        reports: dict[str, str],
    ) -> dict[str, Any] | None:
        with self._lock:
            flying = self._in_flight.setdefault(watcher, set())
            fresh = [row for row in pending if row["session_id"] not in flying]
            if not fresh:
                return None
            flying.update(row["session_id"] for row in fresh)
        ids = [row["session_id"] for row in fresh]
        message = (
            "[Harness: while you work, chats you were watching finished. A report is a "
            "claim, not proof. Decide whether it changes what you are doing now.]\n\n"
            + "\n\n".join(_block(row, titles.get(row["session_id"], "")) for row in fresh)
        )
        try:
            result = self._turns.steer(
                watcher,
                message,
                prefix="",
                source=REPORT_SOURCE,
                display=", ".join(f"«{titles.get(i, i)}»" for i in ids),
                origin_extra={"chats": ids, "reports": {i: reports.get(i, "") for i in ids}},
                queue_if_idle=False,
            )
        except EngineProtocolError:
            result = {"delivery": "none"}
        if result.get("delivery") != "steer":
            self._forget_in_flight(watcher, ids)
            return None
        return result

    def reports_read(self, watcher: str, session_ids: list[str]) -> None:
        ids = [str(i) for i in session_ids or [] if i]
        if not ids:
            return
        marks = ", ".join("?" for _ in ids)
        self._services.ctx.db.execute(
            "DELETE FROM chat_watches WHERE watcher_session_id = ? AND state = 'reported' "
            f"AND session_id IN ({marks})",
            (watcher, *ids),
        )
        self._forget_in_flight(watcher, ids)

    def _forget_in_flight(self, watcher: str, ids: list[str]) -> None:
        with self._lock:
            flying = self._in_flight.get(watcher)
            if flying is not None:
                flying.difference_update(ids)

    def recover(self) -> None:
        """After a restart: a watched turn that died with the last process is
        reported as interrupted, and Presencia reads what waited for her."""
        try:
            now = now_iso(self._services.ctx.clock)
            for row in self._rows("SELECT * FROM chat_watches WHERE state = 'watching'", ()):
                if self._turns.has_active_turn(row["session_id"]):
                    continue
                report = {
                    "summary": "The Engine restarted while this chat was working; that turn "
                    "did not finish.",
                    "text": "The Engine restarted while this chat was working; that turn did "
                    "not finish. Look at the chat (rinari.session) before deciding what to do.",
                    "files": [],
                    "terminal": "interrupted",
                    "turn_id": row["turn_id"],
                }
                self._services.ctx.db.execute(
                    "UPDATE chat_watches SET state = 'reported', report_json = ?, updated_at = ? "
                    "WHERE watcher_session_id = ? AND session_id = ?",
                    (json.dumps(report), now, row["watcher_session_id"], row["session_id"]),
                )
            watchers = {
                row["watcher_session_id"]
                for row in self._rows(
                    "SELECT watcher_session_id FROM chat_watches WHERE state = 'reported'", ()
                )
            }
            for watcher in watchers:
                self.wake(watcher)
        except Exception:
            logger.exception("chat watch recovery failed")


def _report_text(report: Any) -> str:
    report = report if isinstance(report, dict) else {}
    return str(report.get("text") or report.get("summary") or "")


def _block(row: dict[str, Any], title: str) -> str:
    report = row["report"] if isinstance(row["report"], dict) else {}
    files = report.get("files") or []
    head = f"«{title or row['session_id']}» ({report.get('terminal') or 'completed'}" + (
        f", {len(files)} files changed" if files else ""
    )
    lines = [head + f", session {row['session_id']}):", _report_text(report) or "(no text)"]
    for item in report.get("left") or []:
        if isinstance(item, dict) and item.get("what"):
            lines.append(
                f"- left: {item['what']}" + (f": {item['why']}" if item.get("why") else "")
            )
    if report.get("error"):
        lines.append(f"Error: {report['error']}")
    return "\n".join(lines)


__all__ = ["PREFIX", "REPORT_SOURCE", "SOURCE", "ChatHands"]
