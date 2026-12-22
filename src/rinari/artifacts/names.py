"""A file of its own for each thing a tool leaves in the conversation's folder."""

from __future__ import annotations

from itertools import count
from pathlib import Path

from rinari.artifacts.store import os_path


def own_file(folder: Path, name: str) -> Path:
    """`folder/name`, or the next free one: two results of one second are two files.

    The name is taken as it is chosen (the file is left there, empty), so two
    calls at once, a subagent's and its parent's, never choose the same one.
    """
    os_path(folder).mkdir(parents=True, exist_ok=True)
    stem, suffix = Path(name).stem, Path(name).suffix
    for number in count(1):
        path = folder / (name if number == 1 else f"{stem}-{number}{suffix}")
        try:
            os_path(path).touch(exist_ok=False)
        except FileExistsError:
            continue
        return path
    raise AssertionError("unreachable")
