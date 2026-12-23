"""The files a conversation leaves on disk, and what goes with it when it is deleted.

Its rows go in one transaction (`SessionService.delete`); these have no row:

- what nobody can reach once it is gone, and always goes: the whole outputs its
  tools saved (`artifacts/<id>/runtime`, but the ones that the history of another
  conversation names, a branch of it: those go with the last that names them),
  the copies that undo its changes (`change-blobs`), the profiles of its browser,
  how its attachments were prepared, and its chat folder (`workspaces/chat_…`)
  when it has no file;
- its work in its artifacts, which stays or goes (`cascade`) with them: what it
  downloaded or captured;
- what there is in its chat folder, the owner's files and the ones made for
  them: it stays unless the owner asks for those files (`delete_files`).

Only what was its own. A folder where another conversation works, or that a
project, a scheduled task, a connector… names, stays whole; so does a file that
another conversation showed to the owner or changed.

What cannot be removed now (a file open in another program) is written down with
the deletion and tried again: at the next one, or when the Engine starts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.application.branch_files import EVENT_SESSION_FORKED
from rinari.application.context import AppContext
from rinari.artifacts.store import RETENTION_SESSION, named_outputs
from rinari.shared.clock import now_iso
from rinari.shared.removal import Keep, Removal, inside, is_folder, remove

logger = logging.getLogger(__name__)

#: `<home>/workspaces/<name>`: the folder of a chat that has no other, by the
#: names the Engine gives (a new id, or the conversation's own when it leaves its
#: project). Any other folder there is the owner's.
WORKSPACES = "workspaces"
CHAT_FOLDER = re.compile(r"(chat|ses)_\w+")

#: What a deletion has yet to remove: this and the conversation's id.
_LATER = "session.files."

#: What goes on using a chat folder after the conversation that made it, by
#: naming it in a setting, or in what other conversations work from.
_NAMED_IN = (
    ("projects", ("canonical_root",)),
    ("project_folders", ("canonical_path",)),
    (
        "scheduled_tasks",
        ("prompt", "command_json", "tool_json", "flow_json", "watch_json", "deliver_json"),
    ),
    ("mcp_servers", ("command", "config_json", "project_root")),
    ("hooks", ("handler_ref",)),
    ("api_specs", ("path",)),
    ("plugins", ("source", "path")),
    ("skill_records", ("source",)),
    ("agency_agents", ("instructions",)),
    ("agency_teams", ("manual", "folders_json", "setup_json")),
    ("agency_flows", ("steps_json",)),
    ("agency_flow_runs", ("input", "outputs_json")),
    ("agency_errands", ("body", "result_json")),
    ("agency_office_messages", ("text",)),
    ("presence_orders", ("text",)),
    ("user_memory", ("text",)),
    ("project_memory", ("text",)),
)

#: How an attachment's preparation went is asked for while it is being prepared.
_PREPARATION_S = 86_400


@dataclass(frozen=True, slots=True)
class Leaving:
    """What a deletion takes and what stays, settled while its rows still tell."""

    at: float
    #: Relative to the home.
    paths: tuple[str, ...]
    #: Which of `change-blobs` its changes refer to.
    copies: tuple[str, ...]
    #: Where files of its own stay: {path, in_use}.
    kept: tuple[dict[str, Any], ...]
    #: Files that another conversation showed or changed.
    of_others: frozenset[str]
    #: Whether the files of its chat folders go too; without, only an empty one.
    delete_files: bool = False


class SessionFiles:
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._home = Path(os.path.abspath(ctx.home))
        self._sweeping = threading.Lock()

    # -- what goes ------------------------------------------------------------

    def leaving(self, record: Any, *, cascade: bool, delete_files: bool = False) -> Leaving:
        """What goes with it. Asked before its rows go: they name part of it."""
        paths = [*self._folders_of("browser/profiles", record.id), *self._preparations(record.id)]
        kept: dict[Path, bool] = {}
        named = named_outputs(self._ctx.db, besides=record.id)
        for folder in self._folders_of("artifacts", record.id):
            parts, stays = self._work_in(folder, record.id, named, cascade=cascade)
            paths += parts
            if stays:
                kept[folder] = any(
                    path.relative_to(folder.parent).as_posix() in named for path in stays
                )
        paths += self._last_named(record.id, named)
        folders = self._chat_folders(record)
        used = folders_in_use(self._ctx, folders, besides=record.id)
        for name in folders:
            folder = self._home / WORKSPACES / name
            has_files = _has_files(folder)
            if name not in used and (delete_files or not has_files):
                paths.append(folder)
            elif has_files:
                kept[folder] = name in used
        of_others = frozenset(
            files_of_others(self._ctx, {record.id, *folders}, besides=record.id) if paths else ()
        )
        for path in paths:
            if any(_within(file, path) and os.path.exists(file) for file in of_others):
                kept[path] = True
        copies = self._ctx.db.query(
            "SELECT DISTINCT f.before_blob_ref AS copy FROM turn_changesets c "
            "JOIN turn_changed_files f ON f.changeset_id = c.id "
            "WHERE c.session_id = ? AND f.before_blob_ref IS NOT NULL",
            (record.id,),
        )
        return Leaving(
            at=time.time(),
            paths=tuple(path.relative_to(self._home).as_posix() for path in paths),
            copies=tuple(row["copy"] for row in copies),
            kept=tuple({"path": str(path), "in_use": used} for path, used in kept.items()),
            of_others=of_others,
            delete_files=delete_files,
        )

    def _last_named(self, session_id: str, named: set[str]) -> list[Path]:
        """Outputs of deleted conversations that only this one still named."""
        db, root = self._ctx.db, self._home / "artifacts"
        last = named_outputs(db, only=session_id) - named
        if last:
            last -= {row["storage_path"] for row in db.query("SELECT storage_path FROM artifacts")}
        paths: list[Path] = []
        for ref in sorted({path.split("/")[0] for path in last}):
            gone = self._ctx.session_repo.conversation_of(ref) is None
            if gone and _is_own_folder(root / ref):
                paths += _parts(root / ref, lambda path: path.relative_to(root).as_posix() in last)
        return paths

    def _work_in(
        self, folder: Path, session_id: str, named: set[str], *, cascade: bool
    ) -> tuple[list[Path], list[Path]]:
        """What goes of a folder of its artifacts, and what stays of its files with
        no row and of its outputs that others name."""
        db, stays = self._ctx.db, []
        rows = db.query(
            "SELECT storage_path, retention FROM artifacts WHERE session_ref = ?", (folder.name,)
        )
        registered = {row["storage_path"]: row["retention"] for row in rows}
        # What a post's tools saved, its teammates may read too.
        shared = db.query_one("SELECT 1 FROM agency_posts WHERE session_id = ?", (session_id,))

        def goes(path: Path) -> bool:
            relative = path.relative_to(folder.parent).as_posix()
            if relative in named and path.parent == folder / "runtime":
                stays.append(path)
                return False
            retention = registered.get(relative)
            if retention is not None:
                return cascade and retention == RETENTION_SESSION
            if cascade or (path.parent == folder / "runtime" and shared is None):
                return True
            stays.append(path)
            return False

        return _parts(folder, goes), stays

    def _in(self, folder: str) -> list[tuple[Path, os.stat_result]]:
        try:
            return sorted(inside(self._home / folder))
        except OSError:
            return []

    def _folders_of(self, parent: str, session_id: str) -> list[Path]:
        """Its folder in there, and those of its subagents (`agent_session`)."""
        return [
            path
            for path, info in self._in(parent)
            if is_folder(info)
            and (path.name == session_id or path.name.startswith(f"{session_id}-"))
        ]

    def _preparations(self, session_id: str) -> list[Path]:
        """How its attachments were prepared (`AttachmentPreparationJobs`)."""
        found = []
        for path, info in self._in("artifacts/.attachment_jobs"):
            if time.time() - info.st_mtime > _PREPARATION_S:
                continue  # Nobody's by now: `sweep` takes it.
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(state, dict) and state.get("session_id") == session_id:
                found.append(path)
        return found

    def _chat_folders(self, record: Any) -> list[str]:
        """The names of the folders made for a chat that this one worked in."""
        root = (self._home / WORKSPACES).resolve()
        names = {record.id}
        for cwd in (record.created_cwd, record.current_cwd):
            folder = Path(cwd).resolve() if cwd else root
            if folder != root and folder.is_relative_to(root):
                names.add(folder.relative_to(root).parts[0])
        return [
            name
            for name in sorted(names)
            if CHAT_FOLDER.fullmatch(name) and _is_own_folder(root / name)
        ]

    # -- removing it ----------------------------------------------------------

    def write_down(self, session_id: str, leaving: Leaving) -> None:
        """Say what is to be removed, in the transaction that deletes the rows."""
        self._save(session_id, leaving.at, leaving.paths, leaving.copies, leaving.delete_files)

    def remove(self, session_id: str, leaving: Leaving, *, seconds: float | None = None) -> Removal:
        """Remove what goes with it, and try again what earlier deletions could not.
        What does not go now stays written down, for the next time.

        `seconds` is for who has others waiting: what takes longer, and what was
        left from before, goes on in the background.
        """
        if seconds is not None and self._sweeping.locked():
            seconds = 0.0  # A long one is under way: this goes with it.
        until = None if seconds is None else time.monotonic() + seconds
        keep = _keeping(leaving.of_others)
        try:
            done = self._remove(
                session_id,
                leaving.at,
                leaving.delete_files,
                (
                    # What was put there while it was being deleted stays too.
                    (path, _keep_files if _chat_folder(path) and not leaving.delete_files else keep)
                    for path in leaving.paths
                ),
                leaving.copies,
                until,
            )
        except Exception:
            # The conversation is gone: this does not undo it, and it is written down.
            logger.warning("Files of %s not removed", session_id, exc_info=True)
            done = Removal(left=len(leaving.paths) + len(leaving.copies), late=True)
        if seconds is None:
            self.sweep(besides=session_id)
        elif done.late or set(self._pending()) - {session_id}:
            self.sweep_in_background()
        return done

    def sweep_in_background(self) -> None:
        if not self._sweeping.locked():
            threading.Thread(target=self.sweep, name="rinari-deleted-files", daemon=True).start()

    def sweep(self, *, besides: str = "") -> None:
        """Try again what earlier deletions could not remove."""
        tried = {besides}
        try:
            while pending := set(self._pending()) - tried:
                with self._sweeping:
                    for session_id in sorted(pending):
                        self._remove_later(session_id)
                tried |= pending
            for path, info in self._in("artifacts/.attachment_jobs"):
                if time.time() - info.st_mtime > _PREPARATION_S:
                    remove(path)
        except Exception:
            # The Engine closing, too. It is written down: it goes on at the next start.
            logger.info("Files of deleted conversations not swept", exc_info=True)

    def _remove_later(self, session_id: str) -> None:
        noted = self._ctx.config_repo.get_json(_LATER + session_id)
        if not isinstance(noted, dict):
            return  # Done meanwhile, by another process.
        at, paths = noted["at"], noted["paths"]
        folders = {path: _chat_folder(path) for path in paths}
        names = {name for name in folders.values() if name}
        used = folders_in_use(self._ctx, names)
        of_others = files_of_others(self._ctx, {session_id, *names}) if paths else set()
        # In a chat folder, what somebody put there since is not of that chat.
        keep, keep_since = _keeping(of_others), _keeping(of_others, since=at)
        delete_files = noted.get("delete_files", False)
        in_chat = keep_since if delete_files else _keep_files
        going = [
            (path, in_chat if name else keep) for path, name in folders.items() if name not in used
        ]
        self._remove(session_id, at, delete_files, going, noted["copies"], None)

    def _remove(
        self,
        session_id: str,
        at: float,
        delete_files: bool,
        paths: Iterable[tuple[str, Keep]],
        copies: Collection[str],
        until: float | None,
    ) -> Removal:
        total = Removal()
        left = []
        for relative, keep in paths:
            done = remove(_real(self._home / relative), keep=keep, until=until)
            total.add(done)
            if done.left:
                left.append(relative)
        copies_left = self._remove_copies(list(copies), until, total)
        self._save(session_id, at, left, copies_left, delete_files)
        return total

    def _remove_copies(self, digests: list[str], until: float | None, total: Removal) -> list[str]:
        """Remove those that no other change refers to. The ones still there."""
        left = []
        root = (self._home / "change-blobs").resolve()
        for start in range(0, len(digests), 500):
            batch = digests[start : start + 500]
            # Under the write lock: a tool that ends now either has its changes in
            # before this looks, or finds after it that its copy is gone and makes
            # it again (`TurnChangeTracker.after_tool`).
            with self._ctx.db.transaction() as db:
                rows = db.query(
                    "SELECT DISTINCT before_blob_ref AS copy FROM turn_changed_files "
                    f"WHERE before_blob_ref IN ({', '.join('?' for _ in batch)})",
                    batch,
                )
                for digest in set(batch) - {row["copy"] for row in rows}:
                    done = remove(root / digest[:2] / digest, until=until)
                    total.add(done)
                    if done.left:
                        left.append(digest)
        return left

    # -- what is written down ---------------------------------------------------

    def waiting(self, session_id: str) -> int:
        """How much of a deleted one has yet to be removed."""
        noted = self._ctx.config_repo.get_json(_LATER + session_id)
        return len(noted["paths"]) + len(noted["copies"]) if isinstance(noted, dict) else 0

    def _pending(self) -> list[str]:
        keys = self._ctx.config_repo.keys_with_prefix(_LATER)
        return [key.removeprefix(_LATER) for key in keys]

    def _save(
        self,
        session_id: str,
        at: float,
        paths: Collection[str],
        copies: Collection[str],
        delete_files: bool,
    ) -> None:
        if paths or copies:
            noted = {"at": at, "paths": list(paths), "copies": list(copies)}
            noted["delete_files"] = delete_files
            self._ctx.config_repo.set_json(_LATER + session_id, noted, now_iso(self._ctx.clock))
        else:
            self._ctx.config_repo.delete(_LATER + session_id)


# -- who else uses it ----------------------------------------------------------


def folders_in_use(ctx: AppContext, names: Collection[str], *, besides: str = "") -> set[str]:
    """Which of those chat folders something else still uses: another conversation
    that works or worked in it, or what `_NAMED_IN` names."""
    if not names:
        return set()
    # Any mention of its new id means the folder. The one named as its conversation
    # has to be there as a path: the id alone, or in an artifact's address, is not it.
    marks = {
        name: name.lower() if name.startswith("chat_") else f"/{name.lower()}" for name in names
    }
    worked = "coalesce(created_cwd, '') || ' ' || coalesce(current_cwd, '')"
    rows = list(
        ctx.db.query(
            f"SELECT {worked} || ' ' || coalesce(project_root_snapshot, '') AS said "
            "FROM sessions WHERE id != ?",
            (besides,),
        )
    )
    # A branch opens the files of the turns it copied where they worked.
    rows += ctx.db.query(
        "SELECT payload_json AS said FROM session_events WHERE type = ? AND session_id != ?",
        (EVENT_SESSION_FORKED, besides),
    )
    for table, columns in _NAMED_IN:
        said = " || ' ' || ".join(f"coalesce({column}, '')" for column in columns)
        rows += ctx.db.query(
            f"SELECT {said} AS said FROM {table} "
            "WHERE instr(lower(said), 'chat_') OR instr(lower(said), 'ses_')"
        )
    texts = {
        re.sub(r"[\\/]+", "/", row["said"].lower()).replace("artifact:/", "artifact:")
        for row in rows
    }
    return {name for name, mark in marks.items() if any(mark in text for text in texts)}


def unused_folders(ctx: AppContext) -> list[Path]:
    """The chat folders of deleted conversations that nothing uses (`storage.clean`).
    One with a file that another conversation showed or changed is in use, whole."""
    root = Path(ctx.home) / WORKSPACES
    try:
        found = sorted(inside(root))
    except OSError:
        return []
    folders = {
        path.name: path
        for path, info in found
        if is_folder(info) and CHAT_FOLDER.fullmatch(path.name)
    }
    if not folders:
        return []
    used = folders_in_use(ctx, folders)
    base = os.path.normcase(root.resolve()) + os.sep
    with_files_of_others = {
        file.removeprefix(base).split(os.sep)[0]
        for file in files_of_others(ctx, (WORKSPACES,))
        if file.startswith(base) and os.path.exists(file)
    }
    return [
        path
        for name, path in folders.items()
        if name not in used and os.path.normcase(name) not in with_files_of_others
    ]


def files_of_others(ctx: AppContext, names: Collection[str], *, besides: str = "") -> set[str]:
    """The files, in a folder with one of those names, that a conversation can open
    though it does not work there (`DesktopFiles.resolve_file`): it showed them to
    the owner, or changed them."""

    def rows(select: str, column: str) -> Any:
        some = " OR ".join(f"instr(lower({column}), ?)" for _ in names)
        return ctx.db.query(f"{select} AND ({some})", (besides, *(name.lower() for name in names)))

    found: set[str] = set()
    for row in rows(
        "SELECT payload_json FROM session_events "
        f"WHERE type IN ('file.presented', '{EVENT_SESSION_FORKED}') AND session_id != ?",
        "payload_json",
    ):
        for item in json.loads(row["payload_json"]).get("items") or []:
            if isinstance(item, dict) and item.get("path"):
                found.add(str(item["path"]))
    for row in rows(
        "SELECT f.absolute_path AS path FROM turn_changed_files f "
        "JOIN turn_changesets c ON c.id = f.changeset_id WHERE c.session_id != ?",
        "f.absolute_path",
    ):
        found.add(row["path"])
    # As it was named, and where that is: the home may be reached through a link.
    return {
        os.path.normcase(where)
        for path in found
        for where in (os.path.abspath(path), os.path.realpath(path))
    }


# -- small things ----------------------------------------------------------------


def _parts(folder: Path, goes: Callable[[Path], bool]) -> list[Path]:
    """What to remove of a folder: the folder itself when nothing in it stays."""

    def look(folder: Path) -> tuple[list[Path], bool]:
        parts: list[Path] = []
        whole = True
        try:
            found = inside(folder)
        except OSError:
            return [], False
        for path, info in found:
            some, all_of_it = look(path) if is_folder(info) else ([path], goes(path))
            whole = whole and all_of_it
            if all_of_it or is_folder(info):
                parts += some
        return ([folder], True) if whole else (parts, False)

    return look(folder)[0]


def _keeping(files: Collection[str], *, since: float | None = None) -> Keep:
    """What stays of a folder that goes: those files, and what was written, or put
    there, later than that."""

    def keep(path: str, info: os.stat_result) -> bool:
        if os.path.normcase(path) in files:
            return True
        return since is not None and not is_folder(info) and _since(info) > since

    return keep


def _keep_files(_path: str, info: os.stat_result) -> bool:
    """Of a chat folder nobody asked to empty, only empty folders go."""
    return not is_folder(info)


def total_files(reports: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """What several deletions did with files, as one `files` report."""
    removed = pending = 0
    kept: dict[str, dict[str, Any]] = {}
    for report in reports:
        removed += report["removed"]
        pending += report["pending"]
        kept.update((place["path"], place) for place in report["kept"])
    return {"removed": removed, "pending": pending, "kept": list(kept.values())}


def _since(info: os.stat_result) -> float:
    """Since when a file is there as it is. A copy has the date of its original, so
    also since when it exists, where the system says it (on Linux `st_ctime` is
    not that: removing another link to the same file moves it)."""
    born = getattr(info, "st_birthtime", info.st_ctime if os.name == "nt" else 0.0)
    return max(info.st_mtime, born)


def _chat_folder(relative: str) -> str:
    """The name of the chat folder that a path of the home is, or nothing."""
    parent, _, name = relative.rpartition("/")
    return name if parent == WORKSPACES else ""


def _real(path: Path) -> Path:
    """Where it is: what it is in may be a link (a home that moved to another disk)."""
    return path.parent.resolve() / path.name


def _within(file: str, path: Path) -> bool:
    """Whether a path of `files_of_others` is that one, or in it."""
    base = os.path.normcase(_real(path))
    return file == base or file.startswith(base + os.sep)


def _is_own_folder(path: Path) -> bool:
    try:
        return is_folder(os.lstat(path))
    except OSError:
        return False


def _has_files(folder: Path) -> bool:
    try:
        return any(not is_folder(info) or _has_files(path) for path, info in inside(folder))
    except OSError:
        return True


__all__ = [
    "CHAT_FOLDER",
    "WORKSPACES",
    "Leaving",
    "SessionFiles",
    "files_of_others",
    "folders_in_use",
    "total_files",
    "unused_folders",
]
