"""Removing a file or a folder whole, or as much of it as can go now.

`shutil.rmtree` stops at the first file another program has open, and at the
read-only ones Git leaves on Windows. Here the rest goes all the same, and what
could not is counted: who asked can say so, and try again later. A link (a
Windows junction too) goes as what it is; what it points at is never touched.
"""

from __future__ import annotations

import contextlib
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

#: Whether that file or folder (its path, its `lstat`) has to stay.
Keep = Callable[[str, os.stat_result], bool]

#: On Windows, what lifts the length limit of a path.
_LONG = "\\\\?\\"
#: On Windows, the bit of a reparse tag that says «this stands for another place»:
#: links and junctions have it, a folder that OneDrive keeps does not.
_STANDS_FOR_ANOTHER = 0x2000_0000


@dataclass(slots=True)
class Removal:
    """How it went, in files (a folder that had to stay whole counts as one)."""

    removed: int = 0
    kept: int = 0
    #: Still there: another program has it, or the time was over before it.
    left: int = 0
    late: bool = False

    def add(self, other: Removal) -> None:
        self.removed += other.removed
        self.kept += other.kept
        self.left += other.left
        self.late = self.late or other.late


def remove(path: str | Path, *, keep: Keep | None = None, until: float | None = None) -> Removal:
    """Remove `path` and all that is in it, but what `keep` says, until that moment
    of `time.monotonic()`. Never raises: what is still there is in the result."""
    done = Removal()
    start = _reach(path)
    try:
        todo = [(start, os.lstat(start))]
    except FileNotFoundError:
        return done
    except OSError:
        done.left = 1
        return done

    def in_time() -> bool:
        done.late = done.late or (until is not None and time.monotonic() >= until)
        return not done.late

    folders: list[str] = []  # Each one before what is in it.
    not_empty: set[str] = set()
    while todo:
        item, info = todo.pop()
        if in_time():
            if keep is not None and keep(item.removeprefix(_LONG), info):
                done.kept += 1
                not_empty.add(os.path.dirname(item))
                continue
            if not is_folder(info):
                if _drop(os.unlink, item):
                    done.removed += 1
                    continue
            else:
                with contextlib.suppress(OSError):
                    todo += _listing(item, writable=True)
                    folders.append(item)
                    continue
        done.left += 1
        not_empty.add(os.path.dirname(item))
    for folder in reversed(folders):
        if folder not in not_empty:
            if in_time() and _drop(os.rmdir, folder):
                continue
            done.left += 1
        not_empty.add(os.path.dirname(folder))
    return done


def is_folder(info: os.stat_result) -> bool:
    """A folder of its own, not a link to one."""
    link = getattr(info, "st_reparse_tag", 0) & _STANDS_FOR_ANOTHER
    return stat.S_ISDIR(info.st_mode) and not link


def inside(folder: str | Path) -> list[tuple[Path, os.stat_result]]:
    """What a folder has right in it, each with its `lstat`."""
    return [(Path(item.removeprefix(_LONG)), info) for item, info in _listing(_reach(folder))]


def _reach(path: str | Path) -> str:
    full = os.path.abspath(path)
    return full if os.name != "nt" or full.startswith("\\\\") else _LONG + full


def _listing(folder: str, *, writable: bool = False) -> list[tuple[str, os.stat_result]]:
    if writable and os.name != "nt" and not os.access(folder, os.W_OK):
        os.chmod(folder, stat.S_IRWXU)  # Nothing leaves a read-only folder.
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            with contextlib.suppress(FileNotFoundError):  # Gone meanwhile.
                found.append((entry.path, entry.stat(follow_symlinks=False)))
    return found


def _drop(how: Callable[[str], None], path: str) -> bool:
    """Whether it is gone."""
    try:
        try:
            how(path)
        except PermissionError:
            if os.name != "nt":
                raise
            os.chmod(path, stat.S_IWRITE)  # Read-only: Windows does not remove those.
            how(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


__all__ = ["Keep", "Removal", "inside", "is_folder", "remove"]
