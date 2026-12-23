"""`docs/commands.md` names only commands and options that exist (0.4.6).

A command is named by a line of a code block or a `code span` that starts with
`rinari`, by a span that starts with the name of a command group, and by the
lines of a block that lists one group's commands. Each name is walked in the
real command tree (nothing is run), and every `--option` written anywhere must
be an option of the command it follows, or of some command when it stands alone.
"""

from __future__ import annotations

import re
from pathlib import Path

import typer.main

from rinari.cli.main import app

_DOC = Path(__file__).resolve().parents[2] / "docs" / "commands.md"
_PLAIN = re.compile(r"[a-z][a-z0-9-]*")
_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
#: Code blocks in other languages name no command.
_OTHER = {"json", "toml", "yaml", "python", "markdown", "md", "sql", "ts"}
#: Options the document writes that belong to other programs.
_NOT_OURS = {"--maxfail", "--update", "--updated"}  # pytest, and the desktop app.


def _blocks(text: str):
    """(line number, block language or None, line) with continuations joined."""
    block: str | None = None
    held, start = "", 0
    for number, line in enumerate(text.splitlines(), 1):
        fence = re.match(r"^\s*```(\w*)", line)
        if fence:
            block = None if block is not None else fence.group(1)
            continue
        if block is not None and line.rstrip().endswith("\\"):
            held, start = held + line.rstrip()[:-1], start or number
            continue
        yield start or number, block, held + line
        held, start = "", 0


def _mentions(root, text: str):
    """(line number, words, said as `rinari …`) of each command named."""
    listing: list[tuple[int, list[str]]] = []

    def listed():
        # A block of one group's commands: every line starts with its name.
        if len({words[0] for _, words in listing}) == 1 and listing[0][1][0] in root.commands:
            for number, words in listing:
                yield number, words, False
        listing.clear()

    for number, block, line in _blocks(text):
        if block is None:
            yield from listed()
            for span in re.findall(r"`([^`]+)`", line):
                words = span.split()
                if words and words[0] == "rinari":
                    yield number, words[1:], True
                elif words and words[0] in root.commands:
                    yield number, words, False
            continue
        words = line.strip().removeprefix("$ ").split()
        if block in _OTHER or not words:
            continue
        if words[0] == "rinari":
            yield number, words[1:], True
        elif not line[0].isspace():
            listing.append((number, words))
    yield from listed()


def _trees(text: str):
    """(line number, words) of each branch of a drawn command tree."""
    path: list[str] = []
    ours = False  # Only a tree that hangs from `rinari` names commands.
    for number, block, line in _blocks(text):
        if block is None:
            ours = False
        ours = ours or line.strip() == "rinari"
        if not ours:
            continue
        branch = re.match(r"^([│ ]*)[├└]── (\S+)", line)
        if branch:
            depth = len(branch.group(1)) // 4
            path = [*path[:depth], branch.group(2)]
            yield number, path


def _options(*commands) -> set[str]:
    return {
        name
        for command in commands
        for param in command.params
        if param.param_type_name == "option"
        for name in [*param.opts, *param.secondary_opts]
    } | {"--help"}


def _every_option(command) -> set[str]:
    children = getattr(command, "commands", {}).values()
    return _options(command).union(*(_every_option(child) for child in children))


def _unknown(root, words: list[str], full: bool) -> list[str]:
    """What of one mention does not exist."""
    node, path, rest = root, [], list(words)
    while rest and hasattr(node, "commands"):
        word = rest[0]
        if word in node.commands:
            node = node.commands[rest.pop(0)]
            path.append(word)
            continue
        if path and _PLAIN.fullmatch(word):
            return [" ".join([*path, word])]
        # `rinari "a prompt"` is fine; a lone plain word there is a command.
        if not path and full and _PLAIN.fullmatch(word):
            return [word]
        # An option of `rinari` itself may come before the command.
        if not path and word in _options(root):
            rest.pop(0)
            continue
        break
    known = _options(root, node)
    unknown = []
    for word in rest:
        if word == "--" or word.startswith("#"):
            break
        option = _OPTION.search(word)
        if option and option.group() not in known:
            unknown.append(" ".join([*path, option.group()]))
    return unknown


def test_every_command_and_option_in_the_document_exists() -> None:
    root = typer.main.get_command(app)
    text = _DOC.read_text("utf-8")
    wrong = [
        f"{number}: {what}"
        for number, words, full in _mentions(root, text)
        for what in _unknown(root, words, full)
    ]
    wrong += [
        f"{number}: {what}"
        for number, words in _trees(text)
        for what in _unknown(root, words, True)
    ]
    options = _every_option(root) | _NOT_OURS
    wrong += [
        f"{number}: {option}"
        for number, line in enumerate(text.splitlines(), 1)
        for option in _OPTION.findall(line)
        if option not in options
    ]
    assert not wrong, "\n".join(sorted(set(wrong), key=lambda entry: int(entry.split(":")[0])))
