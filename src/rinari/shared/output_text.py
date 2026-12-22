"""What a program wrote, as text.

A program does not say what encoding it writes in. Most write UTF-8. On Windows
the older ones do not: `dir`, `net`, `where` and PowerShell itself write in the
console's code page (`oem`); a file saved as «ANSI» and shown with `type`, or a
Python that is not in UTF-8 mode, in the system's (`mbcs`); and `wsl` in UTF-16.
Read as UTF-8, `año` came out as `a�o`.

One command mixes them, so each line is read on its own: as UTF-8 when it is, and
otherwise in the page where it looks most like writing. In the wrong one, letters
turn into symbols inside a word (`a¤o`) or into letters the user's language does
not have (`cußndo`); a program writes many lines in a row in the same page, so what
one line leaves open its neighbours settle. The pages and the letters are the ones
Windows says this user has: no language is written here.

Elsewhere everything is UTF-8, and what is not shows as `�`.
"""

from __future__ import annotations

import codecs
import ctypes
import re
import sys
import unicodedata
from functools import lru_cache
from itertools import repeat
from typing import NamedTuple

#: What it costs to change page from one line to the next, and to say that a lone
#: line is in the system's page and not in the console's, which is the usual one.
_CHANGE = 1.0
_LESS_USUAL = 0.3

#: How much of a line is looked at, and when a reading is already impossible: more
#: would say the same.
_ENOUGH = 1024
_IMPOSSIBLE = 8.0

_NOT_ASCII = re.compile(r"[^\x00-\x7f]")
_SIGN = re.compile(r"[^\w\x00-\x7f]|[ªº¹²³¼½¾\u0660-\u0669]")
_WORD = re.compile(r"[^\W\d_]+")
#: Latin, Greek and Cyrillic: no word has letters of two.
_SCRIPTS = [
    re.compile(r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]"),
    re.compile(r"[\u0370-\u03ff]"),
    re.compile(r"[\u0400-\u052f]"),
]
_ODD = re.compile(rb"[\x80-\xff]")
#: The colours of a terminal, next to a word but not part of it.
_COLOUR = re.compile(rb"\x1b\[[0-9;]*m")
#: What text does not have: a file that is not text is not read letter by letter.
_BINARY = re.compile(rb"[\x00-\x06\x0e-\x1a\x1c-\x1f]")


class _Letters(NamedTuple):
    own: frozenset[str]
    #: Those its languages only use in words of others.
    borrowed: frozenset[str]


def decode_output(data: bytes, *, cut_start: bool = False, cut_end: bool = False) -> str:
    """The text of what a program wrote.

    `cut_start`: earlier output was left out, maybe in the middle of a character.
    `cut_end`: more is coming or the rest was left out, so half a character waits.
    """
    data, pages = bytes(data), _pages()
    if cut_start:
        data = data[_orphans(data) :]
    parts = _parts(data, pages)
    if cut_end:
        _take_half(parts)
    return "".join(_utf16(part) if wide else _narrow(part, pages) for wide, part in parts)


def program_text(data: bytes | None) -> str:
    """The whole output of a program that ended, with every line ending as `\\n`: what
    `text=True` gives, without guessing one encoding for every program."""
    return decode_output(data or b"").replace("\r\n", "\n").replace("\r", "\n")


class OutputDecoder:
    """The same for output shown as it arrives: what was shown is not taken back."""

    def __init__(self) -> None:
        self._pages = _pages()
        self._half = b""  # of a character
        self._line = b""  # what was shown of the line being written
        self._best = _start(self._pages)

    def decode(self, data: bytes, final: bool = False) -> str:
        parts = _parts(self._half + data, self._pages)
        self._half = b"" if final else _take_half(parts)
        return "".join(_utf16(part) if wide else self._narrow(part) for wide, part in parts)

    def _narrow(self, data: bytes) -> str:
        if not self._pages:
            return data.decode("utf-8", "replace")
        if _is_utf8(data):
            self._go_on(self._line + data)
            return data.decode("utf-8")
        return "".join([self._piece(part) for part in data.splitlines(keepends=True)])

    def _piece(self, data: bytes) -> str:
        """A line, or what has come of it."""
        line, codec = self._line + data, "utf-8"
        if _is_doubtful(line):
            best, _ = _step(self._best, _costs(line, self._pages, _letters(self._pages)))
            codec = (*self._pages, "utf-8")[_lowest(best)]
            if data.endswith((b"\n", b"\r")):
                self._best = best
        self._go_on(line)
        return data.decode(codec, "replace")

    def _go_on(self, line: bytes) -> None:
        line = line[max(line.rfind(b"\n"), line.rfind(b"\r")) + 1 :][-_ENOUGH:]
        self._line = line[_orphans(line) :]


def _narrow(data: bytes, pages: tuple[str, ...]) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return _by_line(data, pages, _letters(pages)) if pages else data.decode("utf-8", "replace")


def _by_line(data: bytes, pages: tuple[str, ...], letters: _Letters | None) -> str:
    lines = data.splitlines(keepends=True)
    doubtful = [at for at, line in enumerate(lines) if _is_doubtful(line)]
    best, steps = _start(pages), []
    for at in doubtful:
        best, came = _step(best, _costs(lines[at], pages, letters))
        steps.append(came)
    # The cheapest way through all of them, told from the last one back.
    readings, page = ["utf-8"] * len(lines), _lowest(best)
    for at, came in zip(reversed(doubtful), reversed(steps), strict=True):
        readings[at] = (*pages, "utf-8")[page]
        page = came[page]
    return "".join(map(bytes.decode, lines, readings, repeat("replace")))


def _start(pages: tuple[str, ...]) -> tuple[float, ...]:
    return (0.0, *[_LESS_USUAL] * len(pages))


def _step(
    best: tuple[float, ...], costs: tuple[float, ...]
) -> tuple[tuple[float, ...], tuple[int, ...]]:
    """One line more: what each reading costs up to here, and the one before it."""
    low = _lowest(best)
    change = best[low] + _CHANGE
    came = tuple([at if cost <= change else low for at, cost in enumerate(best)])
    total = tuple([min(cost, change) + more for cost, more in zip(best, costs, strict=True)])
    return total, came


def _lowest(costs: tuple[float, ...]) -> int:
    return costs.index(min(costs))


def _costs(line: bytes, pages: tuple[str, ...], letters: _Letters | None) -> tuple[float, ...]:
    """How little each reading looks like writing: in each page, and in UTF-8 with
    what is broken marked. Only the words that are not plain tell anything, and in a
    listing they are the same in line after line."""
    at = _ODD.search(line).start()
    words = _COLOUR.sub(b" ", line[max(at - _ENOUGH, 0) : at + 8 * _ENOUGH]).split()
    odd = b" ".join([word for word in words if not word.isascii()])
    return _judged(odd[:_ENOUGH], pages, letters)


@lru_cache(maxsize=4096)
def _judged(odd: bytes, pages: tuple[str, ...], letters: _Letters | None) -> tuple[float, ...]:
    """Bytes that make a whole character of UTF-8 are seldom there by chance, so each
    one tells against the pages."""
    in_utf8 = odd.decode("utf-8", "replace")
    broken = in_utf8.count("\ufffd")
    whole = sum(map(len, _NOT_ASCII.findall(in_utf8))) - broken
    in_pages = [whole + _oddness(odd.decode(page, "replace"), letters) for page in pages]
    return (*in_pages, 2.0 * broken)


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_doubtful(line: bytes) -> bool:
    return not _is_utf8(line) and not _BINARY.search(line)


# -- pieces of a character, and UTF-16 ---------------------------------------------


def _take_half(parts: list[tuple[bool, bytes]]) -> bytes:
    """Take from the end the start of a character still to be completed."""
    if not parts:
        return b""
    wide, last = parts[-1]
    whole = len(last) - (len(last) % 2 if wide else _unfinished(last))
    parts[-1] = wide, last[:whole]
    return last[whole:]


def _unfinished(data: bytes) -> int:
    for back in range(1, min(4, len(data) + 1)):
        byte = data[-back]
        if byte >= 0xC0:
            size = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return back if back < size else 0
        if byte < 0x80:
            break
    return 0


def _orphans(data: bytes) -> int:
    """How many bytes at the start end a character that was cut off."""
    if data.startswith(b"\0"):
        return 1
    count = 0
    while count < min(3, len(data)) and 0x80 <= data[count] < 0xC0:
        count += 1
    return count


def _parts(data: bytes, pages: tuple[str, ...]) -> list[tuple[bool, bytes]]:
    """The output in pieces, each with whether it is UTF-16. Two programs can write in
    a row, so it is told line by line: there a line ends in `\\n\\0`."""
    if not pages or b"\0" not in data:
        return [(False, data)]
    parts, at = [], 0
    while at < len(data):
        end = data.find(b"\n\0", at) + 2
        if end < 2:
            end = len(data)
        start = max(at, data.rfind(b"\n", at, max(at, end - 2)) + 1)
        if not _is_utf16(data[start:end]):
            start = end
        parts += [
            (wide, part)
            for wide, part in ((False, data[at:start]), (True, data[start:end]))
            if part
        ]
        at = end
    return parts


def _is_utf16(line: bytes) -> bool:
    """In UTF-16 a zero follows each plain character. Zeros also separate the names of
    a list (`git ls-files -z`), but there they follow a whole name."""
    pairs = len(line) // 2
    if (line.endswith(b"\n\0") and len(line) % 2) or b"\0" in line[::2]:
        return False
    plain = line[1::2].count(0)
    marked = line.startswith(codecs.BOM_UTF16_LE) or line.endswith(b"\r\0\n\0")
    return marked or (pairs > 3 and plain * 4 > pairs * 3)


def _utf16(data: bytes) -> str:
    text = data[: len(data) & ~1].decode("utf-16-le", "replace").removeprefix("\ufeff")
    # Cut in the middle of a character: the byte that is left is it when it is plain.
    return text + data[len(data) & ~1 :].decode("ascii", "ignore")


# -- how much a reading looks like writing ----------------------------------------


def _oddness(text: str, letters: _Letters | None) -> float:
    padded = f" {text} "
    odd = 0.0
    for match in _SIGN.finditer(padded):
        odd += _odd_sign(match[0], padded[match.start() - 1], padded[match.end()])
        if odd >= _IMPOSSIBLE:
            return odd
    for match in _WORD.finditer(padded):
        if not match[0].isascii():
            odd += _odd_word(match[0], padded[match.start() - 1], padded[match.end()])
    return odd + (_foreign(text, letters) if letters else 0)


def _foreign(text: str, letters: _Letters) -> float:
    """Each letter the user's languages lack, once however many times it is there."""
    others = {char for char in _NOT_ASCII.findall(text.lower()) if _kind(char) == "letter"}
    return sum(0.2 if char in letters.borrowed else 0.6 for char in others - letters.own)


@lru_cache(maxsize=2048)
def _kind(char: str) -> str:
    category = unicodedata.category(char)
    if char in "ªº°":
        return "ordinal"
    if category[0] in "LM":
        return "letter"
    if category in ("Cc", "Cn", "Co", "Cs") or char == "\ufffd":
        return "control"
    if category == "Cf":
        return "joiner"
    if category[0] == "Z":
        return "space"
    if "\u2500" <= char <= "\u259f":
        return "box"
    if char in "\u201c\u201d\u2018":
        return "quote"  # opens in some languages and closes in others
    if category in ("Ps", "Pi") or char in "¿¡\u201e\u201a":
        return "opening"
    if category in ("Pe", "Pf") or char == "…":
        return "closing"
    if category == "Pd":
        return "dash"
    return "loose" if category == "Sc" or char in "•·" else "symbol"


def _odd_sign(char: str, before: str, after: str) -> float:
    """What it costs that this sign, and not a letter, is between these two."""
    kind = _kind(char)
    if kind == "letter":
        return 0
    word_before, word_after = _kind(before) == "letter", _kind(after) == "letter"
    inside = word_before and word_after
    gaps = before.isspace(), after.isspace()
    if kind == "control":
        return 3
    if kind == "ordinal":  # `2º`, `n.º`, `25 °C`
        return 2 if inside else 0 if before.isalnum() or before == "." or not word_after else 0.5
    if kind == "joiner":
        return 0 if inside else 1
    if kind == "space":
        return 0.5 if any(gaps) else 0.3 if inside else 0
    if kind == "box":  # drawn next to one another; alone, only the bar of a table
        drawn = _kind(before) == "box", _kind(after) == "box"
        touching = sum(not (gap or box) for gap, box in zip(gaps, drawn, strict=True))
        return touching + (0 if any(drawn) or char in "│║" else 1.5)
    if kind == "dash":
        return 0.2 if inside else 0.5 if word_before or word_after else 0
    if kind == "quote":
        return 1 if inside else 0.5 if all(gaps) else 0
    if kind == "opening":  # French leaves a space inside `« »`
        return 1 if word_before else 0.5 if gaps[1] and char != "«" else 0
    if kind == "closing":
        if char == "\u2019":
            return 0 if word_before else 0.5
        return 1 if word_after else 0.5 if gaps[0] and char != "»" else 0
    if char == "·" and before + after in ("ll", "LL"):  # Catalan's
        return 0
    if inside:
        return 2
    if word_before or word_after:
        return 0.6
    return 0.5 if kind == "symbol" and all(gaps) else 0


def _odd_word(word: str, before: str, after: str) -> float:
    if word in ("ª", "º"):
        return 0
    if word.isupper():
        cost = 0.5 if len(word) == 1 else 0.0
    else:
        cost = 0.0 if word[1:] == word[1:].lower() else 2.0
    if before.isdigit() and after.isdigit():
        cost += 1
    if sum(1 for script in _SCRIPTS if script.search(word)) > 1:
        cost += 2
    return cost


# -- what Windows says of this user -------------------------------------------------


@lru_cache(maxsize=1)
def _pages() -> tuple[str, ...]:
    """The console's code page and the system's, once if they are the same."""
    if sys.platform != "win32":
        return ()
    console, system = ctypes.windll.kernel32.GetOEMCP(), ctypes.windll.kernel32.GetACP()
    pages = {console: "oem", system: "mbcs"} if console != system else {console: "oem"}
    return tuple(codec for page, codec in pages.items() if page != 65001)


@lru_cache(maxsize=1)
def _letters(pages: tuple[str, ...]) -> _Letters | None:
    """The letters beyond the plain ones of the user's languages, from Windows' own
    ICU. None where there is only one page to try, or a Windows without it."""
    if len(pages) < 2 or sys.platform != "win32":
        return None
    try:
        return _alphabet(_languages(), pages)
    except (OSError, AttributeError):
        return None


def _languages() -> list[str]:
    kernel = ctypes.windll.kernel32
    names = []
    for ask in (kernel.GetUserDefaultLocaleName, kernel.GetSystemDefaultLocaleName):
        name = ctypes.create_unicode_buffer(85)
        ask(name, len(name))
        names.append(name.value)
    count, size = ctypes.c_ulong(0), ctypes.c_ulong(0)
    by_name = 8
    kernel.GetUserPreferredUILanguages(by_name, ctypes.byref(count), None, ctypes.byref(size))
    several = ctypes.create_unicode_buffer(max(size.value, 1))
    kernel.GetUserPreferredUILanguages(by_name, ctypes.byref(count), several, ctypes.byref(size))
    return list(dict.fromkeys(filter(None, [*names, *several[:].split("\0")])))


def _alphabet(languages: list[str], pages: tuple[str, ...]) -> _Letters:
    only_from_system32 = 0x800
    icu = ctypes.CDLL("icu.dll", winmode=only_from_system32)
    handle, error = ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
    icu.ulocdata_open.restype = handle
    icu.ulocdata_open.argtypes = [ctypes.c_char_p, error]
    icu.ulocdata_close.argtypes = [handle]
    icu.ulocdata_getExemplarSet.restype = handle
    icu.ulocdata_getExemplarSet.argtypes = [handle, handle, ctypes.c_uint32, ctypes.c_int, error]
    icu.uset_contains.restype = ctypes.c_int8
    icu.uset_contains.argtypes = [handle, ctypes.c_int32]
    icu.uset_close.argtypes = [handle]
    high = bytes(range(0x80, 0x100))
    chars = {char for page in pages for char in high.decode(page, "replace").lower()}
    found: tuple[set[str], set[str]] = (set(), set())  # own, borrowed
    for language in languages:
        status = ctypes.c_int(0)
        data = icu.ulocdata_open(language.encode("ascii", "ignore"), ctypes.byref(status))
        if not data or status.value > 0:
            continue
        for sort, into in enumerate(found):
            status = ctypes.c_int(0)
            letters = icu.ulocdata_getExemplarSet(data, None, 0, sort, ctypes.byref(status))
            if letters and status.value <= 0:
                into.update(char for char in chars if icu.uset_contains(letters, ord(char)))
            if letters:
                icu.uset_close(letters)
        icu.ulocdata_close(data)
    return _Letters(frozenset(found[0]), frozenset(found[1] - found[0]))


__all__ = ["OutputDecoder", "decode_output", "program_text"]
