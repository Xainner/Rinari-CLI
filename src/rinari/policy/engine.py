"""Policy engine: decides allow / ask / deny per tool action.

Policy is computed before each model/tool interaction (harness.md 74-79).
It is separated from the sandbox (what can technically execute) and from
approvals (what requires consent). Locked system rules are applied first
and can never be relaxed by a profile.

Permissions v4 (2026-10-12, plan-permisos-v4.md). Three modes:

    read-only    reads anything (local and internet) except system secrets;
                 never writes, runs commands or sends data out
    workspace    («Proyecto») free inside the project/chat, on localhost/LAN,
                 reading the internet and with the owner's registered tools
                 (MCP servers); asks once (or always, per project) to act
                 outside: writes/commands outside, sending to internet hosts,
                 git push. Force push, deleting outside the project and
                 system secrets ask every time.
    full-access  asks for nothing, like Claude Code's or Codex's full access
                 and Hermes' YOLO.

The catastrophic list is refused in every mode, with no way to allow it:
wiping the system root or a whole disk, formatting, writing straight to a
physical disk, fork bombs.

Untrusted-content guard. In workspace, once a turn has read external content
(a web page, an internet API, an MCP result), sending data to the internet
asks for this session at most. In full-access it is the owner's switch «Ask
before sending data to new destinations» (off by default): on, it asks only
to send to a destination that is not trusted (registered MCP servers, the
project's git remote, localhost and the LAN are).

MCP tools (plan de conectores, C5; `policy/mcp_tools.py`). The server's
annotations count: a declared read is `mcp.read`, `destructiveHint` asks in
workspace and `openWorldHint` marks a call that sends data out. The owner's
Allow / Ask / Block per tool (or per server) wins over the mode's rule; Block
holds in every mode, full access asks for nothing else. Same connector, same
destination: in workspace, a call that sends out asks after external content
only when that content came from somewhere else (a page, another connector);
reading from a connector and calling the same connector again does not.

"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rinari.policy.approvals import exact_binding, grant_folder
from rinari.policy.command_line import (
    ASSIGNMENT,
    Command,
    CommandLine,
    pieces,
    program_name,
    read_line,
    readings,
    words,
)
from rinari.policy.mcp_tools import (
    DECISION_ALLOW,
    DECISION_ASK,
    DECISION_DENY,
    RULE_BLOCKED,
    RULE_DESTRUCTIVE,
    RULE_TOOL_ASK,
    McpToolFacts,
)
from rinari.policy.read_only_commands import is_reader, reads_only
from rinari.policy.shell_text import NOT_A_FILE, ListItem

if TYPE_CHECKING:
    from rinari.policy.network import NetworkPolicy


class PermissionProfile(StrEnum):
    READ_ONLY = "read-only"
    WORKSPACE = "workspace"
    FULL_ACCESS = "full-access"


#: Names a profile had before, by the one it is now.
FORMER_NAMES = {"safe": PermissionProfile.READ_ONLY}


def named_profile(name: str) -> PermissionProfile | None:
    """The profile a caller asks for by its name; None when there is none."""
    try:
        return PermissionProfile(name)
    except ValueError:
        return FORMER_NAMES.get(name)


def normalize_profile(name: str | None) -> PermissionProfile:
    """The profile a stored name means. One that is no longer a name keeps
    working as Proyecto: what was saved with it still opens."""
    return (named_profile(name) if name else None) or PermissionProfile.WORKSPACE


class PolicyAction(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


CAPABILITY_FS_READ = "fs.read"
CAPABILITY_FS_WRITE = "fs.write"
CAPABILITY_SHELL = "shell.exec"
CAPABILITY_GIT_LOCAL = "git.local"
CAPABILITY_PROCESS_LOCAL = "process.local"
CAPABILITY_NETWORK = "network.outbound"
# Local harness bookkeeping (validation records, index/task state reads):
# no filesystem or network side effect, so it never asks for approval.
CAPABILITY_STATE_READ = "state.read"
CAPABILITY_STATE_WRITE = "state.write"
# Browser capabilities (phase 5). Navigation is gated as network.outbound on
# the target URL; the rest of the control surface maps to these two:
#   browser.read    reads state of the browser this session drives
#                   (no new dial: the navigation that reached the page was
#                   already network-gated)
#   browser.mutate  changes browser/page state; external side effects always
#                   require explicit consent (AGENTS.md 11)
CAPABILITY_BROWSER_READ = "browser.read"
CAPABILITY_BROWSER_WRITE = "browser.mutate"
# MCP capabilities (phase 5). MCP servers are external capability providers:
#   mcp.read  read-only MCP calls (server-declared readOnlyHint)
#   mcp.call  any other MCP tool call; external side effects require consent
CAPABILITY_MCP_READ = "mcp.read"
CAPABILITY_MCP_WRITE = "mcp.call"
# The owner's desktop (plan 0.4.6 §8, level 1 of the hands):
#   desktop.read   lists the open windows, says what is playing
#   desktop.act    opens an app, a page or a file (with its app or one named),
#                  presses a media key, plays or pauses, focuses or resizes a window
#   desktop.close  asks a window to close (it may hold unsaved work)
#   desktop.commit what cannot be undone beyond this PC, as the model declares
#                  it (send, buy, publish, delete): asks in every profile while
#                  the owner keeps that confirmation on (RC-2, level 3)
CAPABILITY_DESKTOP_READ = "desktop.read"
CAPABILITY_DESKTOP_ACT = "desktop.act"
CAPABILITY_DESKTOP_CLOSE = "desktop.close"
CAPABILITY_DESKTOP_COMMIT = "desktop.commit"


@dataclass(frozen=True, slots=True)
class SessionScope:
    kind: str  # "CHAT" | "PROJECT"
    root: Path | None  # project root (PROJECT) or cwd (CHAT)
    cwd: Path
    profile: PermissionProfile = PermissionProfile.WORKSPACE
    user_home: Path | None = None
    # Optional WorktreeGuard: dirty-state baseline captured at session start.
    worktree: Any | None = None
    private_roots: tuple[Path, ...] = ()
    read_profile: PermissionProfile | None = None
    # This turn already read external (untrusted) content: sending data out
    # asks even in full-access (module docstring).
    external_content: bool = False
    # Full access asks before sending to a new destination after external
    # content (the owner's switch, off by default).
    ask_new_destinations: bool = False
    # Where this turn's external content came from (`mcp:<server>` for a
    # connector, a host or a label otherwise). Empty with external_content
    # means "unknown": treated as foreign to every connector.
    external_origins: frozenset[str] = frozenset()
    # Folder a shell-like command runs in when the call names its own `cwd`;
    # None means it runs in the session's cwd.
    command_cwd: Path | None = None
    # The shell that reads it (policy.command_line): the same text is not the
    # same commands in cmd, PowerShell and a POSIX shell. None: not known.
    command_shell: str | None = None
    # The variables the call sets for it (`NAME=value`): part of what runs.
    command_env: tuple[str, ...] = ()
    # A project's other trusted working folders: inside them is inside the
    # project, exactly as the primary root. Untrusted ones are not listed.
    extra_roots: tuple[Path, ...] = ()
    # Rinari Agency: the Engine's own home (its database, sessions, other
    # conversations' outputs, credentials...) is off limits to an agent's
    # conversation in every mode. `engine_home_open` are the folders of it this
    # conversation may still use (its own workspace and outputs) and
    # `engine_home_readable` the ones it may only read (installed skills).
    engine_home: Path | None = None
    engine_home_open: tuple[Path, ...] = ()
    engine_home_readable: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    action: PolicyAction
    capability: str
    reason: str
    target: str | None = None
    risk: str = "low"
    risk_class: str = "none"
    rule_id: str = "default"
    reusable: bool = True
    choices: tuple[str, ...] = ("deny", "allow_once", "allow_session")
    # `capability`: a session grant covers later targets of the same
    # capability (legacy). `exact`: every grant is bound to this target only.
    binding_mode: str = "capability"
    # What a grant of a path-bound rule covers (approvals.PATH_BOUND): the
    # folders the call writes to or runs in, one per line; for an exact one,
    # what makes it that exact call.
    grant_target: str | None = None


@dataclass(frozen=True, slots=True)
class ShellRisk:
    """Best-effort shell intent classification, never a sandbox claim."""

    local_mutation: bool = False
    external_path_targets: tuple[str, ...] = ()
    # Those of them it deletes.
    external_deletes: tuple[str, ...] = ()
    # What a grant for those writes covers (approvals.grant_folder), and
    # whether one of them cannot be read (a variable, something the shell
    # expands) or names a folder as wide as home: then only this exact command.
    write_folders: tuple[str, ...] = ()
    unbound_writes: bool = False
    remote_git_mutation: bool = False
    destructive: bool = False
    # One of its deletes takes a folder and everything in it.
    recursive_delete: bool = False
    sensitive_target: bool = False
    private_target: bool = False
    confidence: str = "low"


# Locked system rules (harness.md 74-79; AGENTS.md 13, 31). They fire
# before profile evaluation and no config layer may relax them.
SENSITIVE_FILE = re.compile(
    r"(\.env(\..+)?$|(^|/)\.env\..+$|\.pem$|\.p12$|\.pfx$|\.key$|id_rsa.*|"
    r"\.netrc$|\.npmrc$|credentials(\.json)?|secrets?\.(json|ya?ml|toml)$)",
    re.IGNORECASE,
)

SYSTEM_RULES: tuple[str, ...] = (
    "$HOME is never an implicit writable project root",
    "the catastrophic list (wiping the system or a disk, formatting, raw disk writes, "
    "fork bombs) is refused in every mode",
    "in project mode, system secrets, force push and deleting outside the project ask every time",
    "in project mode, sending data to the internet after reading external content asks",
)

# The catastrophic list (plan-permisos-v4): refused in every mode, never asked.
# The system root, a whole drive or the home folder, with all that is in it.
_ROOT = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|\$env:(?:USERPROFILE|SYSTEMDRIVE)|%(?:USERPROFILE|SYSTEMDRIVE)%"
    r"|[A-Z]:|(?=/))[\\/]*(?:\.|\*(?:\.\*)?)?",
    re.IGNORECASE,
)
_DISK = re.compile(
    r"/dev/(?:sd|hd|nvme|r?disk|mmcblk|xvd|vd)[\w/]|\\\\\.\\PhysicalDrive\d", re.IGNORECASE
)
# `mkfs.ext4`, `mkfs.xfs`...; `mkfs.py` is a file.
_FORMATS_A_DISK = re.compile(
    r"mkfs(?:\.(?:\w*fs(?:\d|plus)?|\w*fat|ext\d|msdos|minix|udf|lustre|reiser4))?"
    r"|format-volume|clear-disk|initialize-disk"
)
_WRITES_A_DISK = "writes straight to a physical disk"
# What of the list is no command with its words.
_IN_A_TEXT = (
    (
        re.compile(rf">\s*(?:{_DISK.pattern})|\\\\\.\\PhysicalDrive\d", re.IGNORECASE),
        _WRITES_A_DISK,
    ),
    (re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "is a fork bomb"),
)
# `D:`, `D:/`, `D:/q`, `D:/fs:ntfs/q`.
_FORMAT_THIS = re.compile(
    r"[A-Z]:(?:[\\/]?|(?:/(?:[qlcxrd]|(?:[aifnpstv]|fs|l|dax|txf):[^\\/]*))+)", re.IGNORECASE
)
# What goes on with a path: `~/"My files"`, `~/{a,b}` are not the home folder.
_OPENS_IN_A_PATH = re.compile(r"(?<=[\\/])(?:[\"'`](?=[^\s\"'`])|\{(?=\w)|\\\n(?=\S))")
_APART = re.compile(r"(?:[;&|\n(){}`\"'!]|::)+")
_JOINED_TEXT = re.compile(r"\A(?:-[A-Za-z](?=[^-])|--[\w-]+=)")


def _wipes(given: Sequence[str]) -> str | None:
    """Why one command, as its words, is on the catastrophic list."""
    name, rest = program_name(given[0]), given[1:]
    if name in _DELETE_VERBS:
        if _takes_the_folder(rest) and any(map(_ROOT.fullmatch, rest)):
            return "deletes the system root, a whole drive or the home folder"
    elif _FORMATS_A_DISK.fullmatch(name):
        return "formats a disk"
    elif name in ("format", "format.com"):
        if any(map(_FORMAT_THIS.fullmatch, rest)):
            return "formats a drive"
    elif name == "diskpart":
        return "repartitions disks"
    elif name == "dd" and any(_DISK.match(word[3:]) for word in rest if word.startswith("of=")):
        return _WRITES_A_DISK
    return None


def _named(text: str) -> list[str]:
    """What a text names of the catastrophic list, wherever it is in it."""
    found = [why for pattern, why in _IN_A_TEXT for _ in pattern.finditer(text)]

    def opens(quote: re.Match[str]) -> str:
        if len(quote[0]) > 1 or quote[0] == "{":
            return ""
        line = text.rfind("\n", 0, quote.start()) + 1
        return quote[0] if text.count(quote[0], line, quote.start()) % 2 else ""

    for piece in _APART.split(_OPENS_IN_A_PATH.sub(opens, text)):
        given = piece.split()
        seen: set[str] = set()
        for index, word in enumerate(given):
            word = word.rpartition("=")[2]  # GIT_PAGER=mkfs
            name = program_name(word)
            if name in seen or not (
                name in _DELETE_VERBS
                or name in ("format", "format.com", "diskpart", "dd")
                or _FORMATS_A_DISK.fullmatch(name)
            ):
                continue
            seen.add(name)  # what follows a second one was already looked at
            if why := _wipes([word, *given[index + 1 :]]):
                found.append(why)
                break
    return found


def catastrophic(command: str, shell: str | None = None, hops: int = 0) -> str | None:
    """Why `command` is on the catastrophic list, or None. A search, a commit
    message or a note that only names one of those commands is not. `hops`: the
    machines it goes through."""
    if hops > 3:
        return next(iter(_named(command)), None)
    lines = readings(*_as_read(command, shell))
    there = dict.fromkeys(_payload(each) for line in lines for each in line.commands)
    return next((why for line in lines if (why := _destroys(command, line))), None) or next(
        (why for text in there if text and (why := catastrophic(text, hops=hops + 1))), None
    )


def _destroys(command: str, line: CommandLine) -> str | None:
    written = list(line.outputs)
    for each in line.commands:
        if each.program in _WRITE_VERBS:
            written += _paths(each)[0]
        if each.program and (why := _wipes(each.words[each.at :])):
            return why
    if any(map(_DISK.match, written)):
        return _WRITES_A_DISK
    # And whatever else the text names has to be only text in it: a word of a
    # command that runs none of its words, a comment, a document.
    left = Counter(_named(command or ""))
    if not left:
        return None
    if not line.closed:
        return next(iter(left))
    # `ssh host "$x"`: what runs over there is not in the text.
    only_text = all(_takes_text(each) and "$" not in _payload(each) for each in line.commands)
    for each in line.commands:
        said = [
            *_named(_as_text(each.words)),
            *(why for text in each.reads for why in _named(text)),
        ]
        if not said:
            continue
        # `GIT_PAGER="..." git log`; or its text goes on to another command.
        runs = bool(each.program) and bool(_named(_as_text(each.words[: each.at])))
        passes = each.passes or not each.program or each.program in ("for", "select")
        if runs or not _takes_text(each) or (passes and not only_text):
            return said[0]
        left.subtract(said)
    for text in (*line.comments, *line.inputs, *line.outputs):
        left.subtract(_named(text))
    return next((why for why, times in left.items() if times > 0), None)


def _as_text(given: Sequence[str]) -> str:
    """The words of a command as one text, a quoted one apart from the others
    and from the option before it (`-m"..."`)."""
    return " ".join(
        "\n" + _JOINED_TEXT.sub(r"\g<0>\n", word) + "\n" if " " in word else word for word in given
    )


# Commands that take their words as text or as names, next to the readers of
# read_only_commands: they never run them.
_TEXT_COMMANDS = frozenset(
    {
        "cd",
        "chdir",
        "pushd",
        "popd",
        "set-location",
        "printf",
        "write-output",
        "write-host",
        "man",
        "get-help",
        "get-command",
        "gcm",
        "true",
        "test",
        "[",
        "[[",
        "for",
        "select",
        "case",
        "sleep",
        "sed",
        "awk",
        "uniq",
        "comm",
        "jq",
        "more",
        "curl",
        "chmod",
        "apropos",
        "whatis",
        "where-object",
        "?",
        "foreach-object",
        "%",
        "out-null",
        "out-string",
        "tee",
        "tee-object",
        "set-content",
        "add-content",
        "out-file",
    }
)
_TEXT_VERBS = {
    "git": frozenset(
        {
            "add",
            "blame",
            "branch",
            "checkout",
            "cherry-pick",
            "commit",
            "describe",
            "diff",
            "fetch",
            "grep",
            "log",
            "ls-files",
            "merge",
            "mv",
            "pull",
            "push",
            "restore",
            "rev-parse",
            "revert",
            "rm",
            "shortlog",
            "show",
            "stash",
            "status",
            "switch",
            "tag",
            "worktree",
        }
    ),
    "gh": frozenset(
        {
            "api",
            "gist",
            "issue",
            "label",
            "pr",
            "project",
            "release",
            "repo",
            "run",
            "search",
            "workflow",
        }
    ),
}
# Options of those that name a program to run.
_GIT_RUNS = re.compile(
    r"-[A-Za-z]*O.*|-c|--(?:op|ex|textc|upl|rece|config-env).*|ext::.*", re.DOTALL
)
_RUNS_A_PROGRAM = {
    "git": _GIT_RUNS,
    "gh": _GIT_RUNS,  # it gives git what follows `--`
    "man": re.compile(r"-[a-zA-Z]*[PH].*|--(?:pa|ht).*", re.DOTALL),
    # `-o ProxyCommand=...`, `-o "LocalCommand ..."`.
    "ssh": re.compile(r".*\wcommand\b.*", re.DOTALL | re.IGNORECASE),
    # `s/a/b/e`, `1e ls`.
    "sed": re.compile(r"(?!-\w*$)(?:.*\W)?[gpiImM\d]*e[gpiImM\d]*(?:[\s;}].*)?", re.DOTALL),
    "awk": re.compile(r"(?!-F).*(?:system|getline|\|.).*", re.DOTALL),
}


def _takes_text(command: Command) -> bool:
    """Whether it takes its words as text, so naming a command there runs
    nothing. Anything this does not know may run them."""
    if not command.program or is_reader(command.words[command.at :]):
        return True
    program, given = command.words[command.at].lower().removesuffix(".exe"), command.given
    runs = _RUNS_A_PROGRAM.get(program)
    if runs is not None and any(map(runs.fullmatch, given)):
        return False
    if program in _TEXT_VERBS:
        rest = _git_words(given) if program == "git" else given
        return bool(rest) and rest[0] in _TEXT_VERBS[program]
    if program == "command":
        return given[:1] in (("-v",), ("-V",))
    # What ssh runs over there is looked at on its own; a test runner looks
    # for the tests with that name, and `rm`, `mv`... take names of files.
    return (
        program == "ssh"
        # `%` is one only in PowerShell: `xargs -I% sh -c %`.
        or (program in _TEXT_COMMANDS and not (command.shell == "sh" and program in "%?"))
        or program in _WRITE_VERBS
        or _test_runner(command) is not None
    )


def _git_words(given: Sequence[str]) -> Sequence[str]:
    """What git is asked, from its verb on: without `-C folder`, `--no-pager`..."""
    at = 0
    while at < len(given) and given[at].startswith("-"):
        at += 2 if given[at] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return given[at:]


#: `ssh.run` gives its script as it is, on another machine: `ssh host 'script`.
REMOTE_SCRIPT = "ssh"


def _as_read(command: str, shell: str | None) -> tuple[str, str | None]:
    """What runs, here or on the machine `ssh.run` goes to, and what reads it."""
    if shell == REMOTE_SCRIPT:
        return (command or "").partition("'")[2], None
    return command or "", shell


def _read(command: str, shell: str | None) -> CommandLine:
    return read_line(*_as_read(command, shell))


# Those that take code of their own, and the options they take it in.
_INTERPRETER = re.compile(r"python[\d.]*|py|node|tsx|deno|bun|perl|ruby|php|lua")
_CODE = re.compile(r"-[A-Za-z]{0,3}[cepr]|--(?:eval|print)")
_JOINED_CODE = re.compile(r"-[cepr].|--(?:eval|print)=")
# And those that run what they are given on another machine.
_ELSEWHERE = frozenset({"ssh", "docker", "podman", "nerdctl", "kubectl", "lxc", "vagrant", "adb"})


def _may_run(command: Command) -> list[str]:
    """The texts that a command is given and may run, for all this knows."""
    if not command.program:
        return []
    values = [word.partition("=")[2] for word in command.words[: command.at]]
    given, reads = list(command.given), command.reads
    if _takes_text(command) or command.program in _ELSEWHERE:
        given, reads = [], ()
    elif any(_INTERPRETER.fullmatch(program_name(word)) for word in (command.program, *given)):
        after = zip(("", *given), given, strict=False)
        given = [
            word
            for before, word in after
            if not (_CODE.fullmatch(before) or _JOINED_CODE.match(word))
        ]
        reads = ()
    return [
        *(_JOINED_TEXT.sub("", text) for text in (*values, *given) if " " in text.strip()),
        *reads,
    ]


def _all_it_may_run(command: str, shell: str | None) -> CommandLine:
    """The commands of a line, with those in the texts that a program is given
    and may run: `git rebase --exec "..."`, `hyperfine "..."`, `make -f - <<EOF`."""
    line = _read(command, shell)
    texts = dict.fromkeys(text for each in line.commands for text in _may_run(each))
    found = [pieces(text) for text in texts]
    return replace(
        line,
        commands=(*line.commands, *(command for each in found for command in each.commands)),
        outputs=(*line.outputs, *(name for each in found for name in each.outputs)),
    )


# Choices: hard-list asks never offer a lasting grant.
CHOICES_HARD = ("deny", "allow_once")
CHOICES_SESSION = ("deny", "allow_once", "allow_session")
CHOICES_LASTING = ("deny", "allow_once", "allow_session", "allow_project")


# System secrets: what a prompt injection would want to steal. Project
# config (.env, credentials.json) is the owner's everyday work and is not
# here; is_sensitive_file still hides those from previews and snapshots.
_PRIVATE_KEY = re.compile(
    r"(\.pem$|\.p12$|\.pfx$|\.ppk$|\.key$|(^|[\\/])id_(rsa|dsa|ecdsa|ed25519)(\.[^\\/]*)?$)",
    re.IGNORECASE,
)
_SECRET_FILE_NAMES = frozenset(
    {".netrc", "_netrc", ".git-credentials", ".npmrc", ".pypirc", ".pgpass"}
)
_SECRET_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"})
_SECRET_PATH_FRAGMENTS = (
    "/.config/gcloud/",
    "/google/chrome/user data/",
    "/microsoft/edge/user data/",
    "/bravesoftware/brave-browser/user data/",
    "/mozilla/firefox/profiles/",
    "/.mozilla/firefox/",
    "/.config/google-chrome/",
    "/microsoft/credentials/",
    "/microsoft/protect/",
    "/microsoft/vault/",
    "/library/keychains/",
)


def is_system_secret(path: Path) -> bool:
    """SSH/GPG/cloud keys and OS or browser credential stores."""
    text = "/" + str(path).replace("\\", "/").lower().lstrip("/") + "/"
    if path.name.lower() in _SECRET_FILE_NAMES or _PRIVATE_KEY.search(path.name):
        return True
    if any(part.lower() in _SECRET_DIRS for part in path.parts[:-1]):
        return True
    return any(fragment in text for fragment in _SECRET_PATH_FRAGMENTS)


_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")
_LOCAL_NETWORKS = tuple(
    __import__("ipaddress").ip_network(block)
    for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)


def is_local_host(host: str | None) -> bool:
    """Loopback, private LAN and single-label names (ssh aliases, NetBIOS)."""
    import ipaddress

    if not host:
        return False
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES) or "." not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback or address.is_link_local:
        return True
    # RFC 1918, IPv6 ULA and 100.64/10 (Tailscale/CGNAT overlays). Not
    # `is_private`, which also covers documentation ranges.
    return any(
        address in network for network in _LOCAL_NETWORKS if network.version == address.version
    )


# Shell commands that send data out (a body, a form, an upload).
# curl's one-letter options are case-sensitive: `-f` (fail on errors) is not
# `-F` (send a form), nor is `-D` (save headers) `-d` (send data). Program
# names and long options are not (plan 0.4.0 v2, V2-2).
_SHELL_SENDS = re.compile(
    r"\b((?i:curl)\b[^|;&]*\s(-d|(?i:--data)[\w-]*|-F|(?i:--form)|-T|(?i:--upload-file)"
    r"|-X\s*(?i:POST|PUT|PATCH|DELETE))\b"
    r"|(?i:wget\b[^|;&]*\s--post-(data|file))\b"
    r"|(?i:(invoke-webrequest|invoke-restmethod|iwr|irm)\b[^|;&]*-method\s+(post|put|patch|delete))\b"
    r"|(?i:scp)\s|(?i:rsync)\s[^|;&]*\S+:)",
)


def shell_sends_data(command: str) -> bool:
    return bool(_SHELL_SENDS.search(command or ""))


def foreign_content(scope: SessionScope, origin: str) -> bool:
    """This turn read external content from somewhere other than `origin`.

    Same connector, same destination (C5): what came from a connector going
    back to that connector is not a new destination. Without known origins
    the content counts as foreign (a caller that only set the flag).
    """
    if not scope.external_content:
        return False
    if not scope.external_origins:
        return True
    return any(seen != origin for seen in scope.external_origins)


def is_sensitive_file(path: Path) -> bool:
    name = path.name
    return bool(SENSITIVE_FILE.search(name)) or bool(SENSITIVE_FILE.search(str(path)))


def _inside_any(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root.resolve() or root.resolve() in path.parents for root in roots)


#: What separates the pieces of a command that may be paths: blanks, quotes,
#: shell operators, brackets, commas and `=` (so `--out=../x` and the path in
#: `python -c "open('../x')"` are pieces of their own).
_PIECES = re.compile(r"""[\s'"`;|&<>(){}\[\],=]+""")


_QUOTED = re.compile(r""""([^"]*)"|'([^']*)'""")


def _looks_path(piece: str) -> bool:
    if "://" in piece or piece.startswith(("//", "\\\\")):
        return False  # a URL or a network share: not this machine's folders
    return (
        "/" in piece or "\\" in piece or piece in (".", "..") or piece.startswith(("~", "$", "%"))
    )


def _expand(piece: str) -> str:
    if piece.lower().startswith("$env:"):
        piece = "$" + piece[5:]  # PowerShell's $env:NAME
    return os.path.expanduser(os.path.expandvars(piece))


def engine_home_targets(command: str, scope: SessionScope) -> list[Path]:
    """The places in Rinari's home a shell command names, as resolved paths.

    The folder it runs in counts, and so does every piece of it that reads
    as a path, quoted or not, resolved against that folder with ~ and
    variables expanded. What a command builds at run time (a path put
    together from pieces, encoded, read from a file, or a script written
    first and run after) cannot be seen in its text: this check stops a
    direct reach and is no substitute for an operating-system sandbox.
    """
    home = scope.engine_home
    if home is None:
        return []
    home = home.resolve()
    base = Path(scope.command_cwd if scope.command_cwd is not None else scope.cwd)
    found: list[Path] = []

    def note(raw: str | Path) -> None:
        try:
            candidate = Path(raw)
            path = (candidate if candidate.is_absolute() else base / candidate).resolve()
        except (OSError, RuntimeError, ValueError):
            return
        if (path == home or home in path.parents) and path not in found:
            found.append(path)

    note(base)
    text = "\n".join((*scope.command_env, command or ""))
    # A quoted path may hold blanks: the whole quote is a piece too.
    quoted = [a or b for a, b in _QUOTED.findall(text)]
    for piece in [*quoted, *_PIECES.split(text)]:
        piece = piece.strip()
        if piece and _looks_path(piece):
            note(_expand(piece))
            if "\\" in piece and os.sep == "/":
                # A Windows-style path names the same place wherever the
                # command ends up running (Git Bash, WSL, a script).
                note(_expand(piece.replace("\\", "/")))
    return found


# `--force`, `--force-with-lease`, `-fu`, `+main`.
_FORCED_PUSH = re.compile(r"--force.*|-[a-zA-Z]*f[a-zA-Z]*|\+.+")


def classify_git_remote(command: str, shell: str | None = None) -> str | None:
    """Return 'force' | 'remote' if any of its commands mutates a remote.

    One that merely mentions `git push` does not (echo git push, a commit
    message).
    """
    found = None
    for each in _all_it_may_run(command or "", shell).commands:
        asked = _git_words(each.given) if each.program == "git" else ()
        if asked[:1] != ("push",):
            continue
        if any(map(_FORCED_PUSH.fullmatch, asked)):
            return "force"
        found = "remote"
    return found


# Commands that write the paths they name, with their aliases in each shell.
_COPY_VERBS = frozenset({"cp", "copy", "xcopy", "robocopy", "copy-item", "cpi"})
_DELETE_VERBS = frozenset({"rm", "del", "erase", "rd", "rmdir", "remove-item", "ri"})
_WRITE_VERBS = (
    _COPY_VERBS
    | _DELETE_VERBS
    | frozenset({"mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni"})
    | frozenset({"mkdir", "md", "new-item", "ni", "touch", "install", "tee", "tee-object"})
    | frozenset({"set-content", "add-content", "ac", "out-file"})
)
# Of those, the ones that are given what they write too, and the options (or
# how they begin) that take something else than a path.
_CONTENT_VERBS = frozenset({"set-content", "add-content", "ac", "out-file", "new-item", "ni"})
_NO_PATHS = (
    " credential delimiter encoding erroraction exclude filter include inputobject itemtype name"
    " stream target type value width"
)
# PowerShell takes `-Path:C:\x` too.
_JOINED_VALUE = re.compile(r"(-[A-Za-z]+):(.+)", re.DOTALL)
# cmd.exe verbs take /switches (move /y, del /q, robocopy /mir): not paths.
_CMD_SWITCHES = {
    **dict.fromkeys(
        ("copy", "move", "ren", "rename", "del", "erase", "md", "rd", "rmdir", "mkdir"),
        re.compile(r"/[A-Za-z?]{1,2}"),
    ),
    **dict.fromkeys(("xcopy", "robocopy"), re.compile(r"/[A-Za-z?]+(?::.*)?")),
}


def _paths(command: Command) -> tuple[list[str], list[str]]:
    """The paths that one of the commands above changes, and the others."""
    program, given = command.program, list(command.given)
    # `/x` is a path for a POSIX shell, and never one for cmd's own verbs.
    switch = _CMD_SWITCHES.get(program) if command.shell != "sh" else None
    if switch is not None and command.shell == "cmd":
        switch = re.compile(r"/.*", re.DOTALL)
    elif command.shell not in ("sh", "cmd"):
        joined = (_JOINED_VALUE.fullmatch(token) for token in given)
        given = [
            part
            for token, found in zip(given, joined, strict=True)
            for part in (found.groups() if found else (token,))
        ]
    if program in _CONTENT_VERBS:
        return _content_paths(program, given), []
    arguments = [
        token
        for token in given
        if not token.startswith("-") and not (switch and switch.fullmatch(token))
    ]
    if program not in _COPY_VERBS:
        return arguments, []
    if program == "robocopy" and any(token.lower() == "/l" for token in given):
        return [], arguments  # it only lists them
    if command.shell == "powershell" and program in ("cp", "copy", "cpi"):
        program = "copy-item"
    written = _copy_destination(program, given, arguments)
    return written, [token for token in arguments if token not in written]


def _content_paths(program: str, given: list[str]) -> list[str]:
    """`Set-Content path text`: the text is no path."""
    named: list[str] = []
    others: list[str] = []
    option, has_text = "", False
    for token in given:
        if re.match(r"-[A-Za-z]", token):
            option = token[1:].lower()
            continue
        if option and f" {option}" in _NO_PATHS:
            has_text = has_text or option[0] in "iv"
        elif option in ("path", "literalpath", "filepath"):
            named.append(token)
        else:
            others.append(token)
        option = ""
    if program not in ("new-item", "ni") and not has_text and len(named) + len(others) > 1:
        others = others[:-1]
    return named + others


def _copy_destination(verb: str, raw: list[str], positional: list[str]) -> list[str]:
    """The path a copy writes: `-Destination`/`-t` when named, robocopy's
    second argument, else the last one. Its sources are only read; moving
    changes both, so `move`/`mv` keep every path (plan 0.4.0 v2, V2-2)."""
    for index, token in enumerate(raw):
        lowered = token.lower()
        if (
            lowered in ("-t", "--target-directory") or re.fullmatch(r"-des\w*", lowered)
        ) and index + 1 < len(raw):
            return [raw[index + 1]]
        if lowered.startswith("--target-directory="):
            return [token.split("=", 1)[1]]
    if verb == "robocopy":
        return positional[1:2]
    if verb in ("copy-item", "cpi") and (written := _second_argument(raw)):
        return written
    return positional[-1:]


def _second_argument(given: list[str]) -> list[str]:
    """What `Copy-Item a, b c` is given after its sources, which are one."""
    found: list[str] = []
    option = ""
    for token in given:
        if re.match(r"-[A-Za-z]", token):
            option = token[1:].lower()
            continue
        if not isinstance(token, ListItem) and not (option and f" {option}" in _NO_PATHS):
            found.append(token)
        option = ""
    return found[1:2]


def _local_part(command: str) -> str:
    """What runs here: a quoted `ssh host "..."` payload runs remotely."""
    match = re.match(r"^\s*ssh\b[^\"']*", command)
    return match.group(0) if match else command


def _is_inspection(command: str, shell: str | None = None) -> bool:
    """It changes nothing, so it runs without asking also in a folder outside
    the workspace."""
    lists = {("git", "branch"), ("git", "remote")}
    line = _read(command, shell)
    return (
        line.plain
        and not line.outputs
        and bool(line.commands)
        and all(
            is_reader(each.words)
            or (each.words[:2] in lists and all(word.startswith("-") for word in each.words[2:]))
            for each in line.commands
        )
    )


# rm's own one-letter options: `-rf`, `-fr`, `-Rv` are clusters of them, while
# a PowerShell parameter (`-Force`) is a word.
_RM_FLAGS = frozenset("rRfivdI")


def _takes_the_folder(options: Sequence[str]) -> bool:
    """A delete that takes a whole folder with it: `rm -r`, `rmdir /s`,
    `rd /s`, `del /s`, `Remove-Item -Recurse` (and its `rm`/`ri` aliases)."""
    for token in options:
        lowered = token.lower()
        if lowered in ("/s", "--recursive", "-r") or lowered.startswith("-rec"):
            return True
        if (
            re.fullmatch(r"-[A-Za-z]{2,5}", token)
            and set(token[1:]) <= _RM_FLAGS
            and set(token[1:]) & {"r", "R"}
        ):
            return True
    return False


# Test runners whose runs a read-only session can allow for the session as a
# whole (one answer per runner, not per exact command line).
_PYTHONS = frozenset({"python", "python3", "py"})
_PACKAGE_MANAGERS = frozenset({"npm", "yarn", "pnpm"})
_BUILD_TOOLS = frozenset({"mvn", "mvnw", "gradle", "gradlew"})


# Options of theirs that name another program to run.
_RUNS_WITH = re.compile(r"--?[\w.-]*(?:command|exec|launcher|runner|shell|tool)")


def detect_test_runner(command: str, shell: str | None = None) -> str | None:
    """The test runner a single, unchained command runs (`pytest`,
    `npm test`, `cargo test`...), or None."""
    line = read_line(command, shell)
    # Read by several shells it is one command all the same, but for its `\`.
    said = {tuple(word.replace("\\", "") for word in each.words) for each in line.commands}
    if not line.plain or line.outputs or len(said) != 1:
        return None
    return next(filter(None, map(_test_runner, line.commands)), None)


def _test_runner(command: Command) -> str | None:
    if not all(map(ASSIGNMENT.match, command.words[: command.at])):
        return None  # only FOO=1 pytest
    program, rest = command.program, [token.lower() for token in command.given]
    asked = [token for token in rest if not token.startswith("-")]
    if any(map(_RUNS_WITH.match, rest)) or (program == "cargo" and "--config" in " ".join(rest)):
        return None
    runner = None
    if program in _PYTHONS:
        runner = "pytest" if _python_module(command.given) == "pytest" else None
    elif program == "pytest" or (program == "uv" and asked[:2] == ["run", "pytest"]):
        runner = "pytest"
    elif program in _PACKAGE_MANAGERS and (asked[:1] == ["test"] or asked[:2] == ["run", "test"]):
        runner = f"{program} test"
    elif (program == "npx" and asked[:2] == ["vitest", "run"]) or (
        program == "vitest" and asked[:1] == ["run"]
    ):
        runner = "vitest"
    elif program in {"cargo", "go", "dotnet"} and asked[:1] == ["test"]:
        runner = f"{program} test"
    elif program in _BUILD_TOOLS and asked[:1] == ["test"]:
        runner = f"{program.removesuffix('w')} test"
    # pytest deletes the folder given as --basetemp: that run is asked alone.
    if runner == "pytest" and any(token.startswith("--basetemp") for token in rest):
        return None
    return runner


def _python_module(given: Sequence[str]) -> str:
    """The module `python -X utf8 -m pytest` runs; none for a script or `-c`."""
    at = 0
    while at < len(given) and given[at].startswith("-") and given[at][:2] not in ("-c", "-m"):
        at += 2 if given[at] in ("-X", "-W") else 1
    if given[at : at + 1] and given[at].startswith("-m"):
        return given[at][2:] or "".join(given[at + 1 : at + 2])
    return ""


# ssh options that take a value (`ssh -p 22 -i key host cmd`): the host is the
# first token that is neither an option nor the value of one.
_SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_REMOTE_PATH = re.compile(r"^(?:[\w.-]+@)?[\w.-]+:")


@dataclass(frozen=True, slots=True)
class RemoteAction:
    """A command that reaches another machine (plan 0.4.0 v2, V2-7)."""

    kind: str  # "exec" (ssh with a command or a login) | "send" | "fetch" (scp, rsync)
    host: str
    payload: str = ""  # what runs over there, for `exec`


def remote_actions(command: str, shell: str | None = None) -> list[RemoteAction]:
    """What in `command` runs on, or copies to or from, another machine.

    The local analysis only sees `ssh host`: the payload runs over there and
    `scp` moves files between machines, so neither is a local command in the
    workspace. A command that cannot be read but names ssh, scp or rsync still
    counts, with an unknown host.
    """
    if shell == REMOTE_SCRIPT:
        start, _, script = command.partition("'")
        return [RemoteAction("exec", start.removeprefix("ssh").strip() or "?", script)]
    line = _all_it_may_run(command or "", shell)
    if not line.closed:
        if re.search(r"(?:^|[\s;&|\\/])(?:ssh|scp|rsync)(?:\.exe)?\s", command or "", re.I):
            return [RemoteAction("exec", "?", command)]
        return []
    return list(filter(None, dict.fromkeys(map(_remote_action, line.commands))))


def _payload(command: Command) -> str:
    """What `ssh host ...` runs over there."""
    action = _remote_action(command) if command.program == "ssh" else None
    return action.payload if action is not None else ""


def _remote_action(command: Command) -> RemoteAction | None:
    program, given = command.program, command.given
    if program == "ssh":
        index = 0
        while index < len(given):
            token = given[index]
            if token == "--":
                index += 1
                break
            if token.startswith("-") and len(token) > 1:
                if token[-1] in _SSH_VALUE_OPTIONS and len(token) == 2:
                    index += 1  # its value is the next token
                index += 1
                continue
            break
        if index < len(given):
            payload = " ".join(given[index + 1 :])
            if command.reads:  # `ssh host <<EOF`: what it reads goes there too
                end = "WHAT IT READS"
                said = (text.rstrip("\n") for text in command.reads)
                payload = "\n".join([f"{payload or 'sh'} <<'{end}'", *said, end])
            return RemoteAction("exec", given[index], payload)
    elif program in {"scp", "rsync"}:
        paths = [token for token in given if not token.startswith("-")]
        if not paths:
            return None
        target = paths[-1]
        if _REMOTE_PATH.match(target) and not re.match(r"^[A-Za-z]:[\\/]", target):
            return RemoteAction("send", target.split(":", 1)[0])
        for source in paths[:-1]:
            if _REMOTE_PATH.match(source) and not re.match(r"^[A-Za-z]:[\\/]", source):
                return RemoteAction("fetch", source.split(":", 1)[0])
    return None


_HOME_PREFIX = re.compile(
    r"^(?:~|\$HOME|\$\{HOME\}|\$env:USERPROFILE|%USERPROFILE%)(?=[\\/]|$)", re.I
)


#: A write target the shell expands into something the classifier cannot read:
#: a variable, a command or an expression can name any folder.
_UNREADABLE_TARGET = re.compile(r"[$`]|%[^%\s]+%")

#: A pattern (`a|b`) or a script, not the name of a file.
_SCRIPT_TEXT = re.compile(r"[|\n]")


def _home_expanded(value: str, scope: SessionScope) -> str:
    """`~`, `$HOME`, `$env:USERPROFILE` and `%USERPROFILE%` as the owner's home."""
    match = _HOME_PREFIX.match(value)
    if match is None:
        return value
    home = scope.user_home if scope.user_home is not None else Path.home()
    return str(home) + value[match.end() :]


# No system opens a longer path.
_LONGEST_PATH = 4096


def _leads_to(path: Path, places: Sequence[Path] = ()) -> tuple[Path, bool]:
    """Where a path leads, and whether the disk said so: a text too long to be
    a path is not worth asking about each folder in it."""
    if os.name == "nt":  # which takes `.` and `..` out before it looks
        path = Path(os.path.abspath(path))
        # Another machine, unless one of these `places` is there: Windows would
        # go out to look for it, and `taskkill //PID 1` looks like one.
        share = path.drive.lower()
        machine = share[:2] == "\\\\" and share[2:3] not in ("?", ".")
        if machine and all(share != each.drive.lower() for each in places):
            return path, True
    if len(str(path)) > _LONGEST_PATH:
        return Path(os.path.abspath(path)), False
    return path.resolve(), True


def classify_shell_risk(command: str, scope: SessionScope) -> ShellRisk:
    """Recognise obvious filesystem mutation targets across common shells."""

    shell = scope.command_shell
    remote = classify_git_remote(command, shell)
    # Each command of the line: `a && cp x C:\out`, a second line, what a
    # shell or a program that may run it is given. Never what is only text in
    # it, nor what runs on another machine.
    line = CommandLine() if shell == REMOTE_SCRIPT else _all_it_may_run(command or "", shell)
    mutation = bool(line.outputs)
    destructive = recursive = False
    # In order, each once: what it writes, and what it only reads.
    candidates = dict.fromkeys(line.outputs)
    reads = dict.fromkeys(line.inputs)
    deleted: set[str] = set()
    for each in line.commands:
        if each.program not in _WRITE_VERBS:
            continue
        mutation = True
        # The sources of a copy are only read: still checked for secrets and
        # private data, never counted as writes outside.
        written, others = _paths(each)
        reads.update(dict.fromkeys(others))
        if each.program in _DELETE_VERBS:
            destructive = True
            recursive = recursive or _takes_the_folder(each.given)
            deleted.update(written)
        candidates.update(dict.fromkeys(written))
    # What every command reads is checked for secrets too: `cat ~/.ssh/id_rsa`
    # or `type %USERPROFILE%\.ssh\id_rsa` read a key without writing anything,
    # and only the paths of writing commands were looked at (found with the
    # read-only classifier, audit 2026-11 D1). In the whole text, a script
    # that another program is given included.
    pieces = [words(piece)[1:] for piece in re.split(r"[;&|]+", _local_part(command or ""))]
    # And as each command here is given them: a word with a bar or more than
    # one line is a pattern or a script, not a path.
    pieces += [
        [word for word in each.words[each.at + 1 :] if not _SCRIPT_TEXT.search(word)]
        for each in line.commands
        if each.program != "ssh"
    ]
    # And what its variables hold: `cat "$KEY"`.
    pieces += [words(each.partition("=")[2]) for each in scope.command_env]
    for piece in pieces:
        reads.update(dict.fromkeys(token for token in piece if not token.startswith("-")))
    if shell is None and os.sep == "\\":
        # A POSIX shell takes `C:\x` for `C:x`: that is no other path.
        for path in [path for path in candidates if "\\" in path]:
            candidates.pop(path.replace("\\", ""), None)
    external: list[str] = []
    external_deletes: list[str] = []
    folders: list[str] = []
    unbound = False
    grant_home = scope.user_home if scope.user_home is not None else Path.home()
    root = scope.root.resolve() if scope.root is not None else None
    home = scope.user_home.resolve() if scope.user_home is not None else None
    if root is not None and root == home:
        root = None  # a chat opened at $HOME has no implicit workspace
    # Where it may write, and what it may not touch.
    allowed = [each for extra in scope.extra_roots if (each := extra.resolve()) != home]
    allowed += [root] if root is not None else []
    hidden = [each.resolve() for each in scope.private_roots]
    base = scope.cwd
    if scope.command_cwd is not None:
        base = scope.command_cwd  # relative paths are relative to where it runs
    elif scope.root is not None and scope.kind == "PROJECT":
        base = scope.root
    sensitive = False
    private = False
    for raw, writes in [
        *((item, True) for item in candidates),
        *((item, False) for item in reads if item not in candidates),
    ]:
        value = _home_expanded(raw.strip().rstrip(",)"), scope)
        if value in ("", "-") or NOT_A_FILE.fullmatch(value):
            continue
        if writes and _UNREADABLE_TARGET.search(value):
            unbound = True
        if value.startswith("~"):
            value = str(Path(value).expanduser())
        looks_path = (
            value.startswith((".", "/", "\\", "~"))
            or bool(re.match(r"^[A-Za-z]:[\\/]", value))
            or "/" in value
            or "\\" in value
        )
        if not looks_path:
            continue
        try:
            resolved, known = _leads_to(base / value, (*allowed, *hidden))
        except (OSError, RuntimeError, ValueError):
            continue
        sensitive = sensitive or is_system_secret(resolved)
        private = private or any(resolved.is_relative_to(each) for each in hidden)
        if writes and not (known and any(resolved.is_relative_to(each) for each in allowed)):
            rendered = str(resolved)
            if rendered not in external:
                external.append(rendered)
            if raw in deleted and rendered not in external_deletes:
                external_deletes.append(rendered)
            try:
                directory = value.endswith(("/", "\\")) or resolved.is_dir()
            except OSError:
                directory = False
            folder = grant_folder(resolved, directory, grant_home) if known else None
            if folder is None:
                unbound = True
            elif str(folder) not in folders:
                folders.append(str(folder))
    return ShellRisk(
        local_mutation=mutation,
        external_path_targets=tuple(external),
        external_deletes=tuple(external_deletes),
        write_folders=tuple(sorted(folders)),
        unbound_writes=unbound,
        remote_git_mutation=remote is not None,
        destructive=destructive,
        recursive_delete=recursive,
        sensitive_target=sensitive,
        private_target=private,
        confidence="high" if mutation and candidates else "low",
    )


#: Cost bases a service declares (images/connectors.py `CostEstimate.basis`)
#: that mean no money is spent per use.
NO_EXTRA_COST = frozenset({"included", "local"})


#: What a channel binding can grant (tools.native.channel.CAPABILITIES).
#: What a read-only refusal says (G-6): the profile, what it blocks, how to change it.
_READ_ONLY_SAYS = (
    "This conversation is read-only, so it cannot {what}. The owner can change its "
    "permissions (for an agent: its card, «Permisos»)."
)

_CHANNEL_CAPABILITIES = frozenset(
    {
        "channel.send_attachment",
        "channel.reply",
        "channel.delivery_get",
        "channel.info",
        "channel.send",
        "channel.edit",
        "channel.react",
        "channel.poll",
    }
)


class PolicyEngine:
    def __init__(self, *, network: NetworkPolicy | None = None) -> None:
        from rinari.policy.network import NetworkPolicy  # local: avoid import cycle

        # Default is the safe mode ("ask"): a plain PolicyEngine() without a
        # configured policy still gates network tools behind approval.
        self._network = network if network is not None else NetworkPolicy()

    @property
    def network_policy(self) -> NetworkPolicy:
        return self._network

    def decide(
        self,
        capability: str,
        scope: SessionScope,
        *,
        path: str | Path | None = None,
        command: str | None = None,
        host: str | None = None,
        risk: str = "low",
        risk_class: str = "none",
        target: str | None = None,
        network_mode: str = "read",
        cost_basis: str | None = None,
        mcp: McpToolFacts | None = None,
    ) -> PolicyDecision:
        guarded = self._engine_home(scope, capability, path, command)
        if guarded is not None:
            return guarded
        read_only = scope.profile is PermissionProfile.READ_ONLY
        if read_only and capability == CAPABILITY_SHELL:
            # Listing, reading, searching and counting, chained or piped, in
            # any shell, git's own read verbs included (audit 2026-11 D1: 12 of
            # 16 approvals of a review were `dir`, `type`, `rg`, and another
            # one asked 12 times for `git status`). It fails toward asking, and
            # a secret, the Engine's own files or another folder are still
            # asked.
            if (
                reads_only(command or "", scope.command_shell)
                and not scope.command_env
                and self._command_cwd_outside(scope) is None
            ):
                shell_risk = classify_shell_risk(command or "", scope)
                if not (
                    shell_risk.sensitive_target
                    or shell_risk.private_target
                    or shell_risk.local_mutation
                    or shell_risk.destructive
                    or remote_actions(command or "", scope.command_shell)
                ):
                    return self._allow(
                        capability,
                        "read-only: the command only reads",
                        risk,
                        risk_class,
                        command,
                    )
            # Anything else could change files, so it is asked. The answer can
            # hold for this exact command in this session, unless the command
            # is one that is asked every time anyway (hard list, deletes).
            usual = self.decide(
                capability,
                replace(scope, profile=PermissionProfile.WORKSPACE),
                path=path,
                command=command,
                risk=risk,
                risk_class=risk_class,
                target=target,
            )
            if usual.action is PolicyAction.DENY:
                # The catastrophic list and private restoration data are
                # refused in every mode: read-only never offers them.
                return usual
            hard = usual.action is PolicyAction.ASK and not usual.reusable
            runner = detect_test_runner(command or "", scope.command_shell)
            if (
                runner is not None
                and usual.action is PolicyAction.ALLOW
                and self._command_cwd_outside(scope) is None
            ):
                # A review runs the project's tests again and again with other
                # arguments: the session answer covers this runner's runs, not
                # only this exact line. The first run is still asked.
                return self._ask(
                    capability,
                    f"read-only mode: running the tests ({runner}) could change files",
                    target=command,
                    risk=risk,
                    risk_class=risk_class,
                    rule_id=f"read_only_tests:{runner}",
                    choices=CHOICES_SESSION,
                )
            return self._ask(
                capability,
                "read-only mode: a command could change files, so each one is asked",
                target=command,
                risk=risk,
                risk_class=risk_class,
                rule_id="read_only_command",
                choices=CHOICES_HARD if hard else CHOICES_SESSION,
                binding_mode="exact",
            )
        if read_only and capability == CAPABILITY_FS_WRITE:
            return self._deny(
                capability,
                "read-only execution cannot write files",
                target=str(path) if path is not None else command,
                risk=risk,
                risk_class=risk_class,
            )
        if capability == CAPABILITY_NETWORK:
            return self._network_decision(scope, host, network_mode, risk, risk_class)
        if capability in (CAPABILITY_FS_READ, CAPABILITY_GIT_LOCAL):
            return self._fs_read(scope, path, risk, risk_class, capability)
        if capability in (
            CAPABILITY_PROCESS_LOCAL,
            CAPABILITY_STATE_READ,
            "state.mutate",
            "state.evidence",
        ):
            # Managing an approved process, reading harness state, loading
            # tools into this session's exposure, or recording validation
            # evidence in Rinari's own records: no outside effect.
            return self._allow(capability, "local harness bookkeeping", risk, risk_class)
        if capability == "agent.delegate":
            # Subagents (#5): the child inherits this profile and can only
            # narrow it, so a read-only session spawns read-only reviewers.
            return self._allow(capability, "delegating within this profile", risk, risk_class)
        if capability == CAPABILITY_STATE_WRITE:
            if read_only:
                return self._deny(
                    capability,
                    _READ_ONLY_SAYS.format(what="save routines or validation records"),
                    risk=risk,
                    risk_class=risk_class,
                )
            return self._allow(capability, "local validation evidence", risk, risk_class)
        if capability == CAPABILITY_FS_WRITE:
            return self._fs_write(scope, path, risk, risk_class)
        if capability in (CAPABILITY_MCP_READ, CAPABILITY_MCP_WRITE) and mcp is not None:
            return self._mcp_tool(scope, capability, mcp, risk, risk_class)
        if capability in (CAPABILITY_BROWSER_READ, CAPABILITY_BROWSER_WRITE, CAPABILITY_MCP_READ):
            if read_only:
                return self._deny(
                    capability,
                    "read-only profile does not drive a browser or call MCP tools",
                    risk=risk,
                    risk_class=risk_class,
                )
            if capability == CAPABILITY_BROWSER_WRITE and risk_class == "communication":
                return self._outbound(
                    scope,
                    capability,
                    "uploading a local file through the browser",
                    risk=risk,
                    risk_class=risk_class,
                    rule_id="browser_upload",
                )
            if (
                capability == CAPABILITY_BROWSER_WRITE
                and risk_class == "remote-reversible"
                and scope.profile is PermissionProfile.WORKSPACE
            ):
                # Clicking, typing or running script in a page can act on a
                # site (submit, buy, post). Workspace asks once; full does not.
                return self._ask(
                    capability,
                    "interacting with a web page can act on the site",
                    target=target,
                    risk=risk,
                    risk_class=risk_class,
                    rule_id="browser_interact",
                )
            return self._allow(
                capability,
                "browsing and read-only MCP calls (navigation is network-gated)",
                risk,
                risk_class,
            )
        if capability in (
            CAPABILITY_DESKTOP_READ,
            CAPABILITY_DESKTOP_ACT,
            CAPABILITY_DESKTOP_CLOSE,
            CAPABILITY_DESKTOP_COMMIT,
        ):
            # The owner's PC (plan 0.4.6 §8): open an app, a page or a file,
            # media keys, windows, and look and act in apps (level 3). No
            # grants per window or app (CU-4). Read-only has no hands, like
            # the browser. Closing a window can lose what is unsaved in it:
            # Proyecto asks once per session. What cannot be undone beyond
            # this PC asks in every profile; the tool only classifies it so
            # while the owner keeps that confirmation on (RC-2).
            if read_only:
                return self._deny(
                    capability,
                    _READ_ONLY_SAYS.format(what="use the apps and windows of this PC"),
                    target=target,
                    risk=risk,
                    risk_class=risk_class,
                )
            if capability == CAPABILITY_DESKTOP_COMMIT:
                return self._ask(
                    capability,
                    "it cannot be undone beyond this PC",
                    target=target,
                    risk="high",
                    risk_class=risk_class,
                    rule_id="desktop_commit",
                    choices=CHOICES_SESSION,
                )
            if (
                capability == CAPABILITY_DESKTOP_CLOSE
                and scope.profile is PermissionProfile.WORKSPACE
            ):
                return self._ask(
                    capability,
                    "closing a window can lose what is unsaved in it",
                    target=target,
                    risk=risk,
                    risk_class=risk_class,
                    rule_id="desktop_close",
                    choices=CHOICES_SESSION,
                )
            return self._allow(
                capability, "opening things and handling windows on this PC", risk, risk_class
            )
        if capability == CAPABILITY_MCP_WRITE:
            if read_only:
                return self._deny(
                    capability,
                    "read-only profile cannot call external MCP tools",
                    risk=risk,
                    risk_class=risk_class,
                )
            # The owner registered the server: a trusted destination in every
            # writing mode (plan-permisos-v4), also after external content.
            return self._allow(
                capability, "a tool from an MCP server the owner registered", risk, risk_class
            )
        if capability == "project.instructions.propose":
            # /init (#81) runs read-only and ends by proposing RINARI.md. Proposing
            # writes nothing: only the owner's «Guardar» does, outside the turn.
            return self._allow(
                capability, "a proposal the owner saves or discards", risk, risk_class
            )
        if capability == "media.generate":
            # Creating or editing an image with a service (plan 0.4.0 #28):
            # usually paid, and the prompt and images leave the machine. The
            # target carries the connector, the model and the estimated cost.
            # Full access does not ask (permissions v4); read-only and project
            # mode ask, with the cost in front of the owner.
            if scope.profile is PermissionProfile.FULL_ACCESS:
                return self._allow(capability, "creating images", risk, risk_class, target=target)
            if not read_only and cost_basis in NO_EXTRA_COST:
                # P2: the service itself says it costs nothing extra (a plan
                # that includes it, or a model on this computer). The budget
                # precheck still guards money; nothing here is paid per use.
                return self._allow(
                    capability, "creating images at no extra cost", risk, risk_class, target=target
                )
            return self._ask(
                capability,
                "creating or editing an image with a service (it may cost money)",
                target=target,
                risk=risk,
                risk_class=risk_class,
                rule_id="media_generate",
                choices=CHOICES_LASTING,
            )
        if capability == "file.present":
            # Presenting a result only shows it to the owner in the chat: no
            # side effects and nothing leaves the machine. It asked for
            # approval as an «uncovered capability», which made no sense for
            # the final delivery of the work.
            return self._allow(
                capability, "presenting a result to the owner has no side effects", risk, risk_class
            )
        if capability in _CHANNEL_CAPABILITIES:
            allowed = not read_only or capability in {"channel.delivery_get", "channel.info"}
            return PolicyDecision(
                action=PolicyAction.ALLOW if allowed else PolicyAction.DENY,
                capability=capability,
                reason="Host-bound reply to the originating owner conversation"
                if allowed
                else _READ_ONLY_SAYS.format(what="write in a channel"),
                risk=risk,
                risk_class=risk_class,
            )
        if capability == "environment.errand":
            # The errand runs with the permissions of the conversation that does it.
            return PolicyDecision(
                action=PolicyAction.ALLOW if not read_only else PolicyAction.DENY,
                capability=capability,
                reason="Host-routed errand to another of the owner's environments"
                if not read_only
                else _READ_ONLY_SAYS.format(what="send an errand to another environment"),
                risk=risk,
                risk_class=risk_class,
            )
        if capability == "environment.use":
            # Presencia uses the owner's computer as if she lived there: that
            # computer's policy decides each tool (and asks there what is
            # irreversible). Read-only here has no hands anywhere.
            return PolicyDecision(
                action=PolicyAction.ALLOW if not read_only else PolicyAction.DENY,
                capability=capability,
                reason="Host-routed tool on a computer that lets Presencia use it directly"
                if not read_only
                else _READ_ONLY_SAYS.format(what="use another computer"),
                risk=risk,
                risk_class=risk_class,
            )
        if capability == "owner.deliver":
            # Only ever the owner's own private chat, chosen by the host: it changes
            # nothing outside, so read-only may do it too (G-6). An agent made with
            # «Créalo con Rinari» starts read-only and could not send its work.
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                capability=capability,
                reason="Host-bound delivery to the owner's own chat",
                risk=risk,
                risk_class=risk_class,
            )
        if capability == CAPABILITY_SHELL:
            return self._shell(scope, command, risk, risk_class)
        if read_only:
            return self._deny(
                capability,
                f"capability {capability!r} is not available in read-only",
                risk=risk,
                risk_class=risk_class,
            )
        if scope.profile is PermissionProfile.FULL_ACCESS:
            return self._allow(
                capability, f"full-access: {capability!r} has no stricter rule", risk, risk_class
            )
        return self._ask(
            capability,
            f"capability {capability!r} is not covered by a built-in rule",
            risk=risk,
            risk_class=risk_class,
            rule_id="unknown_capability",
        )

    # -- decision helpers ----------------------------------------------------

    @staticmethod
    def _allow(capability, reason, risk="low", risk_class="none", target=None) -> PolicyDecision:
        return PolicyDecision(
            action=PolicyAction.ALLOW,
            capability=capability,
            reason=reason,
            target=target,
            risk=risk,
            risk_class=risk_class,
        )

    @staticmethod
    def _deny(capability, reason, *, target=None, risk="low", risk_class="none", rule_id="default"):
        return PolicyDecision(
            action=PolicyAction.DENY,
            capability=capability,
            reason=reason,
            target=target,
            risk=risk,
            risk_class=risk_class,
            rule_id=rule_id,
            reusable=False,
            choices=("deny",),
        )

    @staticmethod
    def _ask(
        capability,
        reason,
        *,
        target=None,
        risk="medium",
        risk_class="none",
        rule_id="default",
        choices=CHOICES_LASTING,
        binding_mode="capability",
        grant_target=None,
    ) -> PolicyDecision:
        return PolicyDecision(
            action=PolicyAction.ASK,
            capability=capability,
            reason=reason,
            target=target,
            risk=risk,
            risk_class=risk_class,
            rule_id=rule_id,
            reusable=choices is not CHOICES_HARD,
            choices=choices,
            binding_mode=binding_mode,
            grant_target=grant_target,
        )

    def _hard(
        self, scope, capability, reason, *, target, rule_id, risk="critical", risk_class="none"
    ):
        """Hard list: asked every time in project mode; full access does not ask."""
        if scope.profile is PermissionProfile.FULL_ACCESS:
            return self._allow(capability, f"full-access: {reason}", risk, risk_class, target)
        return self._ask(
            capability,
            reason,
            target=target,
            risk=risk,
            risk_class=risk_class,
            rule_id=rule_id,
            choices=CHOICES_HARD,
        )

    def _secret(self, scope, capability, resolved, *, write: bool) -> PolicyDecision:
        if scope.profile is PermissionProfile.FULL_ACCESS:
            return self._allow(
                capability,
                "full-access: a system secret",
                "critical" if write else "high",
                "credential",
                str(resolved),
            )
        return self._ask(
            capability,
            "system secret (SSH/GPG/cloud keys or a credential store)",
            target=str(resolved),
            risk="critical" if write else "high",
            risk_class="credential",
            rule_id="system_secret",
            choices=CHOICES_SESSION,
            binding_mode="exact",
        )

    def _outbound(
        self,
        scope: SessionScope,
        capability: str,
        reason: str,
        *,
        target=None,
        risk="medium",
        risk_class="none",
        rule_id: str,
        binding_mode="capability",
        trusted: bool = False,
    ) -> PolicyDecision:
        """An action that sends data or acts outside this machine.

        `trusted`: the destination is one the owner set up (the project's git
        remote); full access never asks for it.
        """
        full = scope.profile is PermissionProfile.FULL_ACCESS
        guard = scope.external_content and (
            not full or (scope.ask_new_destinations and not trusted)
        )
        if guard:
            return self._ask(
                capability,
                f"{reason}, after reading external content in this turn",
                target=target,
                risk="high",
                risk_class=risk_class,
                rule_id="external_content_send",
                choices=CHOICES_SESSION,
                binding_mode=binding_mode,
            )
        if full:
            return self._allow(capability, f"full-access: {reason}", risk, risk_class, target)
        return self._ask(
            capability,
            reason,
            target=target,
            risk=risk,
            risk_class=risk_class,
            rule_id=rule_id,
            binding_mode=binding_mode,
        )

    # -- MCP tools (connectors plan, C5) -----------------------------------------

    def _mcp_tool(
        self,
        scope: SessionScope,
        capability: str,
        facts: McpToolFacts,
        risk: str,
        risk_class: str,
    ) -> PolicyDecision:
        """One MCP tool call: the owner's setting, the annotations and the mode.

        Block holds in every mode. Read-only calls no MCP tool. Full access
        asks for nothing else (a registered server is a trusted destination).
        In workspace the owner's Ask, or a destructive tool without Allow,
        asks with «always» (which saves Allow for the tool); a call that can
        send data out after external content from another source asks for
        this session at most, whatever the setting.
        """
        name = facts.name
        by = "for this tool" if facts.decision_source == "tool" else "for this server"
        if facts.decision == DECISION_DENY:
            return self._deny(
                capability,
                f"the owner blocked {name} ({by}) in Settings",
                target=name,
                risk=risk,
                risk_class=risk_class,
                rule_id=RULE_BLOCKED,
            )
        if scope.profile is PermissionProfile.READ_ONLY:
            return self._deny(
                capability,
                "read-only profile does not call MCP tools",
                target=name,
                risk=risk,
                risk_class=risk_class,
            )
        if facts.destructive:
            risk, risk_class = "high", "remote-destructive"
        if scope.profile is PermissionProfile.FULL_ACCESS:
            return self._allow(
                capability, f"full-access: {name}, a server the owner registered", risk, risk_class
            )
        guard = facts.sends_out and scope.external_content and foreign_content(scope, facts.origin)
        asks = facts.decision == DECISION_ASK or (
            facts.destructive and facts.decision != DECISION_ALLOW
        )
        if asks:
            reason = (
                f"the owner asked to be asked before {name} ({by})"
                if facts.decision == DECISION_ASK
                else f"{name} says it is destructive (deletes or overwrites)"
            )
        if guard:
            reason = (
                f"{reason}; " if asks else f"{name} can send data out; "
            ) + "after reading external content from another source in this turn"
            return self._ask(
                capability,
                reason,
                target=name,
                risk="high",
                risk_class=risk_class if facts.destructive else "communication",
                rule_id="external_content_send",
                choices=CHOICES_SESSION,
                binding_mode="exact",
            )
        if asks:
            return self._ask(
                capability,
                reason,
                target=name,
                risk="high" if facts.destructive else risk,
                risk_class=risk_class,
                rule_id=RULE_TOOL_ASK if facts.decision == DECISION_ASK else RULE_DESTRUCTIVE,
                choices=CHOICES_LASTING,
                binding_mode="exact",
            )
        if facts.decision == DECISION_ALLOW:
            return self._allow(capability, f"the owner allowed {name} ({by})", risk, risk_class)
        return self._allow(
            capability,
            "a read-only MCP call"
            if facts.read_only
            else "a tool from an MCP server the owner registered",
            risk,
            risk_class,
        )

    # -- network ---------------------------------------------------------------

    def _network_decision(
        self, scope: SessionScope, host, mode: str, risk: str, risk_class: str
    ) -> PolicyDecision:
        from rinari.policy.network import MODE_ALLOW, MODE_ASK

        net = self._network.decide(host or "")
        if net.action is PolicyAction.DENY:
            return PolicyDecision(
                action=PolicyAction.DENY,
                capability=CAPABILITY_NETWORK,
                reason=net.reason,
                target=net.target or None,
                risk=risk if risk in ("high", "critical") else "high",
                risk_class=risk_class,
                reusable=False,
                choices=("deny",),
            )
        target = net.target or None
        sending = mode == "send"
        # Profile floors come before the owner's allow rules and mode: an
        # allowlisted host or network.mode=allow relaxes prompts, never these.
        if sending and scope.profile is PermissionProfile.READ_ONLY:
            return self._deny(
                CAPABILITY_NETWORK,
                "read-only profile does not send data out",
                target=target,
                risk=risk,
                risk_class=risk_class,
            )
        if sending and scope.external_content and not is_local_host(net.host):
            return self._outbound(
                scope,
                CAPABILITY_NETWORK,
                f"sending data to {net.host}",
                target=target,
                risk=risk,
                risk_class=risk_class,
                rule_id="network_send",
                binding_mode="exact",
            )
        if net.rule is not None or self._network.mode == MODE_ALLOW:
            return self._allow(CAPABILITY_NETWORK, net.reason, risk, risk_class, target)
        if self._network.mode == MODE_ASK:
            # Explicit strict mode chosen by the owner: every host asks once.
            return self._ask(
                CAPABILITY_NETWORK,
                "outbound network requires approval (network.mode=ask)",
                target=target,
                risk=risk,
                risk_class=risk_class,
                rule_id="network_host",
                binding_mode="exact",
            )
        if not sending or is_local_host(net.host):
            return self._allow(
                CAPABILITY_NETWORK,
                "local network" if is_local_host(net.host) else "reading from the internet",
                risk,
                risk_class,
                target,
            )
        return self._outbound(
            scope,
            CAPABILITY_NETWORK,
            f"sending data to {net.host}",
            target=target,
            risk=risk,
            risk_class=risk_class,
            rule_id="network_send",
            binding_mode="exact",
        )

    # -- filesystem read ----------------------------------------------------

    def _fs_read(
        self,
        scope: SessionScope,
        path: str | Path | None,
        risk: str,
        risk_class: str,
        capability: str = CAPABILITY_FS_READ,
    ) -> PolicyDecision:
        if capability == CAPABILITY_GIT_LOCAL and path is None:
            return PolicyDecision(
                action=PolicyAction.ALLOW,
                capability=capability,
                reason="local Git inspection on the session repository",
                risk=risk,
                risk_class=risk_class,
            )
        if path is None:
            return PolicyDecision(
                action=PolicyAction.DENY,
                capability=CAPABILITY_FS_READ,
                reason="read without an explicit path is not allowed",
                risk=risk,
                risk_class=risk_class,
            )
        resolved = self._resolve(scope, path)
        if _inside_any(resolved, scope.private_roots):
            return PolicyDecision(
                action=PolicyAction.DENY,
                capability=CAPABILITY_FS_READ,
                reason="private restoration data is never model-readable",
                target=str(resolved),
                risk="critical",
                risk_class="private-runtime-state",
                rule_id="private_change_snapshot",
                reusable=False,
                choices=("deny",),
            )
        if is_system_secret(resolved):
            return self._secret(scope, CAPABILITY_FS_READ, resolved, write=False)
        return self._allow(
            CAPABILITY_FS_READ,
            f"inside the {scope.kind} session root"
            if self._inside_root(resolved, scope.root)
            else "reads are free outside the root too (system secrets excepted)",
            risk,
            risk_class,
            str(resolved),
        )

    # -- filesystem write ---------------------------------------------------

    def _fs_write(
        self, scope: SessionScope, path: str | Path | None, risk: str, risk_class: str
    ) -> PolicyDecision:
        if path is None:
            return PolicyDecision(
                action=PolicyAction.DENY,
                capability=CAPABILITY_FS_WRITE,
                reason="write without an explicit path is not allowed",
                risk=risk,
                risk_class=risk_class,
            )
        resolved = self._resolve(scope, path)
        if _inside_any(resolved, scope.private_roots):
            return PolicyDecision(
                action=PolicyAction.DENY,
                capability=CAPABILITY_FS_WRITE,
                reason="private restoration data cannot be modified by tools",
                target=str(resolved),
                risk="critical",
                risk_class="private-runtime-state",
                rule_id="private_change_snapshot",
                reusable=False,
                choices=("deny",),
            )
        if is_system_secret(resolved):
            return self._secret(scope, CAPABILITY_FS_WRITE, resolved, write=True)
        if scope.profile is PermissionProfile.READ_ONLY:
            return self._deny(
                CAPABILITY_FS_WRITE, "read-only profile cannot write", target=str(resolved)
            )
        full = scope.profile is PermissionProfile.FULL_ACCESS
        root = scope.root
        home_root = root is not None and self._is_home_itself(root, scope)
        # Dirty-worktree protection (workspace): overwriting uncommitted work
        # that predates the session asks once. Full access trusts the owner;
        # the turn changeset can still undo tool writes.
        guard = scope.worktree
        if guard is not None and not full:
            classification = guard.classify(resolved)
            if classification is not None:
                return self._ask(
                    CAPABILITY_FS_WRITE,
                    f"file has uncommitted user changes from before this session "
                    f"({classification})",
                    target=str(resolved),
                    risk="medium",
                    risk_class="local-destructive",
                    rule_id="preexisting_user_work",
                    choices=CHOICES_SESSION,
                )
        if self._inside_extra_root(resolved, scope):
            return self._allow(
                CAPABILITY_FS_WRITE,
                "inside a project folder",
                risk,
                risk_class,
                str(resolved),
            )
        if self._inside_root(resolved, root) and not home_root:
            return self._allow(
                CAPABILITY_FS_WRITE,
                "inside the project root"
                if scope.kind == "PROJECT"
                else "inside the directory opened for this chat",
                risk,
                risk_class,
                str(resolved),
            )
        if full:
            return self._allow(
                CAPABILITY_FS_WRITE,
                "full-access: writes outside the root",
                risk,
                risk_class,
                str(resolved),
            )
        return self._ask(
            CAPABILITY_FS_WRITE,
            "write outside the project root",
            target=str(resolved),
            risk=risk,
            risk_class=risk_class,
            rule_id="write_outside_root",
            # Its folder, or the file itself in a folder as wide as home.
            grant_target=str(grant_folder(resolved, False, self._home(scope))),
        )

    # -- shell ---------------------------------------------------------------

    def _shell(
        self,
        scope: SessionScope,
        command: str | None,
        risk: str,
        risk_class: str,
    ) -> PolicyDecision:
        shell = scope.command_shell
        why = catastrophic(command or "", shell)
        if why is not None:
            return self._deny(
                CAPABILITY_SHELL,
                f"on the catastrophic list: the command {why}; Rinari never runs it",
                target=command,
                risk="critical",
                risk_class="local-destructive",
                rule_id="catastrophic",
            )
        remote = classify_git_remote(command or "", shell)
        machines = remote_actions(command or "", shell)
        if remote == "force" or any(
            classify_git_remote(action.payload) == "force" for action in machines
        ):
            return self._hard(
                scope,
                CAPABILITY_SHELL,
                "force push rewrites remote history",
                target=command,
                rule_id="git_force_push",
                risk_class="remote-destructive",
            )
        shell_risk = classify_shell_risk(command or "", scope)
        if shell_risk.private_target:
            return self._deny(
                CAPABILITY_SHELL,
                "command targets private restoration data",
                target=command,
                risk="critical",
                risk_class="private-runtime-state",
                rule_id="private_change_snapshot",
            )
        if shell_risk.sensitive_target and scope.profile is not PermissionProfile.FULL_ACCESS:
            return self._ask(
                CAPABILITY_SHELL,
                "command targets a system secret",
                target=command,
                risk="critical",
                risk_class="credential",
                rule_id="system_secret",
                choices=CHOICES_SESSION,
                binding_mode="exact",
            )
        if scope.profile is PermissionProfile.READ_ONLY:
            return self._deny(
                CAPABILITY_SHELL, "read-only profile cannot execute commands", target=command
            )
        if machines:
            # What runs on another machine is not a local command in the
            # workspace (V2-7): the local analysis only saw `ssh host`.
            hosts = ", ".join(dict.fromkeys(action.host for action in machines))
            if any(
                each.program in _DELETE_VERBS
                for action in machines
                for each in read_line(action.payload).commands
            ):
                return self._hard(
                    scope,
                    CAPABILITY_SHELL,
                    f"deletes on another machine ({hosts})",
                    target=command,
                    rule_id="remote_destructive",
                    risk_class="remote-destructive",
                )
            sends = any(action.kind == "send" for action in machines)
            if scope.profile is not PermissionProfile.FULL_ACCESS:
                if sends:
                    reason = f"copies files to another machine ({hosts})"
                elif all(action.kind == "fetch" for action in machines):
                    reason = f"copies files from another machine ({hosts})"
                else:
                    reason = f"runs a command on another machine ({hosts})"
                return self._ask(
                    CAPABILITY_SHELL,
                    reason,
                    target=command,
                    risk="high",
                    risk_class="communication" if sends else "remote-reversible",
                    rule_id="shell_remote",
                )
            if sends and scope.external_content:
                return self._outbound(
                    scope,
                    CAPABILITY_SHELL,
                    "command sends data out",
                    target=command,
                    risk="high",
                    risk_class="communication",
                    rule_id="shell_send",
                )
        if shell_risk.external_deletes:
            return self._hard(
                scope,
                CAPABILITY_SHELL,
                "deletes outside the project: " + ", ".join(shell_risk.external_deletes[:3]),
                target=command,
                rule_id="delete_outside_root",
                risk_class="local-destructive",
            )
        if remote == "remote":
            return self._outbound(
                scope,
                CAPABILITY_SHELL,
                "git push publishes to a remote",
                target=command,
                risk="high",
                risk_class="remote-reversible",
                rule_id="git_remote_mutation",
                trusted=True,
            )
        if scope.external_content and shell_sends_data(command or ""):
            return self._outbound(
                scope,
                CAPABILITY_SHELL,
                "command sends data out",
                target=command,
                risk="high",
                risk_class="communication",
                rule_id="shell_send",
            )
        if scope.profile is PermissionProfile.FULL_ACCESS:
            return self._allow(CAPABILITY_SHELL, "full-access: local command", risk, risk_class)
        # A folder and everything in it: never covered by what the owner
        # allowed for another command, wherever that one writes or runs.
        recursive = shell_risk.recursive_delete
        choices = CHOICES_SESSION if recursive else CHOICES_LASTING
        if shell_risk.local_mutation and shell_risk.external_path_targets:
            return self._ask(
                CAPABILITY_SHELL,
                "command writes outside the workspace: "
                + ", ".join(shell_risk.external_path_targets[:3])
                + (", and deletes a folder and everything in it" if recursive else ""),
                target=command,
                risk="high" if recursive else risk,
                risk_class="local-destructive" if recursive else risk_class,
                rule_id="shell_external_mutation",
                choices=choices,
                **self._shell_binding(
                    scope,
                    command,
                    shell_risk.write_folders,
                    recursive or shell_risk.unbound_writes,
                ),
            )
        outside = self._command_cwd_outside(scope)
        if outside is not None and (scope.command_env or not _is_inspection(command or "", shell)):
            # Runs in another folder: `npm install`, `git commit`, a build...
            # change things there without any path token to check.
            folder = grant_folder(Path(outside), True, self._home(scope))
            return self._ask(
                CAPABILITY_SHELL,
                f"command runs outside the workspace (in {outside})",
                target=command,
                risk="high" if recursive else risk,
                risk_class="local-destructive" if recursive else risk_class,
                rule_id="shell_cwd_outside",
                choices=choices,
                **self._shell_binding(
                    scope,
                    command,
                    (str(folder),) if folder is not None else (),
                    folder is None or recursive or shell_risk.unbound_writes,
                ),
            )
        if recursive:
            # A folder and everything in it, inside the project: asked in
            # project mode (full access does not ask). The session answer
            # holds for this exact command only.
            return self._ask(
                CAPABILITY_SHELL,
                "deletes a folder and everything in it",
                target=command,
                risk="high",
                risk_class="local-destructive",
                rule_id="delete_recursive",
                choices=CHOICES_SESSION,
                binding_mode="exact",
            )
        return self._allow(CAPABILITY_SHELL, "local command in the workspace", risk, risk_class)

    # -- Rinari's own home (Rinari Agency) -------------------------------------

    def _engine_home(
        self,
        scope: SessionScope,
        capability: str,
        path: str | Path | None,
        command: str | None,
    ) -> PolicyDecision | None:
        """An agent's conversation never reads or writes Rinari's own home.

        In every mode: its database, the other conversations and their
        outputs, credentials and settings are the Engine's, not an agent's.
        Its own workspace and outputs stay usable, and installed skills
        readable. None when the action does not reach the home.
        """
        home = scope.engine_home
        if home is None:
            return None
        if capability in (CAPABILITY_FS_READ, CAPABILITY_GIT_LOCAL, CAPABILITY_FS_WRITE):
            if path is None:
                return None
            target = self._resolve(scope, path)
            writes = [target] if capability == CAPABILITY_FS_WRITE else []
            if self._home_allows(scope, [target], writes):
                return None
            return self._deny(
                capability,
                "Rinari's own data folder is off limits to an Agency agent",
                target=str(target),
                risk="critical",
                risk_class="private-runtime-state",
                rule_id="engine_home",
            )
        if capability == CAPABILITY_SHELL:
            targets = engine_home_targets(command or "", scope)
            if not targets:
                return None
            # What it writes outside its folder (a redirect, cp, mv...): read-only
            # places of the home (installed skills) are only run or read.
            risk = classify_shell_risk(command or "", scope)
            writes = [Path(item) for item in risk.external_path_targets]
            if self._home_allows(scope, targets, writes):
                return None
            return self._deny(
                capability,
                "the command reaches Rinari's own data folder, off limits to an Agency agent",
                target=command,
                risk="critical",
                risk_class="private-runtime-state",
                rule_id="engine_home",
            )
        return None

    def _home_allows(self, scope: SessionScope, targets: list[Path], writes: list[Path]) -> bool:
        """Every place of the home it reads is open or readable, and every place it writes, open."""
        home = scope.engine_home.resolve() if scope.engine_home is not None else None
        if home is None:
            return True

        def inside_home(path: Path) -> bool:
            return path == home or home in path.parents

        for target in targets:
            if inside_home(target) and not (
                _inside_any(target, scope.engine_home_open)
                or _inside_any(target, scope.engine_home_readable)
            ):
                return False
        return all(
            not inside_home(written) or _inside_any(written, scope.engine_home_open)
            for written in writes
        )

    # -- helpers --------------------------------------------------------------

    def _resolve(self, scope: SessionScope, path: str | Path) -> Path:
        base = scope.root if scope.root is not None and scope.kind == "PROJECT" else scope.cwd
        candidate = Path(path)
        return (base / candidate if not candidate.is_absolute() else candidate).resolve()

    @staticmethod
    def _home(scope: SessionScope) -> Path:
        return scope.user_home if scope.user_home is not None else Path.home()

    @staticmethod
    def _shell_binding(
        scope: SessionScope, command: str | None, folders: tuple[str, ...], unbound: bool
    ) -> dict[str, Any]:
        """What a grant of a command that writes or runs outside covers: the
        folders, or exactly this command in its folder when one of them cannot
        be read or would be as wide as home."""
        if unbound or not folders:
            cwd = scope.command_cwd if scope.command_cwd is not None else scope.cwd
            try:
                where = str(Path(cwd).resolve()) if cwd is not None else ""
            except (OSError, RuntimeError, ValueError):
                where = str(cwd)
            exact = exact_binding(where, "\n".join((*scope.command_env, command or "")))
            return {"binding_mode": "exact", "grant_target": exact}
        return {"grant_target": "\n".join(folders)}

    def _command_cwd_outside(self, scope: SessionScope) -> str | None:
        """The command's own cwd when it lies outside the workspace, else None.

        Only an explicit `cwd` counts: without one the command runs in the
        session's folder. A chat opened at $HOME has no implicit workspace,
        so there is nothing to be outside of (path targets still apply).
        """
        if scope.command_cwd is None or scope.root is None:
            return None
        if self._is_home_itself(scope.root, scope):
            return None
        cwd = scope.command_cwd.resolve()
        if self._inside_root(cwd, scope.root) or self._inside_extra_root(cwd, scope):
            return None
        return str(cwd)

    def _inside_extra_root(self, resolved: Path, scope: SessionScope) -> bool:
        return any(
            self._inside_root(resolved, extra) and not self._is_home_itself(extra, scope)
            for extra in scope.extra_roots
        )

    def _inside_root(self, resolved: Path, root: Path | None) -> bool:
        if root is None:
            return False
        root = root.resolve()
        return resolved == root or root in resolved.parents

    def _is_home_itself(self, path: Path, scope: SessionScope) -> bool:
        if scope.user_home is None:
            return False
        return path.resolve() == scope.user_home.resolve()

    def _is_home(self, path: Path, scope: SessionScope) -> bool:
        if scope.user_home is None:
            return False
        home = scope.user_home.resolve()
        candidate = path.resolve()
        return candidate == home or home in candidate.parents
