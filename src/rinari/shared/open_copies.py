"""The temporary copies of artifacts that other programs open.

One folder per artifact, ``<temp>/rinari-open/<16 hex>``. A copy that no
conversation can show any more goes once nothing was written there or asked of
it for a while; one that is wanted again is simply copied again. Only folders of
that shape are removed, and a link is never followed.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

from rinari.shared.removal import inside, is_folder, remove

#: Long enough for a program that still has the copy, or an edit saved in it.
KEEP_SECONDS = 7 * 24 * 3600
_NAME = re.compile(r"[0-9a-f]{16}")


def root() -> Path:
    return Path(tempfile.gettempdir()) / "rinari-open"


def _name(uri: str) -> str:
    return hashlib.sha256(uri.encode()).hexdigest()[:16]


def folder_of(uri: str) -> Path:
    """Where the copy of that artifact goes, marked as wanted now."""
    folder = root() / _name(uri)
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.utime(folder)
    return folder


def sweep(shown: Iterable[str]) -> None:
    """Remove old copies, but those of the artifacts in `shown`."""
    base = root()
    keep = {_name(uri) for uri in shown}
    limit = time.time() - KEEP_SECONDS
    with contextlib.suppress(OSError):
        if not is_folder(os.lstat(base)):
            return
        for folder, info in inside(base):
            if folder.name in keep or not _NAME.fullmatch(folder.name) or not is_folder(info):
                continue
            with contextlib.suppress(OSError):
                newest = max([info.st_mtime, *(item.st_mtime for _, item in inside(folder))])
                if newest < limit:
                    remove(folder)
