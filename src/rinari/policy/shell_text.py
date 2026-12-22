"""How a POSIX shell, PowerShell and cmd read a line, each its own way.

`command_line.py` says what this is for. A reader goes once over the text and
leaves a `Run` for each command in it, in the order they start: its words as
its program gets them, what it reads as far as the text says it, and whether
what it prints goes on. What each shell does was checked against the real ones
(bash 5.2, dash 0.5, PowerShell 5.1 and 7, Windows 11's cmd).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

#: Stands for what another command gives.
ELSEWHERE = "$(...)"
# Places inside places. A line with more is taken for one that never closes.
_MAX_NESTED = 40
#: Names that a command writes to without writing any file.
NOT_A_FILE = re.compile(r"/dev/(?:null|stdout|stderr|tty|fd/\d+)|nul:?|\\\\\.\\nul", re.IGNORECASE)
#: What the `sh` of many systems, dash, reads in another way than bash.
ONLY_BASH = re.compile(r"\$['\[]|\$\{[^}]*'|(?:^|[\s;&|(!])\[\[\s|(?<!\$)\(\(")

# What may come before a program: the letters of its options that take a value,
# and its long options that do.
_PREFIXES = {
    "sudo": (
        "CDghpRrTtUu",
        "chdir chroot close-from command-timeout group host other-user prompt user",
    ),
    "doas": ("Cu", ""),
    "gsudo": ("iu", "integrity loglevel user"),
    "env": ("Cu", "chdir unset"),
    "nohup": ("", ""),
    "time": ("fo", "format output"),
    "timeout": ("ks", "kill-after signal"),
    "nice": ("n", "adjustment"),
    "ionice": ("cnPpu", "class classdata"),
    "stdbuf": ("eio", "error input output"),
    "setsid": ("", ""),
    "exec": ("a", ""),
    "command": ("", ""),
    "builtin": ("", ""),
    "coproc": ("", ""),
    "busybox": ("", ""),
    "winpty": ("", ""),
    "sshpass": ("Pdfp", ""),
    "wsl": ("du", "cd distribution shell-type user"),
    "xargs": ("EILPadns", "arg-file delimiter max-args max-chars max-lines max-procs replace"),
}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_WORD = re.compile(r"(?:\"[^\"]*\"|'[^']*'|\S)+")
_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")


def program_name(token: str) -> str:
    """`C:\\tools\\RG.exe` → `rg`."""
    name = re.split(r"[\\/]", token)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def words(text: str) -> list[str]:
    """The words of a text, without their quotes, whatever reads it."""
    return [
        _QUOTED.sub(lambda quoted: quoted[1] if quoted[1] is not None else quoted[2], word)
        for word in _WORD.findall(text)
    ]


def program_at(given: list[str], at: int = 0) -> int:
    """Where the program is: after `sudo -u web`, `timeout 30`, `env A=1`..."""
    while at < len(given):
        name = program_name(given[at])
        if name not in _PREFIXES:
            break
        letters, options = _PREFIXES[name]
        if name == "command" and given[at + 1 : at + 2] in (["-v"], ["-V"]):
            break  # it only tells where one is
        at += 1
        while at < len(given) and given[at].startswith("-") and given[at] != "-":
            option = given[at]
            at += 1
            if option == "--":
                break
            if name == "env" and (split := re.match(r"-[0iv]*S|--split-string=?", option)):
                # `env -S "rm -rf x"`: the words to run, in one.
                apart = split.end() == len(option)
                text = "".join(given[at : at + 1]) if apart else option[split.end() :]
                at -= 1
                given[at : at + 1 + apart] = words(text)
            elif option.startswith("--"):
                at += option[2:] in options.split()
            elif letters and (value := re.search(f"[{letters}]", option[1:])):
                at += value.end() == len(option) - 1  # `-u web`, not `-uweb`
        at += name == "timeout"  # how long
        while name in ("env", "sudo") and at < len(given) and ASSIGNMENT.match(given[at]):
            at += 1
    return min(at, len(given))


# The runs whose output a run reads: those of a list, from one to another.
Feed = tuple[list["Run"], int, int] | None


class ListItem(str):
    """A word that goes on with the list before it: `b` in `Copy-Item a, b c`."""

    __slots__ = ()


class Run:
    """A command while its line is read, or a group of them: `(a; b) > c`."""

    __slots__ = (
        "again",
        "assigned",
        "feed",
        "files",
        "first",
        "passes",
        "reads",
        "rest",
        "stdin",
        "value",
        "words",
    )

    def __init__(self, feed: Feed = None, words: Sequence[str] = ()) -> None:
        self.words = list(words)
        self.assigned = 0  # how many of its first words are `A=1`
        self.value = False  # texts and no command, in PowerShell
        self.first: int | None = None  # where it is; for a group, its first run
        self.feed = feed
        self.stdin: list[str] = []  # the texts it reads, as with `<<EOF`
        self.reads: str | None = None  # the file it reads, as with `< file`
        self.files: list[str] = []  # those its output goes to
        self.passes = False  # its output goes to one, a pipe or a command
        self.rest = ""  # what follows its program, as cmd gives it
        self.again = ""  # its text, as one more cmd would read it

    def says(self) -> list[str]:
        """What it prints, when the line says it."""
        if self.value:
            return list(dict.fromkeys(("\n".join(self.words), "".join(self.words))))
        given = self.words[program_at(self.words, self.assigned) :]
        name = program_name(given[0]) if given else ""
        if name == "echo" and self.rest and len(given) == len(self.words):
            return [self.rest]
        if name in ("echo", "write-output", "write"):
            said = given[1:]
            while said and re.fullmatch(r"-[neE]+", said[0]):
                said = said[1:]
            return [(" " if name == "echo" else "\n").join(said).replace("\\n", "\n")]
        if name == "printf" and len(given) > 1:
            return [_printed(given[2:] if given[1] == "--" else given[1:])]
        return self.stdin if name in ("cat", "tee") else []


def _printed(given: list[str]) -> str:
    """What `printf` makes of a pattern and its values."""
    values = given[1:]
    said = []
    while given:
        left = iter(values)
        said.append(re.sub(r"%[-\d.]*[a-zA-Z]", lambda _, left=left: next(left, ""), given[0]))
        rest = list(left)
        if not rest or len(rest) == len(values):
            break
        values = rest  # the pattern again, for the values left
    return "".join(said).replace("\\n", "\n")


_C_PIECE = re.compile(r"(\\*)\"|[ \t]+|\\+|[^\\\" \t]+")
_MSYS_SHELL = frozenset({"bash", "sh", "dash", "zsh", "ksh"})
#: Others of Git's own on Windows; it has a `find` and a `sort` of its own too.
MSYS_TOOLS = frozenset(
    {"cp", "dd", "file", "find", "install", "ln", "mv", "rm", "shred", "sort", "tee", "touch"}
)
_MSYS_WORD = re.compile(r"(?:\"(?:[^\"\\]|\\[\s\S])*\"?|'[^']*'?|[^\s\"'])+")
_MSYS_QUOTED = re.compile(r"\"((?:[^\"\\]|\\[\s\S])*)\"?|'([^']*)'?")


def c_words(text: str, program: str = "") -> list[str]:
    """The words that a program makes of its command line on Windows."""
    name = program_name(program)
    if name in _MSYS_SHELL:
        return _msys_words(text)
    if name in MSYS_TOOLS and re.search("['{]", text):
        found = [each for word in _msys_words(text) for each in _in_braces(word)]
        return found + c_words(text) if name in ("find", "sort") else found
    found = []
    word: list[str] | None = None
    quoted = False
    for piece in _C_PIECE.finditer(text):
        said = piece.group()
        if said[0] in " \t" and not quoted:
            if word is not None:
                found.append("".join(word))
            word = None
            continue
        word = [] if word is None else word
        if piece[1] is None:
            word.append(said)
            continue
        word.append("\\" * (len(piece[1]) // 2))
        if len(piece[1]) % 2:
            word.append('"')
        else:
            quoted = not quoted
    return found if word is None else [*found, "".join(word)]


def _msys_words(text: str) -> list[str]:
    """The same for Git's own bash and its programs: `'...'` is a quote too."""

    def said(quoted: re.Match[str]) -> str:
        return quoted[2] if quoted[1] is None else re.sub(r"\\([\"\\])", r"\1", quoted[1])

    return [_MSYS_QUOTED.sub(said, word) for word in _MSYS_WORD.findall(text)]


def _in_braces(word: str) -> list[str]:
    """`x{a,b}`, which is `xa` and `xb`."""
    found: list[str] = []
    left = [word]
    while left and len(found) < 100:
        word = left.pop(0)
        if braces := _BRACES.search(word):
            before, after = word[: braces.start()], word[braces.end() :]
            left[:0] = [before + each + after for each in braces[0][1:-1].split(",")]
        else:
            found.append(word)
    return found + left


class Reader:
    """A line, as one shell reads it. Alone, it only holds what was read."""

    def __init__(self, text: str, nested: int = 0) -> None:
        self.text = text
        self.at = 0
        self.nested = nested
        self.runs: list[Run] = []
        self.outputs: list[str] = []  # the files its redirections write
        self.inputs: list[str] = []  # and those they read
        self.comments: list[str] = []  # and any other text it leaves alone
        self.pipes: list[str] = []  # the texts of `<(echo ...)`
        self.sinks: list[tuple[list[Run], Run]] = []  # `a > >(b)`: b, a
        self.closed = True  # every quote and bracket closes
        self.plain = True  # simple commands: no substitution, block or shell
        self.refused = False  # this shell runs nothing of such a line

    def read(self) -> Reader:
        self._line()
        return self

    def _line(self) -> None:
        raise NotImplementedError

    def end(self, run: Run, passes: bool = False) -> None:
        """A command ends here."""
        if run.first is None:
            if not run.words:
                return
            run.first = len(self.runs)
            self.runs.append(run)
        if passes:
            for each in self.runs[run.first :]:
                each.passes = True

    def write(self, name: str, runs: Sequence[Run] = ()) -> None:
        """A redirection to a file, of the output of `runs`."""
        if name and not NOT_A_FILE.fullmatch(name):
            self.outputs.append(name)
            for each in runs:
                each.files.append(name)
                each.passes = True

    def _enter(self) -> bool:
        """Whether there is room for one place more inside this one."""
        if self.nested >= _MAX_NESTED:
            self.closed = False
            return False
        self.nested += 1
        return True

    def _inside(self, text: str) -> Reader | None:
        """A reader for a text that is in this one."""
        if self.nested >= _MAX_NESTED:
            self.closed = False
            return None
        return type(self)(text, self.nested + 1)

    def _take(self, inner: Reader) -> str:
        """What was read there happens here."""
        first = len(self.runs)
        for kind in ("runs", "outputs", "inputs", "comments", "pipes", "sinks"):
            getattr(self, kind).extend(getattr(inner, kind))
        self.closed = self.closed and inner.closed
        self.plain = self.plain and inner.plain
        self.refused = self.refused or inner.refused
        return self._given(first)

    def _given(self, first: int) -> str:
        """What the runs from `first` on print, as text of another command."""
        runs = self.runs[first:]
        self.plain = False
        for each in runs:
            each.passes = True
        said = runs[0].says() if len(runs) == 1 and not runs[0].files else []
        return said[0].rstrip("\n") if said else ELSEWHERE


# -- bash, sh, zsh... --------------------------------------------------------

_BLANK = re.compile(r"(?:[ \t]|\\\n)+")
_ORDINARY = re.compile(r"[\w./:,+~=@%^\-]+")
_SEPARATOR = re.compile(r";;&?|;&|&&|\|\||\|&|[;&|\n]")
_REDIRECT = re.compile(
    r"(?P<stream>\d+|\{\w+\})?(?P<how><<<|<<-?|<>|<&|<|>>|>\||>&|>)|(?P<both>&>>?)"
)
_ASSIGNED = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=")
_BRACES = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
_FUNCTION = re.compile(r"\([ \t\n]*\)")
_TAG = re.compile(
    r"(?:\\[\s\S]|\$'(?:[^'\\]|\\[\s\S])*'|'[^']*'|\"[^\"]*\"|\$(?!')|[^\s;&|<>()'\"\\$])+"
)
_TAG_QUOTES = re.compile(r"\$'((?:[^'\\]|\\[\s\S])*)'|'([^']*)'|\$?\"([^\"]*)\"|\\([\s\S])")
# An operator in two lines, as `<\` and then `<`: this takes it for two.
_IN_TWO_LINES = re.compile(
    r"<\\\n[<>&(]|>\\\n[>|&(]|&\\\n[&>]|\|\\\n[|&]|;\\\n[;&]|\$\\\n[\w({\[\"']"
)
_PARENTHESES = re.compile(r"\\[\s\S]|'[^']*'|\"(?:[^\"\\]|\\[\s\S])*\"|[()]")
_BACKTICKS = re.compile(r"`((?:[^`\\]|\\[\s\S])*)`")
_ANSI_QUOTE = re.compile(r"((?:[^'\\]|\\[\s\S])*)'")
_ANSI_ESCAPE = re.compile(
    r"\\(?:x([\da-fA-F]{1,2})|u([\da-fA-F]{1,4})|U([\da-fA-F]{1,8})|([0-7]{1,3})|([\s\S]))"
)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_IN_QUOTES = re.compile(r"[^\"\\$`]+")
_TEST_ENDS = re.compile(r"\]\](?=[\s;&|)]|$)")
# What opens a compound command, and what closes it.
_OPENS = {
    "{": "}",
    "if": "fi",
    "while": "done",
    "until": "done",
    "for": "done",
    "select": "done",
    "case": "esac",
}
_CLOSES = frozenset(_OPENS.values())
_BETWEEN = frozenset({"then", "else", "elif", "do", "!"})


class _Text:
    """A word being read. `bare` has `_` where it was quoted or given."""

    __slots__ = ("bare", "said")

    def __init__(self) -> None:
        self.said: list[str] = []
        self.bare: list[str] = []

    def add(self, text: str, bare: bool = False) -> None:
        self.said.append(text)
        self.bare.append(text if bare else "_")


class _Posix(Reader):
    bash = True

    def __init__(self, text: str, nested: int = 0) -> None:
        super().__init__(text.replace("\r", ""), nested)
        # Git's bash does not see a `\r`; any other ends the line there.
        self.closed = "\\\r" not in text and _IN_TWO_LINES.search(self.text) is None
        # The `<<EOF` whose text is still to come: the tag, whether it has
        # quotes, whether it is `<<-`, and what reads it.
        self._waiting: list[tuple[str, bool, bool, list[Run]]] = []
        self._places = 0  # the `$(...)` that are open
        self._never_close: set[tuple[str, bool, bool]] = set()
        self._closings: dict[int, int] = {}

    def _line(self) -> None:
        self._commands()

    def _commands(self, closes: str = "", feed: Feed = None) -> None:
        """Commands, up to what closes their place."""
        text = self.text
        # Compound commands that are open: what closes each, its first run,
        # what it reads, and the first run of the pipe it is in.
        opened: list[tuple[str, int, Feed, int]] = []
        first = len(self.runs)  # of the pipe being read
        run = Run(feed)
        patterns = False  # those of `case x in`, up to their `)`
        while self.at < len(text):
            char = text[self.at]
            if blank := _BLANK.match(text, self.at):
                self.at = blank.end()
                continue
            if char == "#":
                self._comment()
                continue
            redirect = _REDIRECT.match(text, self.at)
            if redirect and not (redirect[0] in "<>" and text.startswith("(", redirect.end())):
                self.at = redirect.end()
                self._redirect(run, redirect)
                continue
            if separator := _SEPARATOR.match(text, self.at):
                self.at = separator.end()
                line, piped = separator[0] == "\n", separator[0] in ("|", "|&")
                if not patterns and (run.words or run.first is not None or not line):
                    self.end(run, passes=piped)
                    if not piped:
                        first = len(self.runs)
                    run = Run(
                        (self.runs, first, len(self.runs))
                        if piped
                        else opened[-1][2]
                        if opened
                        else feed
                    )
                if line:
                    self._documents()
                elif separator[0][0] == ";" and len(separator[0]) > 1:
                    patterns = bool(opened) and opened[-1][0] == "esac"
                    run.words = ["case"] if patterns else []
                continue
            if char == ")":
                self.at += 1
                self.end(run)
                if not patterns and closes == ")":
                    self.closed = self.closed and not opened
                    return
                self.closed = self.closed and patterns
                patterns, first = False, len(self.runs)
                run = Run(opened[-1][2] if opened else feed)
                continue
            if char == "(":
                self.plain = False
                if patterns:
                    self.at += 1
                elif run.words and (empty := _FUNCTION.match(text, self.at)):
                    self.at = empty.end()  # `name() { ...`
                    run.words.clear()
                elif (
                    self.bash
                    and run.words in ([], ["for"])
                    and text.startswith("((", self.at)
                    and (end := self._arithmetic(self.at + 2))
                ):
                    self._expanded(text[self.at + 2 : end - 2])
                    self.at = end
                else:
                    self.at += 1
                    if run.words or run.first is not None:
                        self.closed = False
                        self.end(run)
                        run = Run(run.feed)
                    run.first = len(self.runs)
                    if self._enter():
                        self._commands(")", run.feed)
                        self.nested -= 1
                continue
            bare = self._word(run)
            word = run.words[-1] if run.words else ""
            if patterns:
                if not (bare and run.words == ["case", "esac"]):
                    continue
                patterns = False
                run.words = [word]
            if not bare or not run.words:
                pass
            elif run.words[0] == "case" and len(run.words) == 3 and word == "in":
                patterns, self.plain = True, False
                continue
            elif word == "{" and run.words[0] in ("function", "coproc") and len(run.words) < 4:
                run.words = [word]
            if bare and run.words == [word]:
                if word == "time" and not re.compile(r"[ \t]+-(?!p\s)").match(text, self.at):
                    timed = re.compile(r"[ \t]+-p(?=\s)").match(text, self.at)
                    self.at = timed.end() if timed else self.at
                    self.plain = False
                    run.words.clear()
                    continue
                if word == "[[" and self.bash:
                    self._test(run)
                    continue
                if word in _OPENS or word in _BETWEEN:
                    self.plain = False
                    if run.first is not None:  # `{ a; } then`
                        run = Run(opened[-1][2] if opened else feed, [word])
                    if word in _OPENS:
                        opened.append((_OPENS[word], len(self.runs), run.feed, first))
                    if word not in ("for", "select", "case"):
                        run.words.clear()
                    continue
                if word in _CLOSES:
                    if opened and opened[-1][0] == word:
                        _, begins, fed, first = opened.pop()
                        run = Run(fed)
                        run.first = begins
                        continue
                    if word == closes:
                        return
                    self.closed = False
                    run.words.clear()
                    continue
            if run.first is not None:  # `(a) b`
                self.closed = False
                self.end(run)
                run = Run(feed, run.words)
        self.end(run)
        self.closed = self.closed and not (closes or opened)

    def _comment(self) -> None:
        end = self.text.find("\n", self.at)
        end = len(self.text) if end < 0 else end
        self.comments.append(self.text[self.at : end])
        self.at = end

    def _place(self, closes: str) -> int:
        """Commands in a place of their own, as `$(...)`: where they begin."""
        first, line = len(self.runs), self._waiting
        self._waiting = []
        if self._enter():
            self._places += 1
            self._commands(closes)
            self._places -= 1
            self.nested -= 1
        # A `<<EOF` in it has its text there. bash complains when it does not,
        # and looks for it after the line.
        self.closed = self.closed and not self._waiting
        self._waiting += line
        return first

    def _redirect(self, run: Run, redirect: re.Match[str]) -> None:
        text, how = self.text, redirect["how"] or ">"
        runs = [run] if run.first is None else self.runs[run.first :]
        if blank := _BLANK.match(text, self.at):
            self.at = blank.end()
        if how in ("<<", "<<-"):
            if tag := _TAG.match(text, self.at):
                self.at = tag.end()
                written = tag[0].replace("\\\n", "")
                said = _TAG_QUOTES.sub(_unquoted, written)
                self._waiting.append((said, said != written, how == "<<-", runs))
            return
        if how in (">", ">>", ">|") and text.startswith(">(", self.at):
            self.at += 2
            for each in runs:
                self._process(">", each)
            return
        start, target = self.at, Run()
        self._word(target)
        name = " ".join(target.words)
        if how == "<<<":
            for each in runs:
                each.stdin.append(name)
        elif how[0] == "<":
            for each in runs:
                each.reads = name
            if how != "<&":
                self.inputs.append(name)
            if how == "<>":
                self.write(name)
        elif (
            not (how == ">&" and re.fullmatch(r"\d*-?", name)) and text[start : self.at] != "$null"
        ):
            self.write(name, runs if redirect["stream"] in (None, "1") else ())

    def _documents(self) -> None:
        """The texts of `<<EOF` begin after the line that asks for them."""
        waiting, self._waiting = self._waiting, []
        for tag, quoted, tabs, runs in waiting:
            end = self._document_end(tag, quoted, tabs)
            if end is None:
                self.closed = False
                break  # those lines are read as commands
            body = self.text[self.at : end.start()]
            self.at = end.end()
            if self.text.startswith("\n", self.at):
                self.at += 1
            if tabs:
                body = re.sub(r"^\t+", "", body, flags=re.MULTILINE)
            said = body if quoted else self._expanded(body)
            for each in runs:
                each.stdin.append(said)

    def _document_end(self, tag: str, quoted: bool, tabs: bool) -> re.Match[str] | None:
        """The line that closes it: just its tag. When there is none, one that
        only this takes for it: what follows is looked at as commands."""
        if (tag, quoted, tabs) in self._never_close:
            return None
        # A `\` at the end of a line joins the next one to it.
        joins = not quoted and "\\\n" in self.text
        if joins and len(tag) > 200:
            return None  # no one writes one so long, and it is slow to look for
        joined = r"(?:\\\n)*" if joins else ""
        tag_ = joined.join(map(re.escape, tag)) + joined
        exact = rf"^\t*{tag_}" if tabs else rf"^{tag_}"
        exact += r"(?=\)|$)" if self._places else "$"  # `EOF)` closes both
        for line in (exact, rf"^[ \t]*{tag_}[ \t]*(?=\)|$)"):
            for end in re.compile(line, re.MULTILINE).finditer(self.text, self.at):
                if not joins or self._begins(end.start(), "\t" if tabs else ""):
                    self.closed = self.closed and line is exact
                    return end
        self._never_close.add((tag, quoted, tabs))
        return None

    def _begins(self, at: int, blank: str) -> bool:
        """Whether a line of a document begins there: those before it that go
        on in it, if any, are empty."""
        while at > self.at:
            start = self.text.rfind("\n", self.at, at - 1) + 1 or self.at
            before = self.text[start : at - 1]
            if (len(before) - len(before.rstrip("\\"))) % 2 == 0:
                return True
            if before.lstrip(blank) != "\\":
                return False
            at = start
        return True

    def _word(self, run: Run) -> bool:
        """The word that begins here. Whether it is as it is written."""
        text, start, word = self.text, self.at, _Text()
        while self.at < len(text):
            if ordinary := _ORDINARY.match(text, self.at):
                word.add(ordinary[0], bare=True)
                self.at = ordinary.end()
                continue
            char = text[self.at]
            if char in " \t\n;&|)":
                break
            if char in "<>":
                if not text.startswith("(", self.at + 1):
                    break
                self.at += 2
                word.add(self._process(char, run))
            elif char == "(":
                before = "".join(word.bare)
                if _ASSIGNED.fullmatch(before) and self._enter():
                    word.add(self._array())
                    self.nested -= 1
                elif before[-1:] in tuple("?*+@!") and (before != "!" or run.words):
                    end = self._closing(self.at + 1)  # `!(a|b)`, names of files
                    if not end:
                        break
                    word.add(self._expanded(text[self.at : end]))
                    self.at = end
                else:
                    break
            elif char == "'":
                end = text.find("'", self.at + 1)
                self.closed = self.closed and end >= 0
                end = len(text) if end < 0 else end
                word.add(text[self.at + 1 : end])
                self.at = end + 1
            elif char == '"':
                self.at += 1
                self._double(word)
            elif char == "`":
                word.add(self._backticks())
            elif char == "$":
                self._dollar(word)
            elif char == "\\":
                if not text.startswith("\n", self.at + 1):
                    word.add(text[self.at + 1 : self.at + 2] or "\\")
                self.at += 2
            else:
                self.at += 1
                word.add(char, bare=True)
        said, bare = "".join(word.said), "".join(word.bare)
        if _BRACES.search(bare):
            self.plain = False  # it is more than one word
        if run.assigned == len(run.words) and _ASSIGNED.match(bare):
            run.assigned += 1
        if bare == "_" and (text[start] == "`" or text.startswith("$(", start)):
            run.words += said.split()  # what a command gives without quotes
        else:
            run.words.append(said)
        return said == bare

    def _double(self, word: _Text, closes: str = '"') -> None:
        """What is in `"..."`, or in a text where only substitutions run."""
        text = self.text
        while self.at < len(text):
            if plain := _IN_QUOTES.match(text, self.at):
                word.add(plain[0])
                self.at = plain.end()
                continue
            char = text[self.at]
            if char == closes:
                self.at += 1
                word.add("")
                return
            if char == "\\":
                after = text[self.at + 1 : self.at + 2]
                self.at += 2
                if after != "\n":
                    word.add(after if after and after in f"$`\\{closes}" else char + after)
            elif char == "$":
                self._dollar(word, quoted=True)
            elif char == "`":
                word.add(self._backticks(quoted=bool(closes)))
            else:
                self.at += 1
                word.add(char)
        self.closed = self.closed and not closes

    def _expanded(self, text: str) -> str:
        """A text that is no command, once its substitutions have run."""
        if not re.search(r"[$`\\]", text):
            return text
        inner = self._inside(text)
        if not isinstance(inner, _Posix):
            return text
        word = _Text()
        inner._double(word, closes="")
        if inner.runs:
            self._take(inner)
        self.closed = self.closed and inner.closed
        return "".join(word.said)

    def _backticks(self, quoted: bool = False) -> str:
        found = _BACKTICKS.match(self.text, self.at)
        if found is None:
            self.closed = False
            self.at += 1
            return "`"
        self.at = found.end()
        escaped = r"\\([`\\$\"])" if quoted else r"\\([`\\$])"
        inner = self._inside(re.sub(escaped, r"\1", found[1]))
        return ELSEWHERE if inner is None else self._take(inner.read())

    def _dollar(self, word: _Text, quoted: bool = False) -> None:
        """`$(...)`, `${...}`, `$((...))`, `$'...'`, `$name`..."""
        text, start = self.text, self.at
        after = text[start + 1 : start + 2]
        self.at += 2
        if after == "'" and not quoted and self.bash:
            found = _ANSI_QUOTE.match(text, self.at)
            self.closed = self.closed and found is not None
            said = found[1] if found else text[self.at :]
            self.at = found.end() if found else len(text)
            word.add(_ANSI_ESCAPE.sub(_ansi, said))
        elif after == '"' and not quoted:
            self._double(word)
        elif (
            after == "("
            and text.startswith("(", self.at)
            and (end := self._arithmetic(self.at + 1))
        ):
            self._expanded(text[self.at + 1 : end - 2])
            self.at = end
            word.add(text[start:end])
        elif after == "(" or (after == "{" and re.match(r"[\s|]", text[self.at : self.at + 1])):
            word.add(self._given(self._place(")" if after == "(" else "}")))
        elif after == "{" or (after == "[" and self.bash):
            if self._enter():
                self._parameter("}" if after == "{" else "]", quoted)
                self.nested -= 1
            word.add(text[start : self.at])
        else:
            self.at = start + 1
            word.add("$")

    def _parameter(self, closes: str, quoted: bool) -> None:
        """`${name#...}`, where quotes count even inside `"..."`; `$[...]`."""
        text, unused, depth = self.text, _Text(), 0
        while self.at < len(text):
            char = text[self.at]
            if char == closes and not depth:
                self.at += 1
                return
            if char == "'" and (self.bash or not quoted):
                end = text.find("'", self.at + 1)
                if end < 0:
                    break
                # No `}` ends it there, but `$(...)` runs: `"${x:-'$(a)'}"`.
                self._expanded(text[self.at + 1 : end])
                self.at = end + 1
            elif char == '"':
                self.at += 1
                self._double(unused)
            elif char == "`":
                self._backticks()
            elif char == "$":
                self._dollar(unused)
            elif char in "<>" and not quoted and text.startswith("(", self.at + 1):
                self.at += 2
                self._process(char, Run())
            else:
                if closes == "]":
                    depth += (char == "[") - (char == "]")
                self.at += 1 + (char == "\\")
        self.closed = False

    def _closing(self, at: int) -> int:
        """Where what the `(` before `at` opened closes, or 0."""
        if at not in self._closings:
            opened = [at]
            for found in _PARENTHESES.finditer(self.text, at):
                if found[0] == "(":
                    opened.append(found.end())
                elif found[0] == ")":
                    self._closings[opened.pop()] = found.end()
                    if not opened:
                        break
            self._closings.update(dict.fromkeys(opened, 0))
        return self._closings[at]

    def _arithmetic(self, at: int) -> int:
        """Where the `((` before `at` closes. It is two groups without `))`."""
        end = self._closing(at)
        return end + 1 if end and self.text.startswith(")", end) else 0

    def _process(self, kind: str, run: Run) -> str:
        """`<(...)`, `>(...)`: a file that is what other commands do."""
        first = self._place(")")
        if kind == ">":
            self.plain = False
            self.sinks.append((self.runs[first:], run))
            return ELSEWHERE
        said = self._given(first)
        if said != ELSEWHERE:
            self.pipes.append(said)
        return said

    def _array(self) -> str:
        """`name=(a b)`: words that no command gets."""
        text, items = self.text, Run()
        self.at += 1
        while self.at < len(text):
            char = text[self.at]
            if char.isspace():
                self.at += 1
            elif char == "#":
                self._comment()
            elif char == ")":
                self.at += 1
                return f"({' '.join(items.words)})"
            elif char in "(;&|" or (char in "<>" and not text.startswith("(", self.at + 1)):
                self.closed = False
                self.at += 1
            else:
                self._word(items)
        self.closed = False
        return f"({' '.join(items.words)}"

    def _test(self, run: Run) -> None:
        """`[[ a < b ]]`: nothing in it is a redirection or a group."""
        text = self.text
        self.plain = False
        while self.at < len(text):
            char = text[self.at]
            if end := _TEST_ENDS.match(text, self.at):
                self.at = end.end()
                return
            if char == "#":
                self._comment()
            elif re.compile(r"[\s()&|;]|[<>](?!\()").match(text, self.at):
                self.at += 1
            else:
                self._word(run)
        self.closed = False


class _Dash(_Posix):
    bash = False


def _unquoted(quoted: re.Match[str]) -> str:
    """What is in quotes in the tag of a `<<'EOF'`."""
    if quoted[1] is not None:
        return _ANSI_ESCAPE.sub(_ansi, quoted[1])
    return quoted[2] or quoted[3] or quoted[4] or ""


def _ansi(found: re.Match[str]) -> str:
    """One escape of `$'...'`."""
    code = found[1] or found[2] or found[3]
    if code or found[4]:
        number = int(code, 16) if code else int(found[4], 8)
        return chr(number) if number < 0x110000 else ""
    return _ESCAPES.get(found[5], found[5] if found[5] in "\\'\"?" else f"\\{found[5]}")


# -- PowerShell --------------------------------------------------------------

# It takes these for quotes too.
_CURLY_QUOTES = str.maketrans("\u201c\u201d\u201e\u2018\u2019\u201a\u201b", "\"\"\"''''")
_PS_REDIRECT = re.compile(r"(?P<stream>[1-6*])?>>?(?P<merged>&[12])?")
_PS_HERE = re.compile(r"@([\"'])[^\S\n]*\n")
_PS_PLAIN = re.compile(r"[^\s'\"`$(){};,|&]+")
_PS_VARIABLE = re.compile(r"\$(?:\{[^}]*\}|[$?^]|[\w:?]+)")
_PS_MEMBERS = re.compile(
    r"(?:\??(?:\.|::)(?:\w+|\$\w+|'[^'\n]*'|\"[^\"\n$]*\")|\[(?:[^\]\n($]|\$(?!\())*\])+"
)
_PS_VERBATIM = re.compile(r"--%(?=\s|$)((?:\"[^\"\n]*\"?|(?!&&)[^\"\n|])*)")
_PS_INVOKE = re.compile(r"&(?!&)|\.(?=[\s'\"$({]|$)")
_PS_LABEL = re.compile(r":\w+[ \t]+(?=(?:do|for|foreach|switch|while)\b)", re.IGNORECASE)
_PS_KEY = re.compile(r"[\w.-]+[^\S\n]*=(?!=)")
_PS_GIVES = re.compile(r"(?:return|throw|exit|break|continue)(?![\w.:\\/-])", re.IGNORECASE)
_PS_KEYWORD = re.compile(
    r"(?:(?:if|elseif|while|until|for|foreach|param)(?=\s*\()"
    r"|(?:else|do|try|finally|begin|process|end|clean|dynamicparam|data)(?=\s*\{)"
    r"|(?:catch|trap)(?=\s*[\[{])|switch(?=[\s(])"
    r"|(?:function|filter|workflow|configuration|class|enum)(?=\s+[\w:-]))",
    re.IGNORECASE,
)
_PS_EACH = re.compile(r"\s*\$[\w:]+\s+in\b", re.IGNORECASE)
_PS_VALUE = re.compile(
    r"['\"$(\[{,]|@['\"({]|[+!-]\s*[$('\"\[@]|!\s*!|\+\+|--\s*\$"
    r"|-(?:not|bnot|[ci]?split|join)(?![\w-])"
    r"|[+-]?(?:0x[\da-f]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?)[ludysn]{0,2}(?:[kmgtp]b)?"
    r"(?=$|[\s;|)}\],+*%/#-]|\.\.)",
    re.IGNORECASE,
)
_PS_ASSIGNS = re.compile(r"(?:[-+*/%]|\?\?)?=(?!=)")
_PS_CALL = re.compile(r"(?:[\w\])]|)(?:\.|::)\s*\w+$")
_PS_ESCAPES = {**_ESCAPES, "0": "\0", "e": "\x1b"}
_PS_ENDS = "\n;|)}&"


class _PowerShell(Reader):
    def __init__(self, text: str, nested: int = 0) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        super().__init__(text.translate(_CURLY_QUOTES), nested)

    def _line(self) -> None:
        self._statements()

    def _skip(self, lines: bool = False) -> None:
        """Blanks and comments, up to where something begins."""
        text = self.text
        while self.at < len(text):
            char = text[self.at]
            if char == "\n" and not lines:
                return
            if char.isspace():
                self.at += 1
            elif text[self.at : self.at + 2] in ("`\n", "`"):  # the line goes on
                self.at += 2
            elif char == "#" or text.startswith("<#", self.at):
                end = text.find("\n" if char == "#" else "#>", self.at + 1 + (char == "<"))
                self.closed = self.closed and (char == "#" or end >= 0)
                end = len(text) if end < 0 else end + 2 * (char == "<")
                self.comments.append(text[self.at : end])
                self.at = end
            else:
                return

    def _statements(self, closes: str = "", feed: Feed = None, keys: bool = False) -> None:
        """Statements, up to what closes their place. `keys`: those of a table
        (`@{ name = value }`)."""
        while True:
            self._skip(lines=True)
            char = self.text[self.at : self.at + 1]
            if char == closes or not char:
                self.closed = self.closed and char == closes
                self.at += len(char)
                return
            if char in ";|)}":
                self.closed = self.closed and char in ";|"
                self.at += 1
            else:
                self._pipe(feed, keys)

    def _pipe(self, feed: Feed, keys: bool) -> None:
        text, first, starts = self.text, len(self.runs), True
        while (run := self._part(feed, starts, keys)) is not None:
            self._skip(lines=True)  # `|` may be on the next line
            piped = text.startswith("|", self.at) and not text.startswith("||", self.at)
            self.end(run, passes=piped)
            if not piped:
                if text.startswith("&", self.at) or text.startswith("||", self.at):
                    self.at += 1 + (text[self.at : self.at + 2] in ("&&", "||"))
                return
            self.at += 1
            self._skip(lines=True)
            feed, starts = (self.runs, first, len(self.runs)), False

    def _part(self, feed: Feed, starts: bool, keys: bool) -> Run | None:
        """One command or value of a pipe; None for a statement with blocks:
        what follows it is another."""
        text, run = self.text, Run(feed)
        while True:
            self._skip()
            if keys and (key := _PS_KEY.match(text, self.at)):
                self.at, keys = key.end(), False
                self._skip(lines=True)
            elif invoked := _PS_INVOKE.match(text, self.at):
                self.at = invoked.end()
                break
            elif starts and (gives := _PS_GIVES.match(text, self.at)):
                self.at = gives.end()
                run.passes = True
            elif starts and (label := _PS_LABEL.match(text, self.at)):
                self.at = label.end()
            elif starts and (keyword := _PS_KEYWORD.match(text, self.at)):
                self.at = keyword.end()
                self._blocks(feed)
                return None
            elif not starts or not _PS_VALUE.match(text, self.at):
                break
            elif not self._value(run):
                return run
            else:  # `$x = ...`
                self.end(run, passes=True)
                self._skip(lines=True)
                run = Run(feed)
                run.passes = True
        self._command(run)
        return run

    def _blocks(self, feed: Feed) -> None:
        """After `if`, `foreach`, `function f`...: `(...)`, then `{...}`."""
        text = self.text
        self.plain = False
        while self.at < len(text) and text[self.at] not in "({;":
            self.at += 1  # names, types and options
        for opens, closes in ("()", "{}"):
            after = self.at
            self._skip(lines=True)
            if not text.startswith(opens, self.at):
                self.at = after
                continue
            self.at += 1
            if each := _PS_EACH.match(text, self.at) if opens == "(" else None:
                self.at = each.end()
            first = len(self.runs)
            if self._enter():
                self._statements(closes, feed)
                self.nested -= 1
            if opens == "(":
                self._given(first)

    def _command(self, run: Run) -> None:
        """The words of a command."""
        text, listed = self.text, False
        while True:
            self._skip()
            char = text[self.at : self.at + 1]
            if not char or char in _PS_ENDS:
                return
            if char == ",":  # the items of a list go apart
                self.at += 1
                self._skip(lines=True)
                listed = True
            elif char == "<":
                self.refused = True
                self.at += 1
            elif redirect := _PS_REDIRECT.match(text, self.at):
                self._redirect(run, redirect)
            else:
                first = len(run.words)
                self._argument(run)
                if listed:
                    run.words[first:] = map(ListItem, run.words[first:])
                    listed = False

    def _value(self, run: Run) -> bool:
        """A value: its texts are the words of `run`. Whether what follows is
        what it is given (`$x = ...`)."""
        text = self.text
        run.value = True
        while True:
            self._skip()
            char = text[self.at : self.at + 1]
            if not char or char in _PS_ENDS:
                return False
            if redirect := _PS_REDIRECT.match(text, self.at):
                self._redirect(run, redirect)
            elif char in "'\"" or _PS_HERE.match(text, self.at):
                self._argument(run)
            elif char in "({" or text[self.at : self.at + 2] in ("@(", "@{", "$("):
                before = text[max(0, self.at - 80) : self.at] if char == "(" else ""
                if call := _PS_CALL.search(before):
                    run.value = False  # a method: what it does is not known
                    run.words.insert(0, call[0])
                self._place(run.feed)
            elif assigns := _PS_ASSIGNS.match(text, self.at):
                self.at = assigns.end()
                self.plain = False
                return True
            elif variable := _PS_VARIABLE.match(text, self.at):
                self.at = variable.end()
                self.plain = False
            elif char == ",":
                self.at += 1
                self._skip(lines=True)
            elif char == "`":
                self.at += 2
            else:
                self.at += 1

    def _redirect(self, run: Run, redirect: re.Match[str]) -> None:
        text = self.text
        self.at = redirect.end()
        if redirect["merged"]:
            return
        self._skip()
        start, target = self.at, Run(run.feed)
        if start < len(text) and text[start] not in _PS_ENDS and text[start] not in ",<":
            self._argument(target)
        if text[start : self.at].lower() != "$null":
            whole = redirect["stream"] in (None, "1", "*")
            self.write("".join(target.words), [run] if whole else ())

    def _argument(self, run: Run) -> None:
        """The word that begins here: what is in quotes or brackets is one."""
        text, word = self.text, []
        if text[self.at] in "'\"":
            run.words.append(self._quoted(text[self.at]))
            return
        if here := _PS_HERE.match(text, self.at):
            end = text.find(f"\n{here[1]}@", here.end() - 1)
            self.closed = self.closed and end >= 0
            end = len(text) if end < 0 else end
            said = text[here.end() : end]
            self.at = end + 3
            run.words.append(said if here[1] == "'" else self._expanded(said))
            return
        if text[self.at] in "({" or text[self.at : self.at + 2] in ("@(", "@{", "$("):
            run.words.append(self._place(run.feed))
            if members := _PS_MEMBERS.match(text, self.at):
                self.at = members.end()
            return
        if verbatim := _PS_VERBATIM.match(text, self.at):
            self.at = verbatim.end()
            run.words += c_words(verbatim[1])
            return
        if variable := _PS_VARIABLE.match(text, self.at):
            self.at = variable.end()
            word.append(variable[0])
            if members := _PS_MEMBERS.match(text, self.at):
                self.at = members.end()
                run.words.append(variable[0] + members[0])
                return
        while self.at < len(text):
            char = text[self.at]
            if plain := _PS_PLAIN.match(text, self.at) or _PS_VARIABLE.match(text, self.at):
                word.append(plain[0])
                self.at = plain.end()
            elif char in "'\"":
                word.append(self._quoted(char))
            elif text.startswith("$(", self.at):
                word.append(self._place(run.feed))
            elif char == "$":
                word.append(char)
                self.at += 1
            elif char == "`" and (after := text[self.at + 1 : self.at + 2]):
                word.append(_PS_ESCAPES.get(after, after))
                self.at += 2
            else:
                break
        run.words.append("".join(word))

    def _quoted(self, quote: str) -> str:
        """A text in quotes; with none, one where only `$(...)` runs."""
        text, said = self.text, []
        plain = re.compile(r"[^']+" if quote == "'" else r"[^\"`$]+")
        self.at += len(quote)
        while self.at < len(text):
            char = text[self.at]
            if found := plain.match(text, self.at):
                said.append(found[0])
                self.at = found.end()
            elif char == quote:
                self.at += 1
                if not text.startswith(quote, self.at):
                    return "".join(said)
                said.append(quote)
                self.at += 1
            elif char == "`":
                after = text[self.at + 1 : self.at + 2]
                said.append(_PS_ESCAPES.get(after, after))
                self.at += 2
            elif text.startswith("$(", self.at):
                said.append(self._place(None))
            else:
                said.append(char)
                self.at += 1
        self.closed = self.closed and not quote
        return "".join(said)

    def _expanded(self, text: str) -> str:
        """The text of `@"..."@`, once what is in it has run."""
        inner = self._inside(text)
        if not isinstance(inner, _PowerShell):
            return text
        said = inner._quoted("")
        if inner.runs:
            self._take(inner)
        self.closed = self.closed and inner.closed
        return said

    def _place(self, feed: Feed) -> str:
        """`(...)`, `$(...)`, `{...}`...: what the commands in it give."""
        text, start = self.text, self.at
        if number := re.compile(r"\{\d+\}").match(text, start):
            self.at = number.end()  # `HEAD@{1}`
            return number[0]
        first = len(self.runs)
        self.at += 1 + (text[start] in "@$")
        opener = text[self.at - 1]
        if self._enter():
            keys = text[start] == "@" and opener == "{"
            self._statements(")" if opener == "(" else "}", feed, keys)
            self.nested -= 1
        said = self._given(first)
        return said if opener == "(" else ELSEWHERE  # a block is not run yet


# -- cmd ---------------------------------------------------------------------

# What it takes for a blank between two words, and a value.
_CMD_GAP = r"[\s,;=]"
_CMD_VALUE = r"(?:\"[^\"]*\"|\^.|[^\s\",;=^&|<>])+"
_CMD_IF = re.compile(
    rf"if(?=[\s,;=/]){_CMD_GAP}*(?:/i{_CMD_GAP}+)?(?:not{_CMD_GAP}+)?"
    rf"(?:(?:exist|defined|errorlevel|cmdextversion){_CMD_GAP}+{_CMD_VALUE}"
    rf"|{_CMD_VALUE}\s*==\s*{_CMD_VALUE}"
    rf"|{_CMD_VALUE}{_CMD_GAP}+(?:equ|neq|lss|leq|gtr|geq){_CMD_GAP}+{_CMD_VALUE})(?=[\s(,;])",
    re.IGNORECASE,
)
_CMD_FOR = re.compile(
    rf"for(?=[\s,;=/])(?P<how>(?:\"[^\"]*\"|[^\"&|<>])*?){_CMD_GAP}\^?%%?\S"
    rf"{_CMD_GAP}+in{_CMD_GAP}*\(",
    re.IGNORECASE,
)
_CMD_ITEMS = re.compile(
    rf"((?:\"[^\"]*\"|\^.|[^)\"^])*)\){_CMD_GAP}*do(?=[\s,;=@(]|$)", re.IGNORECASE
)
_CMD_ELSE = re.compile(r"else(?=[\s,;=@(]|$)", re.IGNORECASE)
# `rem /? & a` runs `a`, and `rem/x & a` too.
_CMD_COMMENT = re.compile(r":|rem(?=[\s,;=(&|<>]|$)(?![\s,;=]*[^\s\"]*(?:/\?|\^))", re.IGNORECASE)
_CMD_REDIRECT = re.compile(r"(?P<stream>\d)?(?P<how><<|<|>>?)(?P<merged>&\d)?")
_CMD_TARGET = re.compile(r"[ \t;,=]*((?:\"[^\"]*\"?|\^[\s\S]|[^\s&|<>;,=()\"^])+)")
_CMD_PLAIN = re.compile(r"[^\"^&|<>)]+")
# What `^&` leaves is an `&` like any other.
_CMD_ACTIVE = re.compile(r"(?:\"[^\"]*\"|\^[\s\S]|[^\"&|<>^])*[&|<>]")
_CMD_KEPT = re.compile(r"(\"[^\"]*\"?)|\^([\s\S])")
_ANY_TIMES = 20  # each one halves the `^`
# `%x:"=%` takes the quotes off a value: what is quoted is not known then.
_CMD_EXPANDS = re.compile(r"%[^%\s\"]+:[^%\"]*\"[^%]*%")
# Its own verbs, whose name ends where a program's would go on.
_CMD_OWN = re.compile(
    r"(?:assoc|break|call|cd|chdir|cls|color|copy|date|del|dir|echo|endlocal|erase|exit|ftype|goto"
    r"|md|mkdir|mklink|move|path|pause|popd|prompt|pushd|rd|rem|ren|rename|rmdir|set|setlocal|shift"
    r"|start|time|title|type|ver|verify|vol)(?=$|[\s,;=/\\:.(+\[\]\"])(?!\.(?:exe|com|bat|cmd)\b)",
    re.IGNORECASE,
)
_CMD_ON_FILES = re.compile(
    r"cd|chdir|copy|del|dir|erase|md|mkdir|mklink|move|pushd|rd|ren|rename|rmdir|type"
)
_CMD_START = re.compile(
    r"\s*(?:\"[^\"]*\"\s*)?(?:/d\s*(?:\"[^\"]*\"|\S+)\s*|/[a-z]+(?::\S+)?\s*)*", re.IGNORECASE
)
_CMD_ARGUMENT = re.compile(r"/[^\s,;=/\"]*|(?:\"[^\"]*\"?|[^\s,;=\"])+")
# Switches right after a path: `del a.txt/q`, `rd d/s/q`.
_CMD_SWITCHES = re.compile(r"(?:/[sqfpyadvnzlb](?:[:-][^\s/\"]*)?)+$", re.IGNORECASE)
_CMD_PROGRAM = re.compile(r"(?:[^\s\"]*[\\/])?cmd(?:\.exe)?(?=/)|(?:\"[^\"]*\"?|[^\s\",;=])+", re.I)


class _Cmd(Reader):
    def __init__(self, text: str, nested: int = 0) -> None:
        # Only its first line runs.
        line, _, rest = text.replace("\r", "").partition("\n")
        super().__init__(line, nested)
        self.comments.append(rest)

    def _line(self) -> None:
        self.closed = _CMD_EXPANDS.search(self.text) is None
        self._commands()

    def _commands(self, group: bool = False, feed: Feed = None, again: int = 0) -> None:
        """Commands, up to the end of the line or of their `(...)`. `again` is
        how many more cmds read them."""
        text = self.text
        first, run, times = len(self.runs), Run(feed), again
        while self.at < len(text):
            char = text[self.at]
            if char.isspace() or char in ";,=":
                self.at += 1
            elif char == "@":
                self.at += 1
                feed, again = run.feed, times  # all that follows is in it, as with `if`
            elif group and char == ")":
                self.at += 1
                self.end(run)
                return
            elif char in "&|":
                double = text.startswith(char * 2, self.at)
                self.at += 1 + double
                piped = char == "|" and not double
                self.end(run, passes=piped)
                if piped and run.first is not None:
                    self._read_again(self.runs[run.first :])
                if not piped:
                    first = len(self.runs)
                run = Run((self.runs, first, len(self.runs)) if piped else feed)
                times = again + piped
            elif redirect := _CMD_REDIRECT.match(text, self.at):
                self._redirect(run, redirect, redirect["stream"])
            elif run.first is not None and (other := _CMD_ELSE.match(text, self.at)):
                self.at = other.end()
                run = Run(run.feed)
            elif run.first is not None:  # `(a) b`
                self.closed = False
                self.end(run)
                run = Run(run.feed)
            elif _CMD_COMMENT.match(text, self.at):
                self.comments.append(text[self.at :])
                self.at = len(text)
            elif char == "(":
                self.at += 1
                self.plain = False
                run.first = len(self.runs)
                if self._enter():
                    self._commands(True, run.feed, times)
                    self.nested -= 1
                for each in self.runs[run.first :]:  # `> x (echo a)`
                    each.files += run.files
                    each.passes = each.passes or run.passes
                    each.reads = each.reads or run.reads
            elif condition := _CMD_IF.match(text, self.at):
                self.at = condition.end()
                self.plain, feed, again = False, run.feed, times
            elif loop := _CMD_FOR.match(text, self.at):
                self._loop(loop, times)
                feed, again = run.feed, times
            else:
                self._simple(run, group, times)
        self.end(run)
        self.closed = self.closed and not group

    def _loop(self, loop: re.Match[str], again: int) -> None:
        """`for %i in (...) do`: a list of words, or with `/f` a command."""
        self.plain = False
        listed = _CMD_ITEMS.match(self.text, loop.end())
        if listed is None:
            self.closed = False
            self.at = len(self.text)
            return
        items = listed[1].strip()
        self.at = listed.end()
        inner = None
        if "/" in loop["how"] and (ran := re.fullmatch(r"(['`])(\"?)([^\n]*)\2\1", items)):
            said = ran[3]
            for _ in range(again + 1):  # it is for the last of them
                said = re.sub(r"\^(.)", r"\1", said)
            inner = self._inside(said)
        if inner is None:
            self.end(Run(words=["for", *c_words(items)]))
        else:
            self._take(inner.read())

    def _redirect(self, run: Run, redirect: re.Match[str], stream: str | None) -> None:
        self.at = redirect.end()
        self.refused = self.refused or redirect["how"] == "<<"
        if redirect["merged"]:
            return
        target = _CMD_TARGET.match(self.text, self.at)
        if target is None:
            return
        self.at = target.end()
        name = re.sub(r"\"|\^(.)", r"\1", target[1])
        runs = [run] if run.first is None else self.runs[run.first :]
        if redirect["how"] == "<":
            self.inputs.append(name)
            for each in runs:
                each.reads = name
        elif not self.refused:
            self.write(name, runs if stream in (None, "1") else ())

    def _simple(self, run: Run, group: bool, again: int) -> None:
        """One command, up to what ends it: with its quotes, as its program is
        given it, and without the `^` that keep a character as it is."""
        text, given, quoted = self.text, [], False
        while self.at < len(text):
            char = text[self.at]
            if not quoted and (plain := _CMD_PLAIN.match(text, self.at)):
                given.append(plain[0])
                self.at = plain.end()
                continue
            if quoted:
                end = text.find('"', self.at)
                end = len(text) if end < 0 else end + 1
                given.append(text[self.at : end])
                self.at, quoted = end, False
                continue
            if char in "&|" or (group and char == ")"):
                break
            if redirect := _CMD_REDIRECT.match(text, self.at):
                said = "".join(given)
                stream = re.search(r"(?:^|[\s;,=])(\d)$", said[-2:])  # `2> file`
                given = [said[:-1] if stream else said, " "]
                self._redirect(run, redirect, stream and stream[1])
                continue
            if char == "^":
                self.at += 1
                char = text[self.at : self.at + 1]
            else:
                quoted = char == '"'
            given.append(char)
            self.at += 1
        self._split(run, "".join(given), again)

    def _read_again(self, runs: Sequence[Run], times: int = 1) -> None:
        """Another cmd is given these: in a pipe, with `start` or if it is a
        batch file, as npm is. So `npm a ^& b` runs b."""
        for run in runs:
            for _ in range(times):
                self.closed = self.closed and _CMD_ACTIVE.match(run.again) is None
                left = _CMD_KEPT.sub(r"\1\2", run.again)
                if left == run.again:
                    break
                run.again = left

    def _split(self, run: Run, text: str, again: int) -> None:
        """The words of one command. cmd's own verbs take them apart in their
        own way; any other program, in its own."""
        run.again = text
        while True:
            text = text.lstrip(" \t;,=@")
            own = _CMD_OWN.match(text)
            name = own[0].lower() if own else ""
            rest = text[len(name) :]
            if name == "start":  # in a window of its own
                self.plain, again = False, again + 1
                rest = rest[_CMD_START.match(rest).end() :]
            if name not in ("call", "start") or not rest.strip():
                break
            text = rest
        self._read_again([run], again if name else _ANY_TIMES)
        if _CMD_ON_FILES.fullmatch(name):
            run.words = [name, *_cmd_arguments(rest)]
        elif name:
            run.words = [name, *c_words(rest)]
            run.rest = rest[1:]
        elif program := _CMD_PROGRAM.match(text):
            name, rest = program[0].replace('"', ""), text[program.end() :]
            run.words = [name, *c_words(rest, name)]
            run.rest = rest
            # `f^or`, or one written in a way that this does not know.
            self.closed = self.closed and name.lower() not in ("if", "for", "else")


def _cmd_arguments(text: str) -> list[str]:
    """What `del`, `copy`, `rd`... are given: `/q` is a switch wherever it is,
    and `"/x"` is a path."""
    found: list[str] = []
    for argument in _CMD_ARGUMENT.findall(text):
        if argument.startswith("/"):
            found.append(argument)
            continue
        switches = _CMD_SWITCHES.search(argument, max(0, len(argument) - 40))
        path = argument[: switches.start()] if switches else argument
        path = path.replace('"', "")
        found.append("\\" + path[1:] if path.startswith("/") else path)
        found += re.findall(r"/[^/]+", switches[0]) if switches else []
    return found


#: What reads a line, by the family its shell is of.
READERS: dict[str, type[Reader]] = {"sh": _Posix, "powershell": _PowerShell, "cmd": _Cmd}
#: And how a `sh` that is not bash does.
OTHER_SH: type[Reader] = _Dash
