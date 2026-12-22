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
- the verbs that can write or run (`find -exec`, `sort -o`, `fd -x`, `rg
  --pre`, git's `--output`, `--ext-diff`, `--textconv`) are refused with those
  options, however they are shortened or joined to others.

It never decides about secrets or the Engine's own files: the policy still
asks for a command that touches them.
"""

from __future__ import annotations

import re

from rinari.policy.command_line import read_line, without_quoted, words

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
    "fd": re.compile(r"^(?:-[a-zA-Z]*[xX].*|--exec.*)$"),
    # Programs ripgrep runs on each file, or to know the machine's name.
    "rg": re.compile(r"^--(?:pre|hostname-bin)(?:=.*)?$"),
    # GNU `sort -o` and Windows `sort /o` write the sorted file.
    "sort": re.compile(r"^(?:-[bcdfghimnrsuvz]*o.*|--(?:o|comp).*|/o.*)$", re.IGNORECASE),
    "tree": re.compile(r"^-[a-z]*o", re.IGNORECASE),
    # `file -C` writes its compiled rules.
    "file": re.compile(r"^(?:-[a-zA-Z]*C.*|--comp.*)$"),
    "git": re.compile(r"^--(?:out|ext-|textc).*$", re.IGNORECASE),
}

# What the shell writes again before the program gets it: a list in braces
# (`{--pre,rm}`) or `$'\x2d-pre'`. What they say there is not looked into.
_WRITTEN_AGAIN = re.compile(r"[{}`]|\$'")


def reads_only(command: str, shell: str | None = None) -> bool:
    """True only when every part of `command` is a reader (see module doc)."""
    line = read_line(command, shell)
    return (
        line.plain
        and not line.outputs
        and bool(line.commands)
        and all(_reads(text) for text in line.commands)
    )


def _reads(command: str) -> bool:
    if _WRITTEN_AGAIN.search(without_quoted(command)):
        return False
    tokens = words(command)
    # `--p\re` is `--pre` for the shell that reads it.
    return is_reader(tokens) and is_reader([re.sub(r"[\\^]", "", token) for token in tokens])


def is_reader(tokens: list[str]) -> bool:
    """One command, as its words: it only reads and runs none of them."""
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
