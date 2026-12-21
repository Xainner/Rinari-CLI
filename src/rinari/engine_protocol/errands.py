"""Errands between environments (plan «Entornos», E6a, D16-D20).

A conversation asks another of the owner's environments (the server, another
computer) to do a step there: «búscalo en la PC». It is not a child session:
two Engines, each with its own process, data and disk. The Engines never talk
to each other; the host of the Engine that asks routes (the desktop app, the
Gateway):

1. The model calls ``environment.errand``. The Engine keeps the errand
   (``errands_out``) and asks its host through the ChannelBroker (binding
   ``environment``). The host checks the environment is online, starts the
   errand there and answers at once: the turn does not wait for the result
   (D16).
2. In the other environment the host calls ``environment.errand.start``. The
   errand runs in that Engine's errand conversation for the asking
   conversation (``errands_in``, one per asking conversation, its errands in
   a queue, D19), in a turn of origin ``environment``. That turn counts as the
   owner for what it can do and takes the permissions of the conversation it
   runs in; what needs the owner's own words reads the owner's message, never
   the instruction Rinari wrote (D17). It cannot send an errand of its own (one
   hop, N2).
3. When that turn ends the Engine says so (``environment.errand.finished``)
   and the host passes the report to the Engine that asked
   (``environment.errand.report``). The report wakes the conversation, in its
   running turn or in a new one that answers in the same window or chat
   (D16). Errands sent one after another from reports are counted and cut at
   ``MAX_CHAIN``; a message from the owner resets the count (D18).

Open errands are kept in the Engine that asked. A host that restarts or
reconnects lists them (``environment.errand.list``) and asks the other
environment how they ended (``environment.errand.get``) instead of making a
report up (D18).
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rinari.application.session_service import SESSION_STATE_ARCHIVED, SESSION_STATE_CLOSED
from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.engine_protocol.messages import event
from rinari.tools.outcome import uncertain_data

logger = logging.getLogger(__name__)

ERRAND_TOOL = "environment.errand"
#: The ChannelBroker binding the host routes errands by.
ENVIRONMENT_BINDING = "environment"
#: The origin kind of an errand's turn in the environment that does it.
ORIGIN_KIND = "environment"
#: `origin.source` of the turn a report wakes in the conversation that asked.
REPORT_SOURCE = "errand_report"
#: `sessions.lineage_kind` of an errand conversation.
LINEAGE_ERRAND = "errand"
#: Errands in a row without a message from the owner (D18).
MAX_CHAIN = 8
INSTRUCTION_MAX = 8000
OWNER_MESSAGE_MAX = 8000
REPORT_TEXT_CHARS = 8000
SUMMARY_CHARS = 400
REASON_CHARS = 2000
MAX_REPORT_FILES = 50
MAX_ID = 128
MAX_LIST = 200
FINAL = ("done", "failed", "interrupted")
OUT_STATES = ("requested", "running", *FINAL)
IN_STATES = ("queued", "running", *FINAL)
#: The chats an errand can come from (environments.CHANNELS).
REPLY_KEYS = frozenset({"channel", "chat"})
_CLOSED = (SESSION_STATE_CLOSED, SESSION_STATE_ARCHIVED)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _dump(value: Any) -> str | None:
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else None


def _text(value: Any, field: str, limit: int, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise EngineProtocolError(
            INVALID_PARAMS,
            f"Param {field!r} must be a {'non-empty ' if required else ''}string of at most "
            f"{limit} characters.",
        )
    return value.strip() or None


def _ident(value: Any, field: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_ID:
        raise EngineProtocolError(INVALID_PARAMS, f"Param {field!r} must be a short string.")
    return value


def _environment_ref(value: Any, field: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise EngineProtocolError(INVALID_PARAMS, f"Param {field!r} must be {{id, name}}.")
    name = " ".join(str(value.get("name") or "").split())[:64]
    if not name:
        raise EngineProtocolError(INVALID_PARAMS, f"Param '{field}.name' must be a string.")
    return {"id": _ident(value.get("id"), f"{field}.id"), "name": name}


def _reply(value: Any) -> dict[str, str] | None:
    """The chat the errand was asked from: the host's own reference, opaque here."""
    from rinari.engine_protocol.environments import CHANNELS

    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or set(value) - REPLY_KEYS
        or value.get("channel") not in CHANNELS
    ):
        raise EngineProtocolError(
            INVALID_PARAMS, "Param 'reply' must be {channel, chat?} with a chat channel."
        )
    reply = {"channel": value["channel"]}
    if value.get("chat") is not None:
        reply["chat"] = _ident(value["chat"], "reply.chat")
    return reply


def clean_report(value: Any) -> dict[str, Any]:
    """What a report may carry, bounded: text, summary, files, where it ran, why it failed."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'report' must be an object.")
    report: dict[str, Any] = {}
    text = value.get("text")
    if isinstance(text, str) and text.strip():
        report["text"] = text.strip()[:REPORT_TEXT_CHARS]
    summary = value.get("summary")
    if isinstance(summary, str) and summary.strip():
        report["summary"] = " ".join(summary.split())[:SUMMARY_CHARS]
    elif "text" in report:
        report["summary"] = " ".join(report["text"].split())[:SUMMARY_CHARS]
    files = value.get("files")
    if isinstance(files, list):
        report["files"] = [
            item for item in files if isinstance(item, str) and 0 < len(item) <= 1024
        ][:MAX_REPORT_FILES]
    for key, limit in (("session_id", MAX_ID), ("turn_id", MAX_ID), ("terminal", 32)):
        item = value.get(key)
        if isinstance(item, str) and 0 < len(item) <= limit:
            report[key] = item
    error = value.get("error")
    if isinstance(error, str) and error.strip():
        report["error"] = error.strip()[:REASON_CHARS]
    return report


class ErrandStore:
    """Tables `errands_out` (the Engine that asked) and `errands_in` (the one that does it)."""

    def __init__(self, db: Any) -> None:
        self._db = db

    # -- asked from here --------------------------------------------------------

    def out_insert(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        self._db.execute(
            "INSERT INTO errands_out (errand_id, session_id, turn_id, environment_id, "
            "environment_name, instruction, owner_message, chain, via_json, state, reported, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', 1, ?, ?)",
            (
                row["errand_id"],
                row["session_id"],
                row["turn_id"],
                row["environment_id"],
                row["environment_name"],
                row["instruction"],
                row.get("owner_message"),
                int(row.get("chain") or 0),
                _dump(row.get("via")),
                now,
                now,
            ),
        )
        return self.out_get(row["errand_id"]) or {}

    def out_get(self, errand_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM errands_out WHERE errand_id = ?", (errand_id,))
        return _out(row) if row is not None else None

    def out_running(self, errand_id: str, target_session_id: str | None) -> None:
        """The host started it there; a report that came first is not undone."""
        self._db.execute(
            "UPDATE errands_out SET state = 'running', target_session_id = "
            "COALESCE(?, target_session_id), updated_at = ? "
            "WHERE errand_id = ? AND state = 'requested'",
            (target_session_id, _now(), errand_id),
        )

    def out_finish(self, errand_id: str, state: str, report: dict[str, Any], *, wake: bool) -> bool:
        """Its end, once: the first report wins. Returns whether this one counted."""
        cursor = self._db.execute(
            "UPDATE errands_out SET state = ?, report_json = ?, reported = ?, "
            "target_session_id = COALESCE(?, target_session_id), updated_at = ? "
            "WHERE errand_id = ? AND state IN ('requested', 'running')",
            (
                state,
                _dump(report),
                0 if wake else 1,
                report.get("session_id"),
                _now(),
                errand_id,
            ),
        )
        return bool(getattr(cursor, "rowcount", 0))

    def out_unreported(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT * FROM errands_out WHERE session_id = ? AND reported = 0 "
            "ORDER BY updated_at, rowid",
            (session_id,),
        )
        return [_out(row) for row in rows]

    def out_mark_reported(self, errand_ids: list[str]) -> None:
        for errand_id in errand_ids:
            self._db.execute(
                "UPDATE errands_out SET reported = 1 WHERE errand_id = ?", (errand_id,)
            )

    def out_list(self, *, open_only: bool) -> list[dict[str, Any]]:
        sql = "SELECT * FROM errands_out"
        if open_only:
            sql += " WHERE state IN ('requested', 'running')"
        rows = self._db.query(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (MAX_LIST,))
        return [_out(row) for row in rows]

    # -- done here ---------------------------------------------------------------

    def in_insert(self, row: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        self._db.execute(
            "INSERT INTO errands_in (errand_id, source_environment_id, source_environment_name, "
            "source_session_id, session_id, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
            (
                row["errand_id"],
                row["source_environment_id"],
                row["source_environment_name"],
                row["source_session_id"],
                row["session_id"],
                now,
                now,
            ),
        )
        return self.in_get(row["errand_id"]) or {}

    def in_get(self, errand_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM errands_in WHERE errand_id = ?", (errand_id,))
        return _in(row) if row is not None else None

    def in_conversation(self, environment_id: str, session_id: str) -> str | None:
        """The errand conversation of an asking conversation, its latest one."""
        row = self._db.query_one(
            "SELECT session_id FROM errands_in WHERE source_environment_id = ? "
            "AND source_session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (environment_id, session_id),
        )
        return row["session_id"] if row is not None else None

    def in_running(self, errand_id: str, turn_id: str) -> None:
        self._db.execute(
            "UPDATE errands_in SET state = 'running', turn_id = ?, updated_at = ? "
            "WHERE errand_id = ? AND state = 'queued'",
            (turn_id, _now(), errand_id),
        )

    def in_finish(self, errand_id: str, state: str, report: dict[str, Any]) -> bool:
        cursor = self._db.execute(
            "UPDATE errands_in SET state = ?, report_json = ?, updated_at = ? "
            "WHERE errand_id = ? AND state IN ('queued', 'running')",
            (state, _dump(report), _now(), errand_id),
        )
        return bool(getattr(cursor, "rowcount", 0))

    def in_open(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT * FROM errands_in WHERE state IN ('queued', 'running')")
        return [_in(row) for row in rows]

    def in_list(self, *, open_only: bool) -> list[dict[str, Any]]:
        sql = "SELECT * FROM errands_in"
        if open_only:
            sql += " WHERE state IN ('queued', 'running')"
        rows = self._db.query(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (MAX_LIST,))
        return [_in(row) for row in rows]


def _out(row: Any) -> dict[str, Any]:
    return {
        "errand_id": row["errand_id"],
        "direction": "out",
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "environment": {"id": row["environment_id"], "name": row["environment_name"]},
        "instruction": row["instruction"],
        "owner_message": row["owner_message"],
        "chain": int(row["chain"] or 0),
        "via": _load(row["via_json"]),
        "state": row["state"],
        "target_session_id": row["target_session_id"],
        "report": _load(row["report_json"]),
        "reported": bool(row["reported"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _in(row: Any) -> dict[str, Any]:
    return {
        "errand_id": row["errand_id"],
        "direction": "in",
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "source": {
            "environment": {
                "id": row["source_environment_id"],
                "name": row["source_environment_name"],
            },
            "session_id": row["source_session_id"],
        },
        "state": row["state"],
        "report": _load(row["report_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _public(errand: dict[str, Any]) -> dict[str, Any]:
    """What the protocol shows: neither the owner's message nor the window it came from."""
    return {key: value for key, value in errand.items() if key not in ("owner_message", "via")}


class Errands:
    """Both ends of an errand in one Engine (see the module docstring)."""

    def __init__(self, turns: Any) -> None:
        self._turns = turns
        self._services = turns._services
        self._lock = threading.RLock()
        # This Engine as another environment sees it: {id, name}. The server sets it.
        self.here: Any = None
        # Reports steered into a running turn and not read yet, by conversation.
        self._in_flight: dict[str, set[str]] = {}

    @property
    def store(self) -> ErrandStore:
        return ErrandStore(self._services.ctx.db)

    def _emit(self, errand: dict[str, Any], name: str = "environment.errand.updated") -> None:
        # No top-level session_id: every window and the host get it.
        self._turns.emit_external(event(name, {"errand": _public(errand)}))

    def _busy(self, session_id: str) -> bool:
        with self._turns._lock:
            return any(
                not active.done.is_set() and active.session_id == session_id
                for active in self._turns._turns.values()
            )

    def _here(self) -> dict[str, str] | None:
        with contextlib.suppress(Exception):
            here = self.here() if callable(self.here) else None
            if isinstance(here, dict) and here.get("id"):
                return {"id": str(here["id"]), "name": str(here.get("name") or "")}
        return None

    # -- asking (the Engine whose conversation needs another environment) ------

    def in_errand(self, turn: Any) -> bool:
        """Whether this turn does an errand for another environment (one hop, N2).

        It comes from the turn's origin, never from the model's arguments. A
        child opened by an errand's turn is in the errand too.
        """
        origin = turn.origin or {}
        if origin.get("kind") == ORIGIN_KIND:
            return True
        if origin.get("source") not in ("child_brief", "parent_message"):
            return False
        with contextlib.suppress(Exception):
            from rinari.children.store import ChildStore

            children = ChildStore(self._services.ctx.db)
            current = turn.session_id
            for _ in range(4):
                child = children.get(current)
                if child is None:
                    return False
                current = child.parent_session_id
                record = self._services.sessions.show(current)
                if getattr(record, "lineage_kind", None) == LINEAGE_ERRAND:
                    return True
        return False

    def announce(self, turn: Any) -> list[dict[str, Any]]:
        """The environments this turn may send an errand to (none inside an errand)."""
        host = self._turns.host
        if host is None or self.in_errand(turn):
            return []
        return host.environments()

    def request(self, turn: Any, args: dict[str, Any], ctx: Any) -> Any:
        """`environment.errand`: keep it, ask the host, return without waiting (D16)."""
        from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult

        def refuse(code: Any, message: str, data: dict[str, Any] | None = None) -> Any:
            return ToolResult(ok=False, data=data, error=ToolErrorInfo(code, message))

        host = self._turns.host
        environments = host.environments() if host is not None else []
        if not environments:
            return refuse(
                ToolErrorCode.UNSUPPORTED,
                "No other environment of the owner is reachable from here: there is nowhere "
                "to send an errand. Tell the owner.",
            )
        if self.in_errand(turn):
            return refuse(
                ToolErrorCode.POLICY_DENIED,
                "This conversation is doing an errand for another environment, and an errand "
                "cannot send another one. Do the step here if you can; if not, say in your "
                "report what is left and where.",
            )
        chain = int(getattr(turn, "errand_chain", 0) or 0)
        if chain >= MAX_CHAIN:
            return refuse(
                ToolErrorCode.POLICY_DENIED,
                f"{MAX_CHAIN} errands in a row without a message from the owner: do not send "
                "another. Tell the owner what is done and what is pending.",
            )
        names = [item["name"] for item in environments]
        target = host.environment(str(args.get("environment") or ""))
        if target is None:
            return refuse(
                ToolErrorCode.NOT_FOUND,
                f"No environment called «{args.get('environment')}». Reachable: "
                + ", ".join(f"«{name}»" for name in names)
                + ".",
                {"environments": names},
            )
        # Offline (a PC turned off, its app closed): the host keeps the errand
        # and starts it when that environment connects (living on the server,
        # piece 6). A host that cannot keep it refuses, as before.
        offline = not target["online"]
        instruction = str(args.get("instruction") or "").strip()
        if not instruction:
            return refuse(ToolErrorCode.INVALID_ARGUMENT, "Write the instruction.")
        services = self._services
        errand_id = services.ctx.ids.new("errand")
        owner_message = (getattr(turn, "owner_text", "") or "").strip()[:OWNER_MESSAGE_MAX] or None
        title = None
        with contextlib.suppress(Exception):
            title = services.sessions.show(turn.session_id).title
        errand = self.store.out_insert(
            {
                "errand_id": errand_id,
                "session_id": turn.session_id,
                "turn_id": turn.turn_id,
                "environment_id": target["id"],
                "environment_name": target["name"],
                "instruction": instruction,
                "owner_message": owner_message,
                "chain": chain,
                "via": turn.via,
            }
        )
        source: dict[str, Any] = {"session_id": turn.session_id}
        if title:
            source["title"] = title
        here = self._here()
        if here is not None:
            source["environment"] = here
        arguments: dict[str, Any] = {
            "errand_id": errand_id,
            "environment": {"id": target["id"], "name": target["name"]},
            "instruction": instruction,
            "owner_message": owner_message,
            "from": source,
        }
        if turn.via:
            arguments["via"] = dict(turn.via)
        if offline:
            arguments["queue"] = True
        bound = SimpleNamespace(
            channel={"binding_id": ENVIRONMENT_BINDING, "capabilities": [ERRAND_TOOL]},
            operation_id=turn.operation_id or turn.turn_id,
            turn_id=turn.turn_id,
            session_id=turn.session_id,
            cancel_requested=turn.cancel_requested,
            done=turn.done,
        )
        self._emit(errand)
        result = self._turns.channels.call(
            bound, self._turns._activity_cb(turn), ERRAND_TOOL, arguments, ctx
        )
        if result.ok and offline and (result.data or {}).get("queued") is True:
            self._emit(self.store.out_get(errand_id) or errand)
            return ToolResult(
                ok=True,
                data={
                    "errand_id": errand_id,
                    "environment": target["name"],
                    "state": "queued",
                    "note": (
                        f"«{target['name']}» is not connected now. The errand waits and starts "
                        "when it connects; its report wakes this conversation then. Tell the "
                        "owner it will run once that environment is back, and end your turn "
                        "unless you have other work here. Do not poll it."
                    ),
                },
            )
        if result.ok:
            data = result.data if isinstance(result.data, dict) else {}
            target_session = data.get("session_id")
            self.store.out_running(
                errand_id, target_session if isinstance(target_session, str) else None
            )
            self._emit(self.store.out_get(errand_id) or errand)
            return ToolResult(
                ok=True,
                data={
                    "errand_id": errand_id,
                    "environment": target["name"],
                    "state": "sent",
                    "note": (
                        "The errand is on its way. End your turn now unless you have other "
                        "work here: its report wakes this conversation. Do not poll it."
                    ),
                },
            )
        data = result.data if isinstance(result.data, dict) else {}
        if data.get("state") == "uncertain":
            # The host may still have started it: its report would wake us.
            return ToolResult(
                ok=False,
                data=uncertain_data({"errand_id": errand_id, "state": "uncertain"}),
                error=ToolErrorInfo(
                    ToolErrorCode.TIMEOUT,
                    "The host did not confirm the errand; it may still run, and its report "
                    "would wake this conversation. Do not send it again without asking.",
                ),
            )
        message = result.error.message if result.error is not None else "The host refused it."
        if self.store.out_finish(errand_id, "failed", {"error": message}, wake=False):
            self._emit(self.store.out_get(errand_id) or errand)
        return ToolResult(ok=False, data={"errand_id": errand_id, **data}, error=result.error)

    def report(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.errand.report`: how an errand ended, from the host (D16, D18)."""
        errand_id = _ident(params.get("errand_id"), "errand_id")
        state = params.get("state")
        if state not in FINAL:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Param 'state' must be one of {', '.join(FINAL)}."
            )
        report = clean_report(params.get("report"))
        store = self.store
        if store.out_get(errand_id) is None:
            return {"status": "unknown"}
        if not store.out_finish(errand_id, state, report, wake=True):
            return {"status": "already"}
        errand = store.out_get(errand_id) or {}
        self._emit(errand)
        self.wake(errand["session_id"])
        return {"status": "recorded"}

    def wake(self, session_id: str) -> dict[str, Any] | None:
        """The reports that came in go to their conversation: its turn, or a new one."""
        if self._turns.presence_asleep(session_id):
            return None  # Presencia turned off: they wait for her (`presence_resumed`)
        with self._lock:
            flying = self._in_flight.get(session_id, set())
            pending = [
                e for e in self.store.out_unreported(session_id) if e["errand_id"] not in flying
            ]
            if not pending:
                return None
            try:
                record = self._services.sessions.show(session_id)
            except Exception:
                return None
            if record.state in _CLOSED:
                return None  # it waits until the conversation is open again
            names = ", ".join(dict.fromkeys(f"«{e['environment']['name']}»" for e in pending))
            reports = {e["errand_id"]: _report_text(e) for e in pending}
            ids = [e["errand_id"] for e in pending]
            # Where each one was done, for the line the chat shows.
            places = {e["errand_id"]: e["environment"]["name"] for e in pending}
            # The files each one changed there, for the window to list (D20).
            files = {
                e["errand_id"]: list((e.get("report") or {}).get("files") or [])
                for e in pending
                if (e.get("report") or {}).get("files")
            }
            shown = {"errands": ids, "reports": reports, "environments": places}
            if files:
                shown["report_files"] = files
            blocks = "\n\n".join(_report_block(e) for e in pending)
            if self._busy(session_id):
                message = (
                    "[Harness: while you work, errands you sent to other environments of the "
                    "owner reported back. A report is a claim, not proof. Decide whether it "
                    "changes what you are doing now; if not, go on and use it when it "
                    "matters.]\n\n" + blocks
                )
                self._in_flight.setdefault(session_id, set()).update(ids)
                try:
                    result = self._turns.steer(
                        session_id,
                        message,
                        prefix="",
                        source=REPORT_SOURCE,
                        display=names,
                        origin_extra=shown,
                        queue_if_idle=False,
                    )
                except EngineProtocolError:
                    result = {"delivery": "none"}
                if result.get("delivery") != "steer":
                    # Its turn just ended: the end wakes it with them.
                    self._forget(session_id, ids)
                    return None
                return result
            message = (
                "[Harness: errands you sent to other environments of the owner reported "
                "back. A report is a claim, not proof: check what you can before saying it "
                "is done. Carry on with what the owner asked that these results unblock, or "
                "tell the owner the outcome in one or two lines.]\n\n" + blocks
            )
            via = next((e["via"] for e in pending if isinstance(e.get("via"), dict)), None)
            chain = max(e["chain"] for e in pending) + 1
            try:
                started = self._turns.start_turn(
                    session_id,
                    message,
                    display_message=names,
                    origin={
                        "kind": "automation",
                        "source": REPORT_SOURCE,
                        **shown,
                        "errand_chain": chain,
                    },
                    memory_origin="automation",
                    via=via,
                )
            except EngineProtocolError:
                return None
            self.store.out_mark_reported(ids)
            return started

    def reports_read(self, session_id: str, errand_ids: list[str]) -> None:
        """The conversation read these reports inside its turn."""
        ids = [str(item) for item in errand_ids or [] if item]
        if not ids:
            return
        self.store.out_mark_reported(ids)
        self._forget(session_id, ids)

    def _forget(self, session_id: str, ids: list[str]) -> None:
        with self._lock:
            flying = self._in_flight.get(session_id)
            if flying is None:
                return
            flying.difference_update(ids)
            if not flying:
                self._in_flight.pop(session_id, None)

    # -- doing (the Engine of the environment asked) -------------------------------

    def start(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.errand.start`: run it here, in the asking conversation's errand
        conversation (D19). The same errand twice is the same errand."""
        errand_id = _ident(params.get("errand_id"), "errand_id")
        store = self.store
        existing = store.in_get(errand_id)
        if existing is not None:
            return {"errand": _public(existing), "created": False}
        source = params.get("from")
        if not isinstance(source, dict):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'from' must be {environment, session_id, title?}."
            )
        environment = _environment_ref(source.get("environment"), "from.environment")
        source_session = _ident(source.get("session_id"), "from.session_id")
        source_title = _text(source.get("title"), "from.title", 200)
        instruction = _text(
            params.get("instruction"), "instruction", INSTRUCTION_MAX, required=True
        )
        owner_message = _text(params.get("owner_message"), "owner_message", OWNER_MESSAGE_MAX)
        reply = _reply(params.get("reply"))
        from rinari.engine_protocol.environments import parse_via

        via = parse_via(params.get("via"))
        with self._lock:
            session_id = self._conversation(environment, source_session, source_title)
            errand = store.in_insert(
                {
                    "errand_id": errand_id,
                    "source_environment_id": environment["id"],
                    "source_environment_name": environment["name"],
                    "source_session_id": source_session,
                    "session_id": session_id,
                }
            )
        origin: dict[str, Any] = {
            "kind": ORIGIN_KIND,
            "errand_id": errand_id,
            "environment": environment,
            "session_id": source_session,
            "request": instruction,
        }
        if owner_message:
            origin["owner_message"] = owner_message
        if reply is not None:
            origin["reply"] = reply
        if via is not None:
            origin["via"] = via
        message = _brief(environment["name"], instruction, owner_message, reply)
        try:
            self._turns.start_turn(
                session_id,
                message,
                display_message=instruction,
                origin=origin,
                memory_origin="automation",
                via=via,
            )
        except EngineProtocolError as exc:
            from rinari.engine_protocol import errors

            if exc.code != errors.TURN_RUNNING:
                self._finish(errand, "failed", {"error": exc.message, "session_id": session_id})
                raise
            # Another errand works: this one waits its turn, with its own report.
            try:
                self._turns.queue_add(
                    session_id,
                    message,
                    origin=origin,
                    display_message=instruction,
                    memory_origin="automation",
                )
            except EngineProtocolError as queued:
                self._finish(errand, "failed", {"error": queued.message, "session_id": session_id})
                raise
        errand = store.in_get(errand_id) or errand
        return {"errand": _public(errand), "created": True}

    def _conversation(
        self, environment: dict[str, str], source_session: str, title: str | None
    ) -> str:
        """The one errand conversation of this asking conversation, made again if gone."""
        services = self._services
        existing = self.store.in_conversation(environment["id"], source_session)
        if existing is not None:
            with contextlib.suppress(Exception):
                record = services.sessions.show(existing)
                if record.state not in _CLOSED:
                    return record.id
        cwd: Path = services.ctx.home / "workspaces" / services.ctx.ids.new("chat")
        cwd.mkdir(parents=True, exist_ok=True)
        record = services.sessions.new(
            cwd=cwd,
            title=title or None,
            forced_chat=True,
            default_mode="build",
        )
        brief = {
            "environment_id": environment["id"],
            "environment_name": environment["name"],
            "session_id": source_session,
        }
        if title:
            brief["title"] = title
        services.ctx.session_repo.set_lineage(record.id, None, LINEAGE_ERRAND, brief)
        with contextlib.suppress(Exception):
            from rinari.engine_protocol.snapshots import session_to_dict

            # Announced again with its lineage, so every window shows it as an errand's.
            self._turns.emit_external(
                event(
                    "session.created",
                    {"session": session_to_dict(services.sessions.show(record.id))},
                )
            )
        return record.id

    def started(self, origin: dict[str, Any] | None, turn_id: str) -> None:
        """An errand's turn began (at once or from the queue)."""
        errand_id = (origin or {}).get("errand_id")
        if (origin or {}).get("kind") != ORIGIN_KIND or not isinstance(errand_id, str):
            return
        with contextlib.suppress(Exception):
            self.store.in_running(errand_id, turn_id)
            errand = self.store.in_get(errand_id)
            if errand is not None:
                self._emit(errand)

    def after_turn(self, turn: Any) -> None:
        """An errand's turn ended here: say how. A conversation that asked may go on."""
        try:
            origin = turn.origin or {}
            errand_id = origin.get("errand_id")
            if origin.get("kind") == ORIGIN_KIND and isinstance(errand_id, str):
                errand = self.store.in_get(errand_id)
                if errand is not None:
                    terminal = (turn.terminal_event or "turn.completed").removeprefix("turn.")
                    state = {"completed": "done", "failed": "failed"}.get(terminal, "interrupted")
                    result = getattr(turn, "goal_result", None)
                    report: dict[str, Any] = {
                        "text": str(getattr(result, "content", "") or ""),
                        "files": list(getattr(turn, "changed_paths", None) or []),
                        "session_id": turn.session_id,
                        "turn_id": turn.turn_id,
                        "terminal": terminal,
                    }
                    error = getattr(turn, "goal_error", ("", ""))
                    if error and error[1]:
                        report["error"] = str(error[1])
                    self._finish(errand, state, clean_report(report))
            with self._lock:
                self._in_flight.pop(turn.session_id, None)
            if (turn.terminal_event or "") != "turn.cancelled":
                self.wake(turn.session_id)
        except Exception:
            logger.exception("errand after-turn failed")

    def _finish(self, errand: dict[str, Any], state: str, report: dict[str, Any]) -> None:
        if self.store.in_finish(errand["errand_id"], state, report):
            done = self.store.in_get(errand["errand_id"]) or errand
            self._emit(done, "environment.errand.finished")

    def recover(self) -> None:
        """At start: an errand that was queued or running here died with the process."""
        with contextlib.suppress(Exception):
            for errand in self.store.in_open():
                self.store.in_finish(
                    errand["errand_id"],
                    "interrupted",
                    {
                        "error": "This environment restarted before the errand finished.",
                        "session_id": errand["session_id"],
                    },
                )

    # -- the host's view ------------------------------------------------------------

    def list(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.errand.list`: the errands asked from here (`out`) or done here (`in`)."""
        direction = params.get("direction", "out")
        if direction not in ("out", "in"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'direction' must be out or in.")
        open_only = params.get("open", True)
        if not isinstance(open_only, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'open' must be a boolean.")
        store = self.store
        rows = (
            store.out_list(open_only=open_only)
            if direction == "out"
            else store.in_list(open_only=open_only)
        )
        return {"errands": [_public(row) for row in rows]}

    def get(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.errand.get`: one errand, done here or asked from here."""
        errand_id = _ident(params.get("errand_id"), "errand_id")
        store = self.store
        errand = store.in_get(errand_id) or store.out_get(errand_id)
        return {"errand": _public(errand) if errand is not None else None}


def _report_text(errand: dict[str, Any]) -> str:
    report = errand.get("report") or {}
    return str(report.get("text") or report.get("error") or "")


def _report_block(errand: dict[str, Any]) -> str:
    report = errand.get("report") or {}
    files = report.get("files") or []
    head = f"«{errand['environment']['name']}» ({errand['state']}"
    if files:
        head += f", {len(files)} files changed there"
    head += f") — errand: {' '.join(errand['instruction'].split())[:300]}"
    body = str(report.get("text") or "").strip() or "(no text)"
    if report.get("error"):
        body += f"\nError: {report['error']}"
    if files:
        shown = ", ".join(files[:20])
        body += f"\nFiles there: {shown}" + (" …" if len(files) > 20 else "")
    return f"{head}:\n{body}"


def _brief(
    source: str, instruction: str, owner_message: str | None, reply: dict[str, str] | None
) -> str:
    """What the model that does the errand reads (the chat shows the instruction)."""
    parts = [
        f"[Errand from «{source}», another of the owner's environments: Rinari there asked "
        "you to do this step here, in this environment, and gets your report. When you "
        "finish, end with a short report: what you did, what you found or changed, the "
        "paths of the files involved, and what is left. You cannot send errands of your own.]"
    ]
    if owner_message:
        parts.append(f"What the owner wrote there:\n{owner_message}")
    if reply is not None:
        parts.append(
            f"The owner asked from their {reply['channel']} chat: owner.deliver sends text and "
            "files there directly if they asked for something to be sent."
        )
    parts.append(f"Errand:\n{instruction}")
    return "\n\n".join(parts)
