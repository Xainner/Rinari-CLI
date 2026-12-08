"""Fingerprints of the pieces of the library (plan «Entornos», D24 rule 1).

A fingerprint is the same on every system: values are hashed as canonical
JSON, and a folder as its files in a fixed order, by relative path with ``/``
and content only. Dates do not count, nor the files a system or an
interpreter makes on its own (``__pycache__``, ``.DS_Store``...), so the same
skill on Windows and on Linux has the same fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

#: Made by the system, an interpreter or git: never part of a piece.
IGNORED_NAMES = frozenset(
    {"__pycache__", ".DS_Store", "Thumbs.db", "desktop.ini", ".git", ".mypy_cache"}
)
IGNORED_SUFFIXES = (".pyc", ".pyo")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def value_hash(value: Any) -> str:
    """The fingerprint of a small value."""
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _raise(error: OSError) -> None:
    raise error


def tree_files(root: Path) -> list[tuple[str, Path]]:
    """``(relative path with /, path)`` of every file of a folder, in order.

    A folder that cannot be read raises: a failed read is not a deletion
    (D24 rule 3), so the caller skips the piece instead of dropping it.
    Links are not followed and not included."""
    found: list[tuple[str, Path]] = []
    for current, dirs, files in os.walk(root, onerror=_raise, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(
            name for name in dirs if name not in IGNORED_NAMES and not (here / name).is_symlink()
        )
        for name in files:
            if name in IGNORED_NAMES or name.endswith(IGNORED_SUFFIXES):
                continue
            path = here / name
            if path.is_symlink():
                continue
            found.append((path.relative_to(root).as_posix(), path))
    found.sort(key=lambda item: item[0])
    return found


def tree_hash(root: Path) -> tuple[str, int]:
    """The fingerprint of a folder and the bytes of its files."""
    digest = hashlib.sha256()
    size = 0
    for relative, path in tree_files(root):
        content = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                content.update(block)
                size += len(block)
        digest.update(relative.encode("utf-8") + b"\0" + content.hexdigest().encode() + b"\n")
    return digest.hexdigest(), size


__all__ = ["IGNORED_NAMES", "canonical", "tree_files", "tree_hash", "value_hash"]
