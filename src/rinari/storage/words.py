"""Finding things by their names, for SQL: `says(words, name, …)` and `folder_name(path)`.

SQLite's own LIKE knows the case of ASCII only, and no accents.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

#: The folder that the Engine makes for a conversation without one of the owner's: its
#: name says nothing of it, and all of them would be found by «chat».
_MADE = re.compile(r"(chat|ses)_[0-9A-Z]{26}")

#: Letters that Unicode does not take apart, by the names it gives them: ł is «L WITH
#: STROKE», the i without a dot «DOTLESS I» and œ «LIGATURE OE».
_WHOLE = re.compile(r"LATIN SMALL (?:LETTER|LIGATURE) (?:DOTLESS )?([A-Z]{1,2})(?: WITH .+)?")


@lru_cache(maxsize=4096)
def _plain(letter: str) -> str:
    named = _WHOLE.fullmatch(unicodedata.name(letter, ""))
    return named[1].lower() if named else letter


# Who types a search asks for the same names at each letter.
@lru_cache(maxsize=32768)
def fold(text: str) -> str:
    """The text without its case and its accents, in any language."""
    if text.isascii():
        return text.casefold()
    letters = (c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return "".join(map(_plain, "".join(letters).casefold()))


def says(words: str, *names: str | None) -> bool:
    """Whether each of those words (`fold`) is in the names, in any order."""
    said = " ".join(fold(name) for name in names if name)
    return all(word in said for word in words.split())


@lru_cache(maxsize=32768)
def folder_name(path: str | None) -> str:
    name = re.split(r"[\\/]+", (path or "").rstrip("\\/"))[-1]
    return "" if _MADE.fullmatch(name) else name


__all__ = ["fold", "folder_name", "says"]
