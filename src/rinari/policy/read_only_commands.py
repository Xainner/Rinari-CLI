"""Shell commands that only read: list, read, search, count (audit 2026-11 D1).

In read-only mode every command that was not one of git's read verbs was
asked, and the answer held only for that exact line: `dir`, `type`, `rg`, or
`git status & dir` were 12 of the 16 approvals of a review. This recognises
commands that only read, in cmd, PowerShell and POSIX shells, also chained
or piped, so they run without asking.

It fails toward asking. A command is a reader only when every part of it is
a known reader with arguments that cannot write or run something else:

- no output redirection (only to the null device), no command or process
  substitution, no subexpressions or script blocks;
- each part starts with a verb on the list below, by its bare name;
- the verbs that can write or run (`find -exec`, `sort -o`, `fd -x`, git's
  `--output`, `--ext-diff`, `--textconv`) are refused with those options.

It never decides about secrets or the Engine's own files: the policy still
asks for a command that touches them.
"""

from __future__ import annotations

import re

# Verbs that only read what they are given (lower case, without `.exe`).
_READERS = frozenset(
    {
        # list and locate
        "ls",
        "dir",
        "tree",
        "pwd",
        "where",
        "which",
        "du",
        "df",
        "stat",
        "file",
        "fd",
        "find",
        # read
        "cat",
        "type",
        "head",
        "tail",
        "nl",
        # search
        "rg",
        "grep",
        "egrep",
        "fgrep",
        "findstr",
        # count, compare, shape text read from a pipe
        "wc",
        "sort",
        "cut",
        "tr",
        "diff",
        "cmp",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "echo",
        # PowerShell, with their usual aliases
        "get-childitem",
        "gci",
        "get-content",
        "gc",
        "get-item",
        "gi",
        "get-location",
        "gl",
        "resolve-path",
        "test-path",
        "select-string",
        "sls",
        "measure-object",
        "measure",
        "get-filehash",
        "select-object",
        "select",
        "sort-object",
        "format-table",
        "ft",
        "format-list",
        "fl",
        "out-string",
    }
)

# Git verbs that only read the repository (no branch/remote: they also create).
_GIT_READS = frozenset(
    {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "shortlog"}
)

# Options that make a reader write a file or run a program.
_WRITING_OPTIONS = {
    "find": re.compile(r"^-(?:exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)$"),
    "fd": re.compile(r"^(?:-x|-X|--exec|--exec-batch)$"),
    # GNU `sort -o` and Windows `sort /o` write the sorted file.
    "sort": re.compile(r"^(?:-o.*|--output.*|/o.*)$", re.IGNORECASE),
    "git": re.compile(r"^--(?:output|ext-diff|textconv)(?:=.*)?$", re.IGNORECASE),
}

# Redirections to the null device change nothing.
_NULL_REDIRECT = re.compile(
    r"(?:\d?>>?|&>)\s*(?:/dev/null|nul|\$null)(?=\s|$|[;&|])|\d>&\d", re.IGNORECASE
)
# Separators between commands, outside quotes.
_SEPARATORS = ("&&", "||", "|", ";", "&", "\n")


def reads_only(command: str) -> bool:
    """True only when every part of `command` is a reader (see module doc)."""
    text = _NULL_REDIRECT.sub(" ", command or "")
    parts = _split(text)
    if parts is None or not parts:
        return False
    return all(_reader(tokens) for tokens in parts)


def _split(text: str) -> list[list[str]] | None:
    """Commands as token lists, or None when something could write or run.

    Quotes keep their content as one token; outside quotes a redirection,
    a substitution, a subexpression or a script block refuses the whole
    command.
    """
    parts: list[list[str]] = []
    tokens: list[str] = []
    word: list[str] = []
    quote: str | None = None
    started = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if char == quote:
                quote = None
            elif char == "`" or (quote == '"' and text.startswith("$(", index)):
                # Command substitution inside double quotes (POSIX) or an
                # escape that PowerShell expands: not worth guessing.
                return None
            else:
                word.append(char)
            index += 1
            continue
        if char in "\"'":
            quote, started = char, True
            index += 1
            continue
        if char in "<>`(){}" or text.startswith("$(", index) or text.startswith("@(", index):
            if char == "<" and not text.startswith("<(", index):
                # Reading a file into the command is still reading.
                index += 1
                continue
            return None
        separator = next((s for s in _SEPARATORS if text.startswith(s, index)), None)
        if separator is not None or char.isspace():
            if started:
                tokens.append("".join(word))
                word, started = [], False
            if separator is not None:
                if tokens:
                    parts.append(tokens)
                tokens = []
                index += len(separator)
            else:
                index += 1
            continue
        word.append(char)
        started = True
        index += 1
    if quote is not None:
        return None
    if started:
        tokens.append("".join(word))
    if tokens:
        parts.append(tokens)
    return parts


def _reader(tokens: list[str]) -> bool:
    verb = tokens[0].lower()
    if verb.endswith(".exe"):
        verb = verb[:-4]
    if not verb or "/" in verb or "\\" in verb or verb.startswith((".", "$", "%", "-")):
        return False
    arguments = tokens[1:]
    if verb == "git":
        if not arguments or arguments[0].lower() not in _GIT_READS:
            return False
        return not any(_WRITING_OPTIONS["git"].match(arg) for arg in arguments)
    if verb not in _READERS:
        return False
    writing = _WRITING_OPTIONS.get(verb)
    return writing is None or not any(writing.match(arg) for arg in arguments)
