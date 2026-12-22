"""Checkpoint core: agent-owned change tracking and restore planning (phase 3).

A checkpoint snapshots the *current* dirty state of the repository working
tree, classifying each path by ownership against the session's worktree
baseline (captured at session start, `projects.worktree`):

    agent   dirty now, absent from the session baseline (the agent did it)
    user    dirty before the session, unchanged since (user's own work)
    mixed   dirty before the session AND changed since (both owners)

Restore semantics are deliberately conservative: a restore only rewrites
paths it can attribute to the agent. `user` paths are never touched, and
`mixed` paths are reported (mixed ownership detection) and only rewritten
when explicitly allowed -- clobbering a user's pre-session work silently is
exactly what the dirty-worktree protection exists to prevent.

The checkpoint stores, per path, the content bytes captured at create time:
`rinari undo` puts agent-owned paths back to that content, and removes the
ones that were not there then. A path whose content was not kept (too big, a
repository of its own) is said and left alone: what is there is never removed
for want of a copy.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from rinari.projects._git_process import run_git
from rinari.projects.worktree import _sha256_bounded
from rinari.shared.errors import InvalidUsageError
from rinari.shared.git_names import status_entries

OWNERSHIP_AGENT = "agent"
OWNERSHIP_USER = "user"
OWNERSHIP_MIXED = "mixed"

#: What is kept of a path (`checkpoint_files.prior_source`).
KEPT = "snapshot"  # its content
NOT_KEPT = "unstored"  # it was there, and its content was not kept
ABSENT = "absent"  # it was not there: the agent had deleted it

#: Of one file, of a checkpoint, and how many paths it covers.
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 256 * 1024 * 1024
MAX_CHECKPOINT_FILES = 5_000
GIT_TIMEOUT_S = 30.0


@dataclass(frozen=True, slots=True)
class CheckpointEntry:
    path: str
    ownership: str
    prior_status: str
    prior_sha: str | None
    prior_bytes: bytes | None
    exists: bool

    @property
    def source(self) -> str:
        if not self.exists:
            return ABSENT
        return NOT_KEPT if self.prior_bytes is None else KEPT

    def to_dict(self) -> dict:
        """What it says of the path, never the content itself."""
        return {
            "path": self.path,
            "ownership": self.ownership,
            "prior_status": self.prior_status,
            "prior_source": self.source,
            "prior_sha": self.prior_sha,
            "exists": self.exists,
            "bytes": len(self.prior_bytes) if self.prior_bytes is not None else None,
        }


@dataclass(frozen=True, slots=True)
class RestoreOp:
    path: str
    action: str  # restore | delete | skip | noop
    reason: str
    ownership: str
    #: The reason for a client: agent | same | user | mixed | not_kept | failed.
    code: str = "agent"

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "action": self.action,
            "reason": self.reason,
            "code": self.code,
            "ownership": self.ownership,
        }


def classify_worktree(
    root: Path, baselines: dict[str, tuple[str, str | None]]
) -> list[CheckpointEntry]:
    """Classify the current dirty tree against the session baseline.

    Returns one entry per dirty path (staged or unstaged, untracked included):
    every file of a new folder, and a folder that was already there before the
    session as that one path.
    """
    root = root.resolve()
    changed = {}
    for status, path in _changed(root):
        owner, baseline = _baseline_for(path, baselines)
        changed[path if baseline is None else owner] = (status, baseline, owner != path)
    if len(changed) > MAX_CHECKPOINT_FILES:
        raise InvalidUsageError(
            f"Too many changed files for a checkpoint: {len(changed)} (at most "
            f"{MAX_CHECKPOINT_FILES})",
            hint="Leave out what is generated (.gitignore), or commit first.",
        )
    entries: list[CheckpointEntry] = []
    room = MAX_CHECKPOINT_BYTES
    for path, (status, baseline, in_folder) in changed.items():
        if baseline is not None and in_folder:
            entries.append(
                CheckpointEntry(path, OWNERSHIP_USER, baseline[0], None, None, exists=True)
            )
            continue
        target = root / path
        exists = target.exists() or target.is_symlink()
        sha = _sha256_bounded(target) if exists else None
        if baseline is None:
            ownership = OWNERSHIP_AGENT
        elif status == "??" or baseline[1] is None or sha is None or baseline[1] == sha:
            ownership = OWNERSHIP_USER
        else:
            ownership = OWNERSHIP_MIXED
        # The owner's own is never put back: nothing of it is kept.
        kept = _content(target, room) if ownership != OWNERSHIP_USER else None
        room -= len(kept or b"")
        entries.append(
            CheckpointEntry(
                path=path,
                ownership=ownership,
                prior_status=status,
                prior_sha=sha,
                prior_bytes=kept,
                exists=exists,
            )
        )
    return entries


def plan_restore(
    entries: list[CheckpointEntry], *, allow_mixed: bool = False, root: Path | None = None
) -> list[RestoreOp]:
    """What a restore of this checkpoint would do, per path (`root`: as it is now)."""
    ops: list[RestoreOp] = []
    for entry in entries:
        if entry.ownership == OWNERSHIP_USER:
            action, code, reason = "skip", "user", "user-owned (pre-session)"
        elif entry.ownership == OWNERSHIP_MIXED and not allow_mixed:
            action, code = "skip", "mixed"
            reason = "mixed ownership (user work + in-session changes); use --allow-mixed"
        elif entry.source == NOT_KEPT:
            action, code = "skip", "not_kept"
            reason = "its content was not kept (too big, or not a plain file)"
        elif root is not None and _as_it_was(root / entry.path, entry):
            action, code, reason = "noop", "same", "already as it was"
        elif entry.exists:
            action, code, reason = "restore", "agent", "agent-owned"
        else:
            action, code, reason = "delete", "agent", "agent-owned, and it was not there"
        ops.append(RestoreOp(entry.path, action, reason, entry.ownership, code))
    return ops


def apply_restore(root: Path, entry: CheckpointEntry) -> str:
    """Undo one agent-owned path to its checkpoint content. Returns the action."""
    target = root / entry.path
    if entry.prior_bytes is None and (entry.exists or not (target.exists() or target.is_symlink())):
        return "noop"  # nothing was kept of it, or it is already gone
    if not target.parent.resolve().is_relative_to(root.resolve()):
        raise OSError("its folder is a link to another place now")
    if entry.prior_bytes is not None:
        _write(target, entry.prior_bytes)
        return "restored"
    if target.is_dir() and not target.is_symlink():
        raise IsADirectoryError("there is a folder there now")
    target.unlink()
    return "deleted"


def _write(target: Path, content: bytes) -> None:
    """All of it, or what was there stays. A link is replaced, not written through."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".rinari-{uuid4().hex[:12]}.tmp")
    try:
        temporary.write_bytes(content)
        if target.is_file() and not target.is_symlink():
            shutil.copymode(target, temporary)
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink()


def _as_it_was(target: Path, entry: CheckpointEntry) -> bool:
    if entry.prior_bytes is None:
        return not (target.exists() or target.is_symlink())
    return _content(target, MAX_SNAPSHOT_BYTES) == entry.prior_bytes


def _changed(root: Path) -> list[tuple[str, str]]:
    entries = _status(root)
    if any(code == "??" and path.endswith("/") for code, path in entries):
        # New folders, file by file. Not asked for when there is none: git may be
        # set not to list new files, and then the owner's are not in the baseline.
        entries = _status(root, "--untracked-files=all")
    # `git rm --cached x` lists it twice: what is on disk is the second one.
    listed = {path.rstrip("/"): code.strip() for code, path in entries}
    return [(code, path) for path, code in listed.items()]


def _status(root: Path, *options: str) -> list[tuple[str, str]]:
    result = run_git(root, ["status", "--porcelain=v1", "-z", *options], timeout_s=GIT_TIMEOUT_S)
    if result.returncode != 0:
        # An empty list would be a checkpoint that says it kept everything.
        raise InvalidUsageError(
            "Git could not list what has changed", hint=result.stderr.strip() or result.error
        )
    return status_entries(result.stdout)


def _baseline_for(
    path: str, baselines: dict[str, tuple[str, str | None]]
) -> tuple[str, tuple[str, str | None] | None]:
    """The entry of the baseline that covers `path`, and whose it is: its own, or
    that of the folder it is in."""
    probe = path
    while True:
        entry = baselines.get(probe)
        if entry is not None or probe == "":
            return probe, entry
        probe = "/".join(probe.split("/")[:-1])


def _content(path: Path, room: int) -> bytes | None:
    """The whole of a file, None when it cannot be kept whole."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > min(room, MAX_SNAPSHOT_BYTES - 1):
            return None
        return path.read_bytes()
    except OSError:
        return None
