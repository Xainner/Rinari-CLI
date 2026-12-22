"""What of a shell command is a command, and what is only text.

Policy judges the words of a command line. A commit message, a search, a
comment or a document written with `<<EOF` can hold those words without doing
anything: `git commit -m "docs: tidy; move /api to /v2"` moves nothing. And a
command can be on a second line, in `"$(...)"` or inside `bash -c "..."`, where
a pattern that looks at the start of the text does not see it.

`read_line` gives the commands a line runs, each with the words its program
gets, and the files it redirects its output to. The same text means different
things to cmd, PowerShell and a POSIX shell, so it is read as the one that will
run it does (`shell_text.py`). When that is not known it is read as each of
them would, and what any of them takes as a command is one.

What a shell is given to run is read too, as far as the line itself says it:
`bash -c "..."`, `eval`, `iex`, `echo "..." | sh`, `bash <<EOF`, or a script
that the same line writes and then runs.

It is no sandbox: it only sees what the text says, not what a script or a
variable holds.
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache

from rinari.policy.shell_text import (
    ASSIGNMENT,
    READERS,
    Reader,
    Run,
    c_words,
    program_at,
    program_name,
    words,
)

#: On Windows a command may go to cmd.exe; elsewhere it never does.
MAY_BE_CMD = sys.platform == "win32"

_FAMILY = {
    **dict.fromkeys(("sh", "bash", "zsh", "dash", "ksh", "ash", "fish"), "sh"),
    **dict.fromkeys(("powershell", "pwsh"), "powershell"),
    **dict.fromkeys(("cmd", "%comspec%", "$comspec", "$env:comspec"), "cmd"),
}
#: Programs that run what they are given.
SHELLS = frozenset(_FAMILY)
#: What a call says when it starts the program itself: no shell reads it.
NO_SHELL = "argv"

# Options of PowerShell that take a value, next to the command itself.
_POWERSHELL_VALUES = (
    " configurationfile configurationname custompipename ep executionpolicy inputformat"
    " outputformat psconsolefile settingsfile version wd windowstyle workingdirectory"
)
# After this switch of cmd everything is the command: `cmd /d /s /c dir`.
_CMD_RUNS = re.compile(r"//?[ckr]", re.IGNORECASE)
# Programs that give a shell a word of theirs, and what comes before it.
_SCRIPT_AFTER = {
    **dict.fromkeys(
        ("su", "runuser", "script", "flock"), re.compile(r"-[A-Za-z]*c|--(?:session-)?command")
    ),
    **dict.fromkeys(("npm", "npx"), re.compile("-c|--call")),
    **dict.fromkeys(("watch", "parallel", "tmux", "screen"), re.compile(".*")),
    "git": re.compile("-c|-x|--exec|foreach|--recursive"),
}
# Programs that run the commands they read.
_READ_COMMANDS = frozenset({"su", "runuser", "at", "batch"})
# Those of PowerShell that start a program, with its words as one text.
_JOIN_WORDS = frozenset({"start-process", "saps", "start"})
_LISTED = re.compile(r"-a\w*", re.IGNORECASE)  # `-ArgumentList`, `-Args`
# Programs that keep in a file what they read or are given.
_KEEPS = frozenset(
    {"tee", "tee-object", "set-content", "sc", "add-content", "ac", "out-file", "new-item", "ni"}
)
# A shell in the words of these is text, or runs on another machine.
_RUN_NO_SHELL = re.compile(
    r"echo|printf|write-(?:output|host)|git|gh|[ef]?grep|rg|findstr|select-string|sls|man"
    r"|ssh|docker|podman|nerdctl|kubectl|lxc|vagrant|adb"
)
_BY_NAME = {".ps1": "powershell", ".bat": "cmd", ".cmd": "cmd"}
# A line that is not understood, taken apart.
_PIECES = (re.compile(r"[;&|\n]+"), re.compile(r"[;&|\n(){}`\"']+"))
_WRITTEN = re.compile(r">>?[ \t]*((?:\"[^\"]*\"|'[^']*'|[^\s;&|()<>`\"'])+)")
# What a batch file does nothing with.
_NO_COMMAND = re.compile(r"\s*(?:$|:|@?\s*rem\b)", re.IGNORECASE)
_MAX_DEPTH = 5
# The texts of a file, or of a pipe, that are kept apart.
_APART = 20
# How much is read of the scripts of a line, in characters, and what each one
# costs before its first.
_MOST, _EACH = 200_000, 100


@dataclass(frozen=True, slots=True)
class Command:
    """One command, with its words as its program gets them. `$(...)` stands
    for what another command gives."""

    words: tuple[str, ...]
    # Where its program is, after `A=1`, `sudo -u web`, `timeout 30`...; past
    # the end when it has none (`A=1`, or only a text in PowerShell).
    at: int = 0
    # What reads it: "sh", "powershell", "cmd" or NO_SHELL; None if not known.
    shell: str | None = None
    # What it prints goes on: to a file, a pipe or another command.
    passes: bool = False
    # The texts it reads, as with `<<EOF`.
    reads: tuple[str, ...] = ()

    @property
    def program(self) -> str:
        return program_name(self.words[self.at]) if self.at < len(self.words) else ""

    @property
    def given(self) -> tuple[str, ...]:
        return self.words[self.at + 1 :]


@dataclass(frozen=True, slots=True)
class CommandLine:
    """What a line runs: its commands, without their redirections, those of
    its substitutions and of the shells it starts included."""

    commands: tuple[Command, ...] = ()
    # The files its redirections write, and those they read.
    outputs: tuple[str, ...] = ()
    inputs: tuple[str, ...] = ()
    comments: tuple[str, ...] = ()
    # Every quote and bracket closes, so nothing it runs is missing here.
    closed: bool = True
    # And they are simple commands: no substitution, block or other shell.
    plain: bool = True


def read_line(command: str, shell: str | None = None) -> CommandLine:
    """The commands of a line, as `shell` reads it (see the module's own words)."""
    lines = readings(command, shell)
    if len(lines) == 1:
        return lines[0]
    return CommandLine(
        _once(command for line in lines for command in line.commands),
        *(
            tuple(dict.fromkeys(text for line in lines for text in getattr(line, kind)))
            for kind in ("outputs", "inputs", "comments")
        ),
        closed=all(line.closed for line in lines),
        plain=all(line.plain for line in lines),
    )


def readings(command: str, shell: str | None = None) -> tuple[CommandLine, ...]:
    """The same, apart for each shell that may be the one that reads it."""
    return _readings(command or "", shell, MAY_BE_CMD)


@lru_cache(maxsize=32)
def _readings(text: str, shell: str | None, may_be_cmd: bool) -> tuple[CommandLine, ...]:
    if shell == NO_SHELL or shell in _FAMILY:
        return (_read(text, shell, 0, (), _Whole()),)
    readers = {
        family: READERS[family](text).read()
        for family in (("sh", "powershell", "cmd") if may_be_cmd else ("sh", "powershell"))
    }
    return tuple(
        _Found(reader, family, None, 0, (), _Whole()).line()
        for family, reader in readers.items()
        if not reader.refused  # `<<EOF`: it runs nothing of such a line
    )


@dataclass(slots=True)
class _Whole:
    """What the scripts in a line have in common."""

    # What it leaves in a file, by the file's name.
    files: dict[str, list[str]] = field(default_factory=dict)
    # The scripts already read: `echo bash | bash` would never end.
    read: set[tuple] = field(default_factory=set)
    left: int = _MOST


def _read(text: str, shell: str, depth: int, stdin: tuple[str, ...], whole: _Whole) -> CommandLine:
    """`stdin`: the texts that what it runs may read."""
    if shell == NO_SHELL or depth > _MAX_DEPTH:
        reader = Reader(text)
        reader.closed = depth <= _MAX_DEPTH
        reader.end(Run(words=c_words(text)))
        return _Found(reader, NO_SHELL, NO_SHELL, depth, stdin, whole).line()
    family = _FAMILY[shell]
    return _Found(READERS[family](text).read(), family, family, depth, stdin, whole).line()


def _once(commands: Iterable[Command]) -> tuple[Command, ...]:
    found: dict[tuple, Command] = {}
    for each in commands:
        key = (each.words, each.at, each.shell, each.reads)
        found[key] = replace(each, passes=each.passes or (key in found and found[key].passes))
    return tuple(found.values())


class _Found:
    """The commands of a line that was read, with those that the shells it
    starts are given."""

    def __init__(
        self,
        reader: Reader,
        family: str,
        shell: str | None,
        depth: int,
        stdin: tuple[str, ...],
        whole: _Whole,
    ) -> None:
        self._commands: list[Command] = []
        self._reader, self._family, self._shell = reader, family, shell
        self._depth, self._stdin, self._whole = depth, stdin, whole
        # What each pipe has said so far, and up to which of its commands.
        self._said: dict[tuple[int, int], tuple[int, list[str]]] = {}
        whole.files.update((_file(text), [text]) for text in reader.pipes)

    def line(self) -> CommandLine:
        reader = self._reader
        for inner, run in reader.sinks:  # `a > >(b)`: b reads what a prints
            for each in inner:
                each.stdin += run.says()
        if not reader.closed:
            self._pieces()
        for run in reader.runs:
            self._add(run)
        if reader.closed and not self._depth and self._whole.left <= 0:
            self._pieces()
        return CommandLine(
            _once(self._commands),
            *(
                tuple(dict.fromkeys(filter(None, texts)))
                for texts in (reader.outputs, reader.inputs, reader.comments)
            ),
            closed=reader.closed,
            plain=reader.plain,
        )

    def _pieces(self) -> None:
        """Its shell runs nothing of the line, or this does not read it well, or
        not all of it: each piece may be a command."""
        reader = self._reader
        reader.closed = reader.plain = False
        reader.outputs += [words(name)[0] for name in _WRITTEN.findall(reader.text)]
        for apart in _PIECES:
            for piece in dict.fromkeys(apart.split(reader.text)):
                run = Run(words=words(piece))
                self._add(run)
                if self._whole.left <= 0:  # a script that was not read
                    for text in run.says():
                        self._add(Run(words=words(text)))

    def _add(self, run: Run) -> None:
        while run.assigned < len(run.words) and ASSIGNMENT.match(run.words[run.assigned]):
            run.assigned += 1
        at = len(run.words) if run.value else program_at(run.words, run.assigned)
        command = Command(
            tuple(run.words), at, self._shell, run.passes, tuple(dict.fromkeys(run.stdin))
        )
        program = command.program
        if program == "ssh":
            command = replace(command, reads=self._texts(run))
        texts: tuple[str, ...] = ()
        if not run.value and self._depth <= _MAX_DEPTH and self._whole.left > 0:
            shell, texts, alone = self._runs(run, command)
        if texts:
            self._reader.plain = False
            stdin, whole = self._texts(run), self._whole
            these = (shell, texts, stdin, len(whole.files))
            for text in () if these in whole.read else texts:
                script = (shell, text, stdin, len(whole.files))
                if script in whole.read:
                    continue
                if whole.left <= 0:
                    alone = False
                    break
                whole.read.add(script)
                whole.left -= len(text) + _EACH
                line = _read(text, shell, self._depth + 1, stdin, whole)
                self._add_line(line)
                # `iex $script` runs what the line does not say.
                alone = alone and bool(line.commands)
            whole.read.add(these)
        if run.words and not (texts and alone):
            self._commands.append(command)
        self._keep(run, command)

    def _add_line(self, line: CommandLine) -> None:
        reader = self._reader
        self._commands += line.commands
        reader.outputs += line.outputs
        reader.inputs += line.inputs
        reader.comments += line.comments
        reader.closed = reader.closed and line.closed

    def _keep(self, run: Run, command: Command) -> None:
        """What it leaves in a file, for a shell that is given it later."""
        keeps = command.program in _KEEPS
        if not run.files and not keeps:
            return
        said = run.says() or self._texts(run) or (command.given if keeps else ())
        for name in (*run.files, *(command.given if keeps else ())):
            _put(self._whole.files.setdefault(_file(name), []), said)

    def _texts(self, run: Run) -> tuple[str, ...]:
        """What it reads, as far as the line says it."""
        if run.stdin:
            return tuple(dict.fromkeys(run.stdin))
        if run.reads is not None:
            return self._file_texts(run.reads)
        if run.feed is None:
            return self._stdin
        runs, first, last = run.feed
        at, said = self._said.get((id(runs), first), (first, []))
        for each in runs[at:last]:
            _put(said, each.says() or each.stdin)
        self._said[id(runs), first] = max(at, last), said
        return tuple(said)

    def _file_texts(self, name: str) -> tuple[str, ...]:
        return tuple(self._whole.files.get(_file(name), ()))

    def _runs(self, run: Run, command: Command) -> tuple[str, tuple[str, ...], bool]:
        """What a command runs of what the line gives it: the shell that reads
        it, the texts, and whether that is all the command does."""
        program, given = command.program, list(command.given)
        if not program:  # `sudo -i <<EOF`
            return "sh", self._texts(run), False
        if program in _FAMILY:
            shell = _FAMILY[program]
            script, file = _script(program, given, "" if command.at else run.rest)
            if script is not None:
                return shell, (script,), True
            texts = self._file_texts(file) if file else self._texts(run)
            return shell, _as_read(shell, texts), True
        if program == "eval" and self._family == "sh":
            return "sh", (" ".join(given[1:] if given[:1] == ["--"] else given),), True
        if program in ("iex", "invoke-expression"):
            script = " ".join(word for word in given if not re.fullmatch(r"-c\w*", word, re.I))
            return "powershell", (script,) if script else self._texts(run), True
        if program in ("source", ".") and given:
            stdin = given[0] == "/dev/stdin"
            return "sh", self._texts(run) if stdin else self._file_texts(given[0]), True
        if program == "trap" and given and not given[0].startswith("-"):
            return "sh", (given[0],), True
        if program.startswith("$"):  # `while read -r line; do $line; done <<EOF`
            return self._family, self._texts(run) if run.stdin or run.feed else (), False
        if known := self._file_texts(command.words[command.at]):
            shell = _BY_NAME.get(program[-4:], "sh")
            return shell, _as_read(shell, known), True
        if after := _SCRIPT_AFTER.get(program):
            scripts = tuple(
                word.rpartition("=!")[2]  # git's `alias.x=!...`
                for before, word in zip(("", *given), given, strict=False)
                if " " in word and after.fullmatch(before)
            )
            if scripts:
                return "sh", scripts, False
        if program in _READ_COMMANDS:
            return "sh", self._texts(run), False
        if program == "forfiles" and "/c" in given[:-1]:
            return "cmd", (given[given.index("/c") + 1],), True
        if not _RUN_NO_SHELL.fullmatch(program):
            # `find . -exec bash -c "..." \;`, `schtasks /tr "cmd /c ..."`
            names = [program_name(word.partition(" ")[0]) for word in given]
            for index in [at for at, name in enumerate(names) if name in _FAMILY][:3]:
                if " " in given[index]:
                    return NO_SHELL, (given[index],), False
                rest = given[index + 1 :]
                if program in _JOIN_WORDS:
                    listed = (at for at, word in enumerate(given) if _LISTED.fullmatch(word))
                    rest = c_words(" ".join(given[next(listed, index) + 1 :]), names[index])
                script, _ = _script(names[index], rest, "")
                if script is not None:
                    return _FAMILY[names[index]], (script,), False
        return "", (), False


def _file(name: str) -> str:
    return re.split(r"[\\/]", name)[-1]


def _put(texts: list[str], said: Iterable[str]) -> None:
    """More texts of the same file. The first ones of many are one."""
    texts[:] = dict.fromkeys((*texts, *said))
    if len(texts) > _APART:
        texts[: 1 - _APART] = ["\n".join(texts[: 1 - _APART])]


@lru_cache(maxsize=32)
def _as_read(shell: str, texts: tuple[str, ...]) -> tuple[str, ...]:
    """The commands of a file, as its shell reads them: cmd, line by line."""
    if shell != "cmd":
        return texts
    lines = (line for text in texts for line in re.sub(r"\^\r?\n", "", text).splitlines())
    return tuple(line for line in dict.fromkeys(lines) if not _NO_COMMAND.match(line))


def _script(program: str, given: list[str], rest: str) -> tuple[str | None, str | None]:
    """The script a shell is given in its words, or the name of its file:
    neither when it reads what it is to run. `rest`: how cmd gives them."""
    family = _FAMILY[program]
    if family == "powershell":
        return _powershell_script(program, given)
    if family == "cmd":
        text = rest or subprocess.list2cmdline(given)
        runs = _CMD_RUNS.search(text)
        if runs is None:
            return None, None
        text = text[runs.end() :].strip()
        if text.startswith('"'):  # it takes off the first quote and the last
            text = text[1:]
            last = text.rfind('"')
            text = text[:last] + text[last + 1 :] if last >= 0 else text
        return text, None
    at, asked, reads = sh_operand(given)
    name = given[at] if at < len(given) else ""
    if asked:
        return name, None
    return None, None if reads or name == "/dev/stdin" else name


def sh_operand(given: list[str]) -> tuple[int, bool, bool]:
    """Where the first word that is no option of a POSIX shell is, whether `-c`
    makes it the script, and whether `-s` makes it read one."""
    asked = reads = False
    at = 0
    while at < len(given) and given[at][:1] in ("-", "+"):
        option = given[at]
        at += 1
        if option in ("-", "--"):
            break
        if option.startswith("--"):
            at += option in ("--rcfile", "--init-file")
            continue
        asked = asked or (option[0] == "-" and "c" in option)
        reads = reads or "s" in option
        at += len(re.findall("[oO]", option))  # `-o pipefail`
    return at, asked, reads


def _powershell_script(program: str, given: list[str]) -> tuple[str | None, str | None]:
    at = 0
    while at < len(given):
        option = re.fullmatch(r"(?:--?|[/\u2013\u2014\u2015])(\w+)", given[at])
        if option is None:
            # `powershell "Get-Item x"` is the same without the option.
            return (" ".join(given[at:]), None) if program == "powershell" else (None, given[at])
        name, rest = option[1].lower(), given[at + 1 :]
        value = "".join(rest[:1])
        if "command".startswith(name):
            return (None, None) if value in ("", "-") else (" ".join(rest), None)
        if name in ("cwa", "commandwithargs"):
            return value, None
        if name == "ec" or "encodedcommand".startswith(name):
            try:
                return base64.b64decode(value).decode("utf-16-le"), None
            except ValueError:
                return None, value
        if "file".startswith(name):
            return None, None if value == "-" else value
        at += 1 + (name != "i" and f" {name}" in _POWERSHELL_VALUES)
    return None, None
