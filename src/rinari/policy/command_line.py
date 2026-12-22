"""What of a shell command is a command, and what is only text.

Policy judges the words of a command line. A commit message, a search, a
comment or a document written with `<<EOF` can hold those words without doing
anything: `git commit -m "docs: tidy; move /api to /v2"` moves nothing. And a
command can be on a second line, in `"$(...)"` or inside `bash -c "..."`, where
a pattern that looks at the start of the text does not see it.

`read_line` gives the commands a line runs, each with its own words, and the
files it redirects its output to. The same text means different things to cmd,
PowerShell and a POSIX shell, so it is read as the one that will run it does.
When that is not known it is read as each of them would, and what any of them
takes as a command is one.

It is no parser of those languages and no sandbox: it only sees what the text
says, not what a script or a variable holds.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field

#: On Windows a command may go to cmd.exe; elsewhere it never does.
MAY_BE_CMD = sys.platform == "win32"

# What may come before a program, and which of its options take a value.
_PREFIXES = {
    "sudo": "ugh",
    "env": "u",
    "nohup": "",
    "time": "",
    "timeout": "ks",
    "nice": "n",
    "exec": "a",
    "call": "",
}
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# What comes before the first command of a compound one.
_KEYWORDS = re.compile(r"^(?:(?:if|elif|while|until|then|else|do|fi|done|esac|!|\})(?:\s+|$))+")
_VALUE = r"(?:\"[^\"]*\"|[^\s\"=])+"
_CMD_KEYWORDS = re.compile(
    rf"^(?:@+|for\s.*?\sdo\s+|if\s+(?:/i\s+)?(?:not\s+)?(?:(?:exist|defined|errorlevel)\s+{_VALUE}"
    rf"|{_VALUE}\s*==\s*{_VALUE}|{_VALUE}\s+(?:equ|neq|lss|leq|gtr|geq)\s+{_VALUE})\s+)+",
    re.IGNORECASE,
)

# What is nothing special in any shell, read at once.
_ORDINARY = re.compile(r"[\w./:,+~-]+")
# Quotes that are characters of a word (`\"`), so that `words` gives it whole.
_DOUBLE, _SINGLE = "\x01", "\x02"
_WORD = re.compile(r"(?:\"[^\"]*\"|'[^']*'|\S)+")
_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")
_REDIRECT = re.compile(r"&?>>?([&|]?)[ \t]*((?:\"[^\"]*\"|'[^']*'|[^\s;&|()<>`\"'])*)")
_NOT_A_FILE = frozenset(
    {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "nul:", "$null"}
)
_DOCUMENT = re.compile(r"<<-?[ \t]*([\"'\\]?)([\w.-]+)[\"']?")
_RUNS_IN_TEXT = re.compile(r"\$\(|`")
# Stands for what another command gives.
_ELSEWHERE = "$(...)"
_MAX_DEPTH = 5


@dataclass(frozen=True, slots=True)
class CommandLine:
    """What a line runs: its commands, without their redirections, those of
    its substitutions and of the shells it starts included."""

    commands: tuple[str, ...] = ()
    # The files its redirections write.
    outputs: tuple[str, ...] = ()
    # What `ssh host <<EOF` reads: it runs on the other machine.
    remote: tuple[str, ...] = ()
    # Every quote and bracket closes, so nothing it runs is missing here.
    closed: bool = True
    # And they are simple commands: no substitution, block or other shell.
    plain: bool = True


@dataclass(frozen=True, slots=True)
class _Shell:
    quotes: str
    escape: str
    separators: str
    # What opens a place for other commands, and what closes it.
    opens: tuple[tuple[str, str], ...]
    # Which of those work inside double quotes.
    in_text: tuple[str, ...] = ()


_POSIX = _Shell("\"'", "\\", ";&|\n", (("$(", ")"), ("(", ")"), ("`", "`")), ("$(", "`"))
_POWERSHELL = _Shell("\"'", "`", ";&|\n", (("$(", ")"), ("(", ")"), ("{", "}")), ("$(",))
# It takes these for quotes too.
_CURLY_QUOTES = str.maketrans("\u201c\u201d\u201e\u2018\u2019\u201a\u201b", "\"\"\"''''")
# In cmd an apostrophe quotes nothing, `;` separates nothing and only the
# first line runs.
_CMD = _Shell('"', "^", "&|", (("(", ")"),))
# A program started without a shell gets its words as they are.
_NONE = _Shell('"', "", "", ())
_READ_BY = {
    **dict.fromkeys(("bash", "sh", "zsh", "dash", "ksh"), _POSIX),
    **dict.fromkeys(("powershell", "pwsh"), _POWERSHELL),
    "cmd": _CMD,
}
#: Programs that run what they are given.
SHELLS = frozenset(_READ_BY)
#: What a call says when it starts the program itself: no shell reads it.
NO_SHELL = "argv"


def program_name(token: str) -> str:
    """`C:\\tools\\RG.exe` → `rg`."""
    name = re.split(r"[\\/]", token)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def words(command: str) -> list[str]:
    """The words of one command, without their quotes."""
    return [_unquoted(match.group()) for match in _WORD.finditer(command)]


def program_words(command: str) -> list[str]:
    """Its words from the program on: without `sudo -u web`, `timeout 30`, `A=1`..."""
    return [_unquoted(match.group()) for match in _from_program(command)]


def without_quoted(command: str) -> str:
    """The command with each quoted text as one `'`."""
    return _QUOTED.sub("'", command)


def _unquoted(word: str) -> str:
    text = _QUOTED.sub(lambda match: match[1] if match[1] is not None else match[2], word)
    return text.replace(_DOUBLE, '"').replace(_SINGLE, "'")


def _from_program(command: str) -> list[re.Match[str]]:
    found = list(_WORD.finditer(command))
    at = 0
    while at < len(found):
        name = program_name(_unquoted(found[at].group()))
        if name in _PREFIXES:
            at += 1
            while at < len(found) and (option := found[at].group()).startswith("-"):
                at += 2 if len(option) == 2 and option[1] in _PREFIXES[name] else 1
            at += name == "timeout"  # how long
        elif _ASSIGNMENT.match(found[at].group()):
            at += 1
        else:
            break
    return found[at:]


def read_line(command: str, shell: str | None = None, depth: int = 0) -> CommandLine:
    """The commands of a line, as `shell` reads it (see the module's own words)."""
    text = (command or "").replace("\r\n", "\n").replace(_DOUBLE, "").replace(_SINGLE, "")
    if shell == NO_SHELL:
        reader = _Reader(_NONE, "", depth)
        reader.add_command(text)
        return reader.read()
    if shell in _READ_BY:
        return _Reader(_READ_BY[shell], text, depth).read()
    lines: list[CommandLine] = []
    for each in (_POSIX, _POWERSHELL, _CMD) if MAY_BE_CMD else (_POSIX, _POWERSHELL):
        reader = _Reader(each, text, depth)
        lines.append(reader.read())
        if reader.has_documents:
            break  # the others refuse the whole line
    return CommandLine(
        tuple(dict.fromkeys(command for line in lines for command in line.commands)),
        tuple(dict.fromkeys(output for line in lines for output in line.outputs)),
        tuple(dict.fromkeys(script for line in lines for script in line.remote)),
        all(line.closed for line in lines),
        all(line.plain for line in lines),
    )


@dataclass(slots=True)
class _Level:
    """The command being read, the quote it is in and what closes its place."""

    closes: str = ""
    quote: str = ""
    text: list[str] = field(default_factory=list)

    def begins(self) -> bool:
        return all(piece.isspace() for piece in self.text)


class _Reader:
    """One line, as one shell reads it."""

    def __init__(self, shell: _Shell, text: str, depth: int) -> None:
        if shell is _CMD:
            text = text.split("\n", 1)[0]
        elif shell is _POWERSHELL:
            text = text.translate(_CURLY_QUOTES)
        self._shell = shell
        self._text = text
        self._depth = depth
        self._levels = [_Level()]
        self._commands: list[str] = []
        self._outputs: list[str] = []
        self._remote: list[str] = []
        self._closed = self._plain = True
        # `<<TAG` waiting for its line to end: the tag, whether something in
        # the document runs, and the first command that may read it.
        self._waiting: list[tuple[str, bool, int]] = []
        self._never_close: set[str] = set()
        self.has_documents = False

    def read(self, *, document: bool = False) -> CommandLine:
        """`document`: it is text that a command reads, and only what its
        substitutions run is a command."""
        base = self._levels[0]
        if document:
            base.quote = "<<"
        index = 0
        while index < len(self._text):
            index = self._next(index)
        if document:
            base.quote = ""
            base.text.clear()
        # cmd takes a quote that never closes up to the end.
        if len(self._levels) > 1 or (base.quote and self._shell is not _CMD):
            # The shell runs nothing of it, or this does not read it well: each
            # piece of it may be a command.
            self._closed = self._plain = False
            for piece in re.split(r"[;&|\n]+", self._text):
                self.add_command(piece)
            for match in _REDIRECT.finditer(self._text):
                self._write_to(match)
        while self._levels:
            self._end()
            self._levels.pop()
        return CommandLine(
            tuple(dict.fromkeys(self._commands)),
            tuple(dict.fromkeys(self._outputs)),
            tuple(self._remote),
            self._closed,
            self._plain,
        )

    def add_command(self, text: str) -> None:
        """One command; what it gives a shell to run is read as that one does."""
        text = text.strip()
        if self._shell is _CMD:
            text = _CMD_KEYWORDS.sub("", text)
        text = _KEYWORDS.sub("", text)
        shell, given = "", ""
        if self._depth < _MAX_DEPTH:
            shell, given = _given_to_a_shell(text, self._shell)
        if given:
            self._plain = False
            self._add(read_line(given, shell, self._depth + 1))
        elif text:
            self._commands.append(text)

    def _add_text(self, text: str) -> None:
        """Text that a command reads: only what its substitutions run counts."""
        if self._depth < _MAX_DEPTH:
            self._add(_Reader(self._shell, text, self._depth + 1).read(document=True))
        elif _RUNS_IN_TEXT.search(text):
            self._closed = self._plain = False

    def _add(self, line: CommandLine) -> None:
        self._commands += line.commands
        self._outputs += line.outputs
        self._remote += line.remote
        self._closed = self._closed and line.closed
        self._plain = self._plain and line.plain

    def _end(self) -> None:
        """The command being read ends here."""
        level = self._levels[-1]
        text = "".join(level.text)
        level.text.clear()
        self.add_command(text)

    def _next(self, index: int) -> int:
        """Reads what is at `index`; returns where to go on."""
        text, shell, level = self._text, self._shell, self._levels[-1]
        if ordinary := _ORDINARY.match(text, index):
            level.text.append(ordinary.group())
            return ordinary.end()
        char = text[index]
        if level.quote == "'" or (level.quote and not shell.in_text):
            level.quote = "" if char == level.quote else level.quote
            level.text.append(char)
            return index + 1
        if char == shell.escape:
            return self._escaped(index)
        if char == level.closes and not level.quote:
            self._end()
            self._levels.pop()
            return index + 1
        for opener, closes in shell.opens:
            if text.startswith(opener, index) and self._opens(opener, index):
                if not level.begins() or opener not in "({":
                    level.text.append(_ELSEWHERE)
                self._levels.append(_Level(closes))
                self._plain = False
                return index + len(opener)
        if level.quote:
            level.quote = "" if char == level.quote else level.quote
        elif char in shell.quotes:
            level.quote = char
        elif char == "#" and (not index or text[index - 1] in " \t\n;&|("):
            # cmd has no comments, but one written there names no file.
            end = re.compile(r"[&|]" if shell is _CMD else r"\n").search(text, index)
            return end.start() if end else len(text)
        elif char in shell.separators and not text.startswith("&>", index):
            self._end()
            return self._read_documents(index) if char == "\n" and self._waiting else index + 1
        elif char in "&>":
            return self._redirect(index)
        elif shell is _POSIX and (char == ")" or self._begins_group(index)):
            self._end()  # `case x in a) ...`, `f() { ...`
            return index + 1
        elif char == "<" and shell is _POSIX and text.startswith("<<", index):
            return self._document(index)
        elif char == "@" and shell is _POWERSHELL:
            return self._here_string(index)
        elif char == "'":
            return index + 1  # cmd: only a character
        level.text.append(char)
        return index + 1

    def _opens(self, opener: str, index: int) -> bool:
        """Whether that is a place for commands there: `${name}` and cmd's
        `file(1).txt` are not."""
        before = self._text[index - 1 : index]
        if self._levels[-1].quote:
            return opener in self._shell.in_text
        if opener == "(" and self._shell is _CMD:
            return not before or before in " \t&|()"
        return opener != "{" or before != "$"

    def _begins_group(self, index: int) -> bool:
        before, after = self._text[index - 1 : index], self._text[index + 1 : index + 2]
        return (
            self._text[index] == "{" and after.isspace() and (not before or before in " \t\n;&|()")
        )

    def _escaped(self, index: int) -> int:
        """An escaped blank stays in its word and an escaped quote closes
        nothing: `words` reads what is kept here."""
        level = self._levels[-1]
        after = self._text[index + 1 : index + 2]
        if after == "\n":
            kept = " "  # the line goes on in the next one
        elif after == '"':
            kept = _DOUBLE
        elif after == "'" and not level.quote:
            kept = _SINGLE
        elif after == " " and not level.quote:
            kept = '" "'
        else:
            kept = self._text[index : index + 2]
        level.text.append(kept)
        return index + 2

    def _redirect(self, index: int) -> int:
        level = self._levels[-1]
        if self._text.startswith(">(", index):
            return index + 1  # it writes to what runs in there
        # `2> file`: which stream it is belongs to the redirection.
        if level.text and level.text[-1].isdigit() and (level.text[-2:-1] or [" "])[0].isspace():
            level.text.pop()
        level.text.append(" ")
        match = _REDIRECT.match(self._text, index)
        self._write_to(match)
        return match.end()

    def _write_to(self, match: re.Match[str]) -> None:
        target = _unquoted(match[2])
        stream = match[1] == "&" and re.fullmatch(r"\d|-", target)
        if target and not stream and target.lower() not in _NOT_A_FILE:
            self._outputs.append(target)
        if _RUNS_IN_TEXT.search(target):
            self._add_text(target)

    def _document(self, index: int) -> int:
        """`<<TAG`: the command reads the lines that follow this one."""
        match = _DOCUMENT.match(self._text, index)
        if match is None or self._text.startswith("<<<", index):
            after = index + (3 if self._text.startswith("<<<", index) else 2)
            self._levels[-1].text.append(self._text[index:after])
            return after
        self._waiting.append((match[2], not match[1], len(self._commands)))
        return match.end()

    def _read_documents(self, index: int) -> int:
        """The documents that begin after the line break at `index`."""
        waiting, self._waiting = self._waiting, []
        line = list(self._commands)
        for tag, expands, first in waiting:
            closing = re.compile(rf"\n[ \t]*{re.escape(tag)}[ \t]*(?=\n|$)")
            end = None if tag in self._never_close else closing.search(self._text, index)
            if end is None:
                self._never_close.add(tag)
                break  # those lines are read as commands
            self.has_documents = True
            document = self._text[index + 1 : end.start()]
            index = end.end()
            programs = [program_name(word) for c in line[first:] for word in program_words(c)[:1]]
            if "ssh" in programs:
                self._remote.append(document)
            shell = next((name for name in programs if name in SHELLS), None)
            if shell is not None and self._depth < _MAX_DEPTH:
                self._plain = False
                self._add(read_line(document, shell, self._depth + 1))
            elif expands:
                self._add_text(document)
        return index

    def _here_string(self, index: int) -> int:
        """PowerShell's `@'` ... `'@`: text on several lines."""
        level = self._levels[-1]
        opens = re.compile(r"@([\"'])[ \t]*\n").match(self._text, index)
        end = self._text.find(f"\n{opens[1]}@", opens.end() - 1) if opens else -1
        if end < 0:
            level.text.append("@")
            return index + 1
        if opens[1] == '"':
            self._add_text(self._text[opens.end() : end])
        level.text.append("_")
        return end + 3


def _given_to_a_shell(command: str, reader: _Shell) -> tuple[str, str]:
    """The shell `command` starts and what it gives it to run (`bash -c "..."`,
    `cmd /c ...`); nothing to run when it is a file."""
    found = _from_program(command)
    shell = program_name(_unquoted(found[0].group())) if found else ""
    if shell not in SHELLS or len(found) < 2:
        return "", ""
    for at, word in enumerate(found[1:], start=2):
        option = word.group().lower()
        if shell == "cmd":
            if switch := re.search(r"/[ck]", option):
                return shell, _the_rest(command[word.start() + switch.end() :])
        elif shell in ("powershell", "pwsh"):
            if len(option) > 1 and "-command".startswith(option):
                return shell, _the_rest(command[word.end() :])
        elif re.fullmatch(r"-[a-z]*c", option):
            if reader in (_POSIX, _POWERSHELL):
                # One word; after it go the names it is called with.
                return shell, _one_word(found[at].group()) if at < len(found) else ""
            return shell, _the_rest(command[word.end() :])
    if shell == "powershell" and not found[1].group().startswith("-"):
        # `powershell "Get-Item x"` is the same without the option.
        return shell, _the_rest(command[found[1].start() :])
    return "", ""


def _one_word(word: str) -> str:
    """A word as the program gets it: also without the escapes in its `"..."`."""

    def given(match: re.Match[str]) -> str:
        return match[2] if match[1] is None else re.sub(r"\\([$`\\])", r"\1", match[1])

    return _QUOTED.sub(given, word).replace(_DOUBLE, '"').replace(_SINGLE, "'")


def _the_rest(text: str) -> str:
    """All that follows, without the quotes around it."""
    text = text.strip()
    if text[:1] in ('"', "'"):
        quote, text = text[0], text[1:]
        end = text.rfind(quote)
        text = f"{text[:end]} {text[end + 1 :]}" if end >= 0 else text
        if quote == '"':
            text = re.sub(r"[\\`]\"", '"', text)
    return text.replace(_DOUBLE, '"').replace(_SINGLE, "'").strip()
