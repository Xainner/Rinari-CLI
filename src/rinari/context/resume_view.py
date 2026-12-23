"""What a conversation goes on with after an interruption, or a long pause with work left.

It is built from what is stored and from the disk as it is now, without a model call: what
the owner asked for, what was done and has its result, which calls ended nobody knows how,
what changed since, the next step, and what to check before anything is done again. Every
item names the turn, the call or the record that says it; what nothing stored says is to be
checked.

The model gets it once, in a note after the message that goes on (`render`), and clients the
same as codes and data. A turn that comes after one that ended well pays some indexed reads
for it and its request does not change.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rinari.context.compact_state import as_called, changed_paths
from rinari.runtime.durable_history import StoredResults
from rinari.sessions.turn_lock import is_held, lock_path
from rinari.shared.copies import work_tree
from rinari.shared.redaction import redact_text
from rinari.storage.records import SessionMessageRecord, SessionRecord
from rinari.tools.definition import command_text

#: Work that was left, taken up again this long after, is told (seconds).
PAUSE_S = 4 * 3600
#: The most the note adds to the one request that takes it (about 750 tokens).
MAX_CHARS = 3_000
#: Files of the work looked at on disk, and the largest that is read to compare it.
MAX_FILES = 20
MAX_FILE_BYTES = 8 * 1024 * 1024
#: A file system may round the time of a write up.
_CLOCK_SLACK_S = 2.0

_ENDS = {
    "turn.completed": "completed",
    "turn.failed": "failed",
    "turn.cancelled": "cancelled",
    "turn.stopped": "stopped",
}
_WRITES = ("fs.write", "fs.patch")


def resume_view(
    services, record: SessionRecord, running: str | None = None
) -> dict[str, Any] | None:
    """What was left in the middle, or None: the last turn ended and nothing waits, or one
    runs now. `running` is the turn that asks, which is not what was left."""
    ctx, session_id = services.ctx, record.id
    turn_id, lost = _last_turn(ctx, session_id, running)
    if turn_id is None:
        return None
    shape = ctx.message_repo.shape(session_id, turn_id)
    at = shape[-1]["created_at"] if shape else lost["at"]
    asked, told = sum(row["calls"] for row in shape), sum(row["role"] == "tool" for row in shape)
    long_ago = ctx.clock.now() - (_seconds(at) or ctx.clock.now()) >= PAUSE_S
    ended = _ended(ctx, session_id, turn_id, partial=long_ago)
    if ended != "cut" and asked <= told and not long_ago:
        return None
    # Last, because to look takes the lock for an instant, and a turn may be starting.
    if running is None and is_held(lock_path(ctx.layout.dir("sessions"), session_id), session_id):
        return None

    step = _next_step(services, session_id)
    rows, _ = services.memory.redact_history(ctx.message_repo.list_for_turns(session_id, [turn_id]))
    if shape and not rows:
        return None  # Forgotten: nothing of it is told again.
    calls = _calls(ctx, session_id, turn_id, rows)
    unknown = [call for call in calls if call["end"] is None]
    reasons = {
        "cut": ended == "cut",
        "unknown_results": bool(unknown),
        "long_pause": long_ago and (step is not None or ended in ("failed", "stopped")),
    }
    if not any(reasons.values()):
        return None

    left = _files_left(ctx, record, turn_id, calls)
    changes = _changes(ctx, record, at, left)
    checks = _checks(ctx, record)
    return {
        "session_id": session_id,
        "turn_id": turn_id,
        "ended": ended,
        "reasons": [code for code, holds in reasons.items() if holds],
        "last_at": at,
        "requests": _requests(services, session_id, running, lost),
        "done": _done(turn_id, calls, left),
        "unknown": [_named(call) for call in unknown],
        "changes": changes,
        "checks": checks,
        "next": step,
        "check_first": [
            *({"code": "call", "id": call["tool_call_id"]} for call in unknown),
            *(
                {"code": "file", "id": change["path"]}
                if change["code"].startswith("file_")
                else {"code": change["code"]}
                for change in changes
            ),
            *({"code": "check", "id": check["id"]} for check in checks if not check["applies"]),
        ],
    }


def _seconds(iso: str | None) -> float | None:
    try:
        found = datetime.fromisoformat(iso or "")
    except ValueError:
        return None
    return (found if found.tzinfo else found.replace(tzinfo=UTC)).timestamp()


def _last_turn(ctx, session_id: str, running: str | None) -> tuple[str | None, dict[str, Any]]:
    """The turn that was left, and its message when the process went down before it was
    stored. A scheduled task's run is neither what was left nor what goes on with it."""
    turn_id = ctx.message_repo.last_worked(session_id, running)
    worked = ctx.message_repo.shape(session_id, turn_id) if turn_id else []
    if worked:
        start = ctx.event_repo.started_since(session_id, worked[-1]["created_at"], running)
    else:
        start = ctx.event_repo.latest(session_id, ("turn.started",), besides=running)
    if (
        start is None
        or not start.turn_id
        or start.turn_id == turn_id
        or ((start.payload or {}).get("origin") or {}).get("kind") == "schedule"
        or ctx.message_repo.shape(session_id, start.turn_id)
        or _ended(ctx, session_id, start.turn_id) != "cut"
    ):
        return turn_id, {}
    return start.turn_id, {**start.payload, "turn_id": start.turn_id, "at": start.created_at}


def _ended(ctx, session_id: str, turn_id: str, partial: bool = False) -> str:
    """How a turn ended. `cut`: the Engine closed or went down in it, or nothing says that it
    ended, and its answer is not there. `partial`: look also whether an answer was left half
    way."""
    ends = ctx.event_repo.stored(session_id, turn_id, ("turn.started", *_ENDS))
    if ends:
        end, said = _ENDS.get(ends[-1]["type"]), _object(ends[-1]["payload_json"])
        error = said.get("error") if end == "failed" else None
        details = (error.get("details") or {}) if isinstance(error, dict) else said
        if end is not None and details.get("reason") != "engine_exited":
            return end
    last = ctx.message_repo.shape(session_id, turn_id)[-1:]
    ended = (
        "completed" if last and last[0]["role"] == "assistant" and not last[0]["calls"] else "cut"
    )
    # The terminal stores no such events, and a conversation that was moved has none.
    if ends or (ended == "completed" and not partial):
        return ended
    failed = ctx.event_repo.latest(session_id, ("TurnInterrupted",))
    if failed is None or (failed.payload or {}).get("turn_id") != turn_id:
        return ended
    reason = str((failed.payload or {}).get("reason") or "")
    return "cancelled" if reason in ("KeyboardInterrupt", "CancelledError") else "failed"


def _object(text: Any) -> dict[str, Any]:
    """The JSON object that it is or says; an empty one if it is neither."""
    if isinstance(text, str):
        try:
            text = json.loads(text)
        except ValueError:
            return {}
    return text if isinstance(text, dict) else {}


def _next_step(services, session_id: str) -> dict[str, Any] | None:
    """The step that the checklist has in hand, or its first one to do, or the goal."""
    service = getattr(services, "checklist", None)
    checklist = service.get(session_id) if service is not None else None
    if checklist is not None and checklist.state in ("active", "open", "interrupted"):
        for status in ("in_progress", "pending", "blocked"):
            for item in checklist.items:
                if item["status"] == status:
                    said = {"item_id": item["id"], "content": item["content"], "status": status}
                    return {"source": "checklist", "turn_id": checklist.turn_id, **said}
    service = getattr(services, "goals", None)
    goal = service.pursuing(session_id) if service is not None else None
    if goal is not None:
        return {"source": "goal", "goal_id": goal.goal_id, "content": goal.objective}
    return None


def _requests(
    services, session_id: str, running: str | None, lost: dict[str, Any]
) -> list[dict[str, Any]]:
    """What the owner asked for, the last one last: it is the one that counts. One written
    to go on with a turn that was cut as well comes after what that turn was asked."""
    ctx = services.ctx
    shown, _ = services.memory.redact_history(ctx.message_repo.by_owner(session_id, running, 8))
    origin = lost.get("origin") or {}
    taken = bool(lost) and (origin.get("kind") or "user") == "user" and not origin.get("source")
    found: list[SessionMessageRecord] = []
    for row in reversed(shown):
        other = row.turn_id != found[-1].turn_id if found else taken
        if len(found) == 3 or (other and _ended(ctx, session_id, row.turn_id or "") != "cut"):
            break
        found.append(row)
    said = [
        (row.turn_id, row.id, row.created_at, row.display_content or row.content or "")
        for row in reversed(found)
    ]
    if taken:
        said.append((lost["turn_id"], None, lost["at"], str(lost.get("message") or "")))
    names = ("turn_id", "message_id", "at", "text")
    return [
        {**dict(zip(names, row, strict=True)), "text": row[3][:2000], "whole": len(row[3]) <= 2000}
        for row in said[-3:]
    ]


def _calls(
    ctx, session_id: str, turn_id: str, rows: list[SessionMessageRecord]
) -> list[dict[str, Any]]:
    """The calls of a turn and how each ended: `ok`, `failed`, or None when it is not known."""
    stored = StoredResults(ctx, session_id, rows)
    calls: list[dict[str, Any]] = []
    waiting: dict[str, dict[str, Any]] = {}
    for row in [*rows, None]:
        if row is not None and row.role == "tool":
            if (call := waiting.pop(row.tool_call_id or "", None)) is not None:
                call.update(end=_end(row.content), at=row.created_at)
            continue
        for call in waiting.values():
            call["end"] = _end(stored.get((call["message_id"], call["tool_call_id"])))
        waiting = {}
        for wire in (row.tool_calls or ()) if row is not None else ():
            tool, arguments = as_called(str(wire.get("name")), _object(wire.get("arguments")))
            call = {
                "turn_id": turn_id,
                "message_id": row.id,
                "tool_call_id": str(wire.get("id")),
                "tool": tool,
                "paths": changed_paths(tool, arguments) if tool in _WRITES else [],
                "arguments": arguments,
                "end": None,
                "at": None,
            }
            waiting[call["tool_call_id"]] = call
            calls.append(call)
    return calls


def _end(said: str | None) -> str | None:
    envelope = _object(said)
    if said is None or envelope.get("outcome") == "unknown":
        return None
    return "failed" if envelope.get("ok") is False else "ok"


def _named(call: dict[str, Any]) -> dict[str, Any]:
    """A call as the view shows it: what it was for, in one short line."""
    arguments = call["arguments"]
    target = command_text(arguments) or ", ".join(call["paths"])
    if not target and arguments:
        target = json.dumps(arguments, ensure_ascii=False)
    shown = redact_text(" ".join(target.split()))
    return {
        **{key: call[key] for key in ("turn_id", "tool_call_id", "tool")},
        "target": shown if len(shown) <= 120 else shown[:119] + "…",
    }


def _files_left(
    ctx, record: SessionRecord, turn_id: str, calls: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The files the conversation changed as each was left, the last ones first. A turn of the
    terminal has no list of its own, only the calls that say they wrote."""
    left = ctx.turn_change_repo.left_by(record.id, MAX_FILES * 3)
    if all(row["turn_id"] != turn_id for row in left):
        wrote = [
            {
                "turn_id": turn_id,
                "path": path,
                "absolute_path": str(Path(record.current_cwd, path)),
                "after_exists": True,
                "written_at": call["at"],
            }
            for call in reversed(calls)
            if call["end"] == "ok"
            for path in call["paths"]
        ]
        left = wrote + left
    newest: dict[Path, dict[str, Any]] = {}
    for row in left:
        newest.setdefault(Path(row["absolute_path"]).resolve(), row)
    return list(newest.values())[:MAX_FILES]


def _since(row: dict[str, Any]) -> str | None:
    """What happened to a file since it was left; None when it is the same one."""
    path = Path(row["absolute_path"])
    try:
        if not path.is_file():
            return "file_gone" if row["after_exists"] else None
        if not row["after_exists"]:
            return "file_back"
        stat = path.stat()
        if "written_at" in row:
            wrote = _seconds(row["written_at"])
            if wrote is None:
                return "file_unknown"
            return "file_changed" if stat.st_mtime > wrote + _CLOCK_SLACK_S else None
        if row["after_hash"] is None or stat.st_size > MAX_FILE_BYTES:
            same_size = stat.st_size == row["after_size"]
            return "file_unknown" if same_size or row["after_size"] is None else "file_changed"
        same = hashlib.sha256(path.read_bytes()).hexdigest() == row["after_hash"]
        return None if same else "file_changed"
    except OSError:
        return "file_unknown"


def _changes(
    ctx, record: SessionRecord, at: str, left: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """What is not as the conversation left it: where it runs, its folder, branch and files."""
    changes: list[dict[str, Any]] = []
    moved = record.continued_from or {}
    if (_seconds(moved.get("at")) or 0) > (_seconds(at) or 0):
        came = (moved.get("environment") or {}).get("name")
        # What it left is on the other computer.
        return [{"code": "moved_here", "from": came, "at": moved.get("at")}]
    if not Path(record.current_cwd).is_dir():
        return [{"code": "folder_gone", "path": record.current_cwd}]
    if (root := _work_tree(record)) is not None:
        from rinari.projects.branch_tracking import BranchTracker

        branch = BranchTracker(ctx.db, ctx.clock).since_work(root, record.id)
        if branch is not None:
            changes.append({"code": "branch_changed", **branch})
    for row in left:
        if (code := _since(row)) is not None:
            changes.append({"code": code, "path": row["path"], "turn_id": row["turn_id"]})
    return changes


def _work_tree(record: SessionRecord) -> Path | None:
    root = work_tree(record.project_root_snapshot, record.current_cwd)
    return root if root is not None and root.is_dir() else None


def _checks(ctx, record: SessionRecord) -> list[dict[str, Any]]:
    """The last checks of this conversation, and whether each is of the files as they are
    (None: not known). One of an earlier version only says how it went then."""
    root = _work_tree(record) or Path(record.current_cwd)
    if not root.is_dir():
        return []
    from rinari.verify.revision import PREFIX, revision

    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in ctx.validation_repo.list(str(root.resolve()), limit=50):
        if row["session_ref"] == record.id:
            newest.setdefault((row["kind"], row["command"]), row)
    if not newest:
        return []
    now = revision(root)
    checks = []
    for row in list(newest.values())[:3]:
        then = row["detail"].split("\n", 1)[0].removeprefix(PREFIX)
        checks.append(
            {
                **{key: row[key] for key in ("id", "kind", "result")},
                "command": redact_text(row["command"])[:200],
                "at": row["created_at"],
                "applies": then == now if now and then != "unknown" else None,
            }
        )
    return checks


def _done(
    turn_id: str, calls: list[dict[str, Any]], left: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The last things that were done, with what says so: the files of the turn and its last
    calls that ended well; if it did nothing, the files of the turn that last changed some."""
    ended = [_named(call) for call in calls if call["end"] == "ok"][-3:]
    source = turn_id if ended or not left else left[0]["turn_id"]
    files = [row["path"] for row in left if row["turn_id"] == source]
    changed = [{"turn_id": source, "files": files[:5], "more": len(files[5:])}] if files else []
    return changed + ended


# -- for the model ---------------------------------------------------------------------


def _line(label: str, parts: list[str], room: int) -> str:
    """A line of the note, of `room` characters at most: what has no room is counted."""
    line = f"- {label}:"
    for at, part in enumerate(parts):
        more = f" and {len(parts) - at} more."
        if len(line) + len(part) + 2 + (len(more) if at + 1 < len(parts) else 0) > room:
            return line + more
        line += f"{';' if at else ''} {part}"
    return line + "."


def _short(text: str, room: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= room else text[: room - 1] + "…"


def _change(change: dict[str, Any]) -> str:
    path, turn = _short(change.get("path") or "", 110), change.get("turn_id")
    return {
        "file_changed": f"{path} is not as {turn} left it",
        "file_gone": f"{path}, that {turn} left, is gone",
        "file_back": f"{path}, that {turn} deleted, is there again",
        "file_unknown": f"nothing says whether {path} is as {turn} left it: to be checked",
        "folder_gone": f"its folder {path} is gone",
        "branch_changed": f"the branch was {_short(change.get('from') or '', 60)} in {turn}, and "
        f"it is {_short(change.get('to') or '', 60)}",
        "moved_here": "the conversation goes on here, and what it left is in "
        f"{_short(change.get('from') or 'another environment', 60)}: to be checked",
    }[change["code"]]


def render(view: dict[str, Any]) -> str:
    """The note: at most `MAX_CHARS`. What has no room is counted, and the calls of unknown
    result and what to check first have a line each that no other can take."""
    turn, at = view["turn_id"], str(view["last_at"] or "")[:16].replace("T", " ")
    if "cut" in view["reasons"]:
        what = f"{turn} was cut before it ended (last stored at {at} UTC)"
    elif "unknown_results" in view["reasons"]:
        what = f"{turn} ended ({view['ended']}, {at} UTC) with calls of unknown result"
    else:
        what = f"{turn} was long ago ({at} UTC) and its work is not finished"
    lines = [
        f"Work was left in the middle before this turn: {what}. This is what is stored of it, "
        "to go on with the same work. What the user asks above wins over it, and it wins over "
        "an older summary."
        if view["ended"] != "cancelled"
        # Whoever stopped it did not ask for it to go on.
        else f"The work before this turn was stopped on request: {turn} ({at} UTC). Go on with "
        "it only if the user asks for that above. This is what is stored of it, and it wins "
        "over an older summary."
    ]
    requests = view["requests"]
    room = 700 // max(1, len(requests)) - 45
    asked = [f"«{_short(row['text'], room)}» ({row['turn_id']})" for row in requests]
    lines.append(_line("The user asked", asked or ["nothing that is stored here"], 740))

    def called(row: dict[str, Any], room: int) -> str:
        return _short(f"{row['tool']} {row['target']}", room)

    done = [
        "changed "
        + _short(", ".join(row["files"]), 150)
        # The rest of a turn that changed many.
        + (f" and {row['more']} more" if row["more"] else "")
        if "files" in row
        else called(row, 90)
        for row in view["done"]
    ]
    if done:
        source = view["done"][0]["turn_id"]
        lines.append(_line(f"Done in {source}, with its result", done, 520))
    else:
        lines.append("- Done: nothing has its result stored, to be checked.")
    if view["unknown"]:
        unknown = [called(row, 150) for row in view["unknown"]]
        lines.append(_line(f"Asked in {turn}, and not known how it ended", unknown, 400))
    if view["changes"]:
        lines.append(_line("Since then", [_change(row) for row in view["changes"]], 420))
    version = {
        True: "for the files as they are",
        False: "for an earlier version of the files",
        None: "for files of a version that is not known",
    }
    checks = [
        f"{row['kind']} {_short(row['command'], 50)} {row['result']}, {version[row['applies']]} "
        f"({row['id']})"
        for row in view["checks"]
    ]
    if checks:
        lines.append(_line("Checked", checks, 280))
    step = view["next"] or {}
    follows = {
        "checklist": f"{step.get('item_id')} of the checklist",
        "goal": "what the goal needs",
        None: "none is stored, to be taken from what was asked",
    }[step.get("source")]
    lines.append(_line("Next step", [_short(follows, 90)], 110))
    names = {
        "call": "what those calls did",
        "moved_here": "what is here of it",
        "folder_gone": "where to work",
        "branch_changed": "the branch",
    }
    first = [names.get(row["code"]) or _short(row["id"], 60) for row in view["check_first"]]
    if first:
        asked_first = list(dict.fromkeys(first))
        lines.append(_line("Check before you repeat it or count on it", asked_first, 230))
    return "\n".join(lines)
