"""The names of files as git lists them.

Without `-z` git writes a name that is not plain ASCII in quotes and with its
bytes escaped: `configuración.md` is `"configuraci\\303\\263n.md"`. Read as it
comes, no file has that name: the change could not be opened, nor told apart
from what was there before the session.
"""

from __future__ import annotations

import re

_BYTE = re.compile(r"\\[0-7]{3}")
_ESCAPE = re.compile(r'\\([0-7]{3}|[abtnvfr"\\])')
_LETTERS = dict(zip('abtnvfr"\\', '\a\b\t\n\v\f\r"\\', strict=True))


def status_entries(output: str) -> list[tuple[str, str]]:
    """`(XY, path)` of what `git status --porcelain=v1 -z` lists: a renamed file by
    the name it has now, a folder with its final slash."""
    entries: list[tuple[str, str]] = []
    records = iter(output.split("\0"))
    for record in records:
        code, path = record[:2], record[3:]
        if not path or code == "##":
            continue
        if "R" in code or "C" in code:
            next(records, None)  # the name it had
        entries.append((code, path))
    return entries


def listed(output: str) -> list[str]:
    """The paths of a `--name-only -z` listing, in order and once each."""
    return sorted({path for path in output.split("\0") if path})


def unquoted(path: str) -> str:
    """A name kept as git escaped it, the way it is on disk."""
    if not _BYTE.search(path):
        return path
    plain = _ESCAPE.sub(
        lambda match: chr(int(match[1], 8)) if match[1].isdigit() else _LETTERS[match[1]], path
    )
    try:
        return plain.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return path


__all__ = ["listed", "status_entries", "unquoted"]
