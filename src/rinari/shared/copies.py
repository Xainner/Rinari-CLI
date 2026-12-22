"""A copy of a project that one agent works in: a git worktree inside its folder.

What is written, looked at, run or verified in a copy is about that copy, never
about the project, until its branch is merged. Which tree it is comes from the
path alone, so it holds whoever acts there: a subagent, a child conversation, or
the conversation that opened them.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Where they live in the project, as `<COPIES_DIR>/<COPIES_PREFIX>/<name>`: the
#: name of the branch, which is always `<COPIES_PREFIX>/<name>`.
COPIES_DIR = ".rinari-worktrees"
COPIES_PREFIX = "rinari"


def copy_of(path: str | Path | None) -> str:
    """The copy `path` is in (the innermost one), "" when it is in none."""
    if not path or COPIES_DIR not in (text := str(path)):
        return ""
    parts = os.path.normpath(text).split(os.sep)
    for index in range(len(parts) - 3, -1, -1):
        if parts[index] == COPIES_DIR and parts[index + 1] == COPIES_PREFIX:
            return os.sep.join(parts[: index + 3])
    return ""


def own_copy(project: str | Path | None, cwd: str | Path | None) -> Path | None:
    """`cwd`, when who works there works in a copy of `project`. None when that is
    `project` itself (which may be a copy too), or the copy is no longer there."""
    copy = copy_of(cwd)
    if not copy or _real(copy) == _real(copy_of(project)) or not os.path.isdir(cwd):
        return None
    return Path(cwd)


def work_tree(
    project: str | Path | None, cwd: str | Path | None, folder: str | Path | None = None
) -> Path | None:
    """The tree of `project` that who works in `cwd` works in, or the one `folder` is in.

    The project, or a copy of it: `cwd` for who works in it, since a project that
    is a subfolder of its repository is that same subfolder of the copy.
    """
    if folder and _real(copy_of(folder)) != _real(copy_of(cwd)):
        cwd = copy_of(folder)
    return own_copy(project, cwd) or (Path(project) if project else None)


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path)) if path else ""
