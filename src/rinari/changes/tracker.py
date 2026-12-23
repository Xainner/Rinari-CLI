"""Bounded, filesystem-first attribution for one agent turn."""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.changes.compare import Allowance, unified
from rinari.policy.engine import SessionScope, classify_shell_risk, is_sensitive_file
from rinari.shared.clock import now_iso
from rinari.shared.copies import COPIES_DIR, work_tree
from rinari.storage.repositories.changes import OPEN

MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_SCAN_FILES = 5000
MAX_SCAN_BYTES = 64 * 1024 * 1024
MAX_TURN_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_DIFF_CHARS = 500_000
#: The steps of comparing all that a turn changed (`changes.compare`).
MAX_TURN_STEPS = 40_000_000
#: What is compared after each tool; the rest, once, when the turn ends.
MAX_LIVE_DIFFS = 50
MAX_LIVE_DIFF_BYTES = 1024 * 1024
MAX_LIVE_STEPS = 2_000_000
SKIP_DIRS = frozenset(
    {
        # What happens in an agent's own copy is followed there, not as the project's.
        COPIES_DIR,
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        "dist",
        "build",
        "target",
        ".cache",
    }
)


@dataclass(slots=True)
class FileState:
    path: Path
    exists: bool
    sha256: str | None = None
    size: int | None = None
    content: bytes | None = None
    binary: bool = False
    sensitive: bool = False


@dataclass(slots=True)
class ToolObservation:
    tool: str
    before: dict[str, FileState]
    roots: tuple[Path, ...]
    complete: bool = True


class TurnChangeTracker:
    def __init__(self, services, record, turn_id: str, worktree=None) -> None:
        self.services = services
        self.record = record
        self.turn_id = turn_id
        self.worktree = worktree
        self.created_at = now_iso(services.ctx.clock)
        self.mutating_tool_seen = False
        self.attribution_complete = True
        self.warnings: list[str] = []
        self.before: dict[str, FileState] = {}
        self.after: dict[str, FileState] = {}
        self.roots: set[str] = set()
        self.snapshot_bytes = 0
        self.snapshots: dict[str, bytes] = {}
        self.changeset_id: str | None = None

    def before_tool(self, tool: str, arguments: dict[str, Any], ctx) -> ToolObservation | None:
        if tool in {"fs.write", "fs.patch"}:
            self.mutating_tool_seen = True
            if "files" in arguments:
                states = {}
                for row in arguments["files"]:
                    target = self._resolve(row.get("path"), ctx.cwd)
                    if target is not None:
                        state = capture(target)
                        self.before.setdefault(str(target), state)
                        self.roots.add(str(target.parent))
                        states[str(target)] = state
                return ToolObservation(tool, states, ())
            target = self._resolve(arguments.get("path"), ctx.cwd)
            if target is None:
                return None
            state = capture(target)
            self.before.setdefault(str(target), state)
            self.roots.add(str(target.parent))
            return ToolObservation(tool, {str(target): state}, ())
        if tool not in {"shell.exec", "process.start"}:
            return None
        from rinari.tools.definition import command_env, command_shell, command_text

        command = command_text(arguments)
        scope = SessionScope(
            kind=ctx.kind,
            root=ctx.project_root if ctx.kind == "PROJECT" else ctx.cwd,
            cwd=ctx.cwd,
            profile=ctx.profile,
            user_home=ctx.user_home,
            worktree=ctx.worktree,
            private_roots=ctx.private_roots,
            command_shell=command_shell(arguments),
        )
        risk = classify_shell_risk(command, scope)
        if not risk.local_mutation and not command_env(arguments):
            return None
        self.mutating_tool_seen = True
        cwd = self._resolve(arguments.get("cwd"), ctx.cwd) or ctx.cwd.resolve()
        roots: list[Path] = []
        if ctx.project_root is not None and self._inside(cwd, ctx.project_root):
            roots.append(work_tree(ctx.project_root, ctx.cwd, cwd).resolve())
        elif cwd.is_dir():
            roots.append(cwd)
        targets = [Path(value) for value in risk.external_path_targets]
        before: dict[str, FileState] = {}
        complete = True
        for root in roots:
            states, scanned_all = scan(root)
            before.update(states)
            complete = complete and scanned_all
            self.roots.add(str(root))
        for target in targets:
            before[str(target.resolve())] = capture(target)
            self.roots.add(str(target.resolve().parent))
        if ctx.profile.value == "full-access":
            complete = False
        if tool == "process.start":
            complete = False
        if not complete:
            self._mark_partial(
                "A shell or process command may have modified paths outside "
                "the bounded observation."
            )
        for key, state in before.items():
            self.before.setdefault(key, state)
        return ToolObservation(tool, before, tuple(roots), complete)

    def after_tool(self, observation: ToolObservation | None) -> list[str]:
        """Record what the tool changed; returns the paths it changed."""
        if observation is None:
            return []
        changed: list[str] = []
        keys = set(observation.before)
        for root in observation.roots:
            states, scanned_all = scan(root)
            keys.update(states)
            if not scanned_all:
                self._mark_partial("Workspace scan exceeded the attribution budget.")
            for key in states:
                if key not in observation.before:
                    observation.before[key] = FileState(Path(key), False)
        for key in keys:
            current = capture(Path(key))
            prior = observation.before.get(key, FileState(Path(key), False))
            if prior.sha256 == current.sha256 and prior.exists == current.exists:
                continue
            self.before.setdefault(key, prior)
            self.after[key] = current
            changed.append(key)
        if changed:
            # The end of the turn stores them all again.
            with contextlib.suppress(Exception):
                self._keep(changed)
        return changed

    def _keep(self, changed: list[str]) -> None:
        """Store what a tool changed at once: a turn that is cut never gets to `finalize`."""

        def light(key: str) -> bool:
            sizes = (self.before[key].size or 0, self.after[key].size or 0)
            return len(changed) <= MAX_LIVE_DIFFS and max(sizes) <= MAX_LIVE_DIFF_BYTES

        allowance, none = Allowance(MAX_LIVE_STEPS), Allowance(0)
        files = {key: self._changed_file(key, allowance if light(key) else none) for key in changed}
        rows = [row for row in files.values() if row is not None]
        undone = [key for key, row in files.items() if row is None]
        self.services.ctx.turn_change_repo.keep(self._changeset([], OPEN), rows, undone=undone)
        self._make_copies_again(rows)
        # A file that is again as it was has no row: nothing would say whose its copy is.
        if copies := {self.before[key].sha256 for key in undone} & self.snapshots.keys():
            self.services.changes.blobs.drop_unnamed(self.services.ctx.db, sorted(copies))

    def live_files(self) -> list[dict[str, Any]]:
        """What this turn has changed so far, before `finalize()` records it.

        The desktop opens files from a turn that is still running; they are only
        in the stored changeset once the turn ends. No blobs, no diffs: just what
        `desktop.file.*` needs to authorize the path.
        """
        rows = []
        for key, after in list(self.after.items()):
            before = self.before.get(key)
            if (
                before is not None
                and before.exists == after.exists
                and before.sha256 == after.sha256
            ):
                continue
            existed = before is not None and before.exists
            rows.append(
                {
                    "kind": "deleted" if not after.exists else "modified" if existed else "created",
                    "absolute_path": str(after.path),
                    "after_exists": after.exists,
                    "after_hash": after.sha256,
                    "sensitive": after.sensitive or bool(before and before.sensitive),
                }
            )
        return rows

    def has_changes(self) -> bool:
        """Whether a file the turn touched differs from before it (no diff built)."""
        for key, after in self.after.items():
            before = self.before.get(key)
            if before is None or before.exists != after.exists or before.sha256 != after.sha256:
                return True
        return False

    def finalize(self) -> dict[str, Any] | None:
        if not self.mutating_tool_seen:
            return None
        allowance = Allowance(MAX_TURN_STEPS)
        files = [self._changed_file(key, allowance) for key in sorted(self.after)]
        files = coalesce_renames([row for row in files if row is not None])
        changeset = self._changeset(files, "active")
        self.services.ctx.turn_change_repo.insert(changeset, files)
        self._make_copies_again(files)
        return {**changeset, "files": [public_file(row) for row in files]}

    def _make_copies_again(self, files: list[dict[str, Any]]) -> None:
        """A copy that was there already may have been another conversation's, deleted
        before these rows said that this one needs it too (`SessionFiles`)."""
        blobs = self.services.changes.blobs
        for reference in {row["before_blob_ref"] for row in files} & self.snapshots.keys():
            if not blobs.has(reference):
                blobs.put(self.snapshots[reference])

    def _changeset(self, files: list[dict[str, Any]], status: str) -> dict[str, Any]:
        ctx = self.services.ctx
        self.changeset_id = self.changeset_id or ctx.ids.new("chg")
        return {
            "id": self.changeset_id,
            "turn_id": self.turn_id,
            "session_id": self.record.id,
            "project_id": self.record.project_id,
            "roots": sorted(self.roots),
            "created_at": self.created_at,
            "completed_at": now_iso(ctx.clock),
            "attribution_complete": self.attribution_complete,
            "warnings": list(self.warnings),
            "status": status,
            **totals(files, self.attribution_complete),
        }

    def _changed_file(self, key: str, allowance: Allowance) -> dict[str, Any] | None:
        before = self.before[key]
        after = self.after[key]
        if before.exists == after.exists and before.sha256 == after.sha256:
            return None
        kind = "created" if not before.exists else "deleted" if not after.exists else "modified"
        classification = None
        if self.worktree is not None:
            try:
                classification = self.worktree.classify(before.path)
            except Exception:
                classification = None
        ownership = "mixed" if classification is not None else "agent"
        sensitive = before.sensitive or after.sensitive
        snapshot_ok = before.content is not None or not before.exists
        within_budget = (
            before.content is None
            or before.sha256 in self.snapshots
            or self.snapshot_bytes + len(before.content) <= MAX_TURN_SNAPSHOT_BYTES
        )
        undoable = not sensitive and snapshot_ok and within_budget and ownership == "agent"
        blob_ref = None
        if undoable and before.content is not None:
            blob_ref = self.services.changes.blobs.put(before.content)
            if blob_ref not in self.snapshots:
                self.snapshots[blob_ref] = before.content
                self.snapshot_bytes += len(before.content)
        reason = None
        if sensitive:
            reason = "sensitive_file"
        elif ownership == "mixed":
            reason = "mixed_ownership"
        elif not snapshot_ok:
            reason = "snapshot_too_large"
        elif not within_budget:
            reason = "snapshot_budget_exceeded"
        root = work_tree(self.record.project_root_snapshot, self.record.current_cwd)
        path = self._display_path(after.path, root.resolve() if root else None)
        return {
            "path": path,
            "absolute_path": str(after.path),
            "previous_path": None,
            "kind": kind,
            "before_exists": before.exists,
            "after_exists": after.exists,
            "before_hash": before.sha256,
            "after_hash": after.sha256,
            "before_size": before.size,
            "after_size": after.size,
            "ownership": ownership,
            "confidence": "exact" if not sensitive else "observed",
            "binary": before.binary or after.binary,
            "sensitive": sensitive,
            "undoable": undoable,
            "conflict_reason": reason,
            "before_blob_ref": blob_ref,
            **difference(before, after, allowance),
        }

    def _mark_partial(self, warning: str) -> None:
        self.attribution_complete = False
        if warning not in self.warnings:
            self.warnings.append(warning)

    @staticmethod
    def _resolve(value: Any, base: Path) -> Path | None:
        if value in (None, ""):
            return base.resolve()
        if not isinstance(value, str):
            return None
        candidate = Path(value)
        return (base / candidate if not candidate.is_absolute() else candidate).resolve()

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        root = root.resolve()
        path = path.resolve()
        return path == root or root in path.parents

    @staticmethod
    def _display_path(path: Path, root: Path | None) -> str:
        if root is not None:
            try:
                return path.relative_to(root).as_posix()
            except ValueError:
                pass
        return str(path)


#: What `difference` says of a file whose text is not to be shown, or was not compared.
NOT_COMPARED = {"additions": None, "deletions": None, "diff": None, "diff_truncated": False}


def difference(before: FileState, after: FileState, allowance: Allowance) -> dict[str, Any]:
    """The lines that changed from one state of a file to another."""
    if before.binary or after.binary or before.sensitive or after.sensitive:
        return NOT_COMPARED
    if any(state.exists and state.content is None for state in (before, after)):
        return NOT_COMPARED  # Too large to have been read.
    if allowance.left <= 0:
        return NOT_COMPARED
    old = (before.content or b"").decode("utf-8", errors="replace").splitlines()
    new = (after.content or b"").decode("utf-8", errors="replace").splitlines()
    lines = unified(old, new, str(before.path), str(after.path), allowance)
    if lines is None:
        return NOT_COMPARED
    rendered = "\n".join(lines)
    return {
        "additions": sum(line.startswith("+") and not line.startswith("+++") for line in lines),
        "deletions": sum(line.startswith("-") and not line.startswith("---") for line in lines),
        "diff": rendered[:MAX_DIFF_CHARS],
        "diff_truncated": len(rendered) > MAX_DIFF_CHARS,
    }


def totals(files: list[dict[str, Any]], complete: bool) -> dict[str, Any]:
    """What the files of a turn add up to."""
    return {
        "additions": sum(int(row.get("additions") or 0) for row in files),
        "deletions": sum(int(row.get("deletions") or 0) for row in files),
        "undoable": bool(files) and complete and all(row["undoable"] for row in files),
    }


def coalesce_renames(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One change for a file that went from a path to another."""
    deleted = {
        row["before_hash"]: row
        for row in files
        if row["kind"] == "deleted" and row.get("before_hash") and not row["sensitive"]
    }
    consumed: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in files:
        source = deleted.get(row.get("after_hash")) if row["kind"] == "created" else None
        if source is None or source["absolute_path"] in consumed:
            result.append(row)
            continue
        consumed.add(source["absolute_path"])
        row.update(
            {
                "kind": "renamed",
                "previous_path": source["absolute_path"],
                "before_exists": True,
                "before_hash": source["before_hash"],
                "before_size": source["before_size"],
                "before_blob_ref": source["before_blob_ref"],
                "undoable": row["undoable"] and source["undoable"],
                "conflict_reason": source["conflict_reason"] or row["conflict_reason"],
            }
        )
        result.append(row)
    return [row for row in result if row["absolute_path"] not in consumed]


def capture(path: Path) -> FileState:
    resolved = path.resolve()
    sensitive = is_sensitive_file(resolved)
    if not resolved.is_file():
        return FileState(resolved, False, sensitive=sensitive)
    try:
        size = resolved.stat().st_size
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        remaining = MAX_SNAPSHOT_BYTES
        with resolved.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                    remaining -= min(remaining, len(chunk))
        prefix = b"".join(chunks)
        content = prefix if size <= MAX_SNAPSHOT_BYTES and not sensitive else None
        binary = b"\x00" in prefix[:8192]
        return FileState(resolved, True, digest.hexdigest(), size, content, binary, sensitive)
    except OSError:
        return FileState(resolved, resolved.exists(), sensitive=sensitive)


def scan(root: Path) -> tuple[dict[str, FileState], bool]:
    states: dict[str, FileState] = {}
    total = 0
    complete = True
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for name in filenames:
            if len(states) >= MAX_SCAN_FILES or total >= MAX_SCAN_BYTES:
                complete = False
                return states, complete
            state = capture(Path(dirpath) / name)
            states[str(state.path)] = state
            total += int(state.size or 0)
    return states, complete


def public_file(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "before_blob_ref"}
