"""Audit 2026-11 D1: commands that only read run in read-only mode without asking."""

from __future__ import annotations

import pytest

from rinari.policy import command_line
from rinari.policy.read_only_commands import reads_only


@pytest.mark.parametrize(
    "command",
    [
        "dir",
        "dir /s /b src",
        "type README.md",
        'rg -n "def main" src',
        "git status & dir",
        "git status && git diff --stat",
        "ls -la | grep py | wc -l",
        "Get-ChildItem -Recurse -Filter *.py | Measure-Object",
        "Get-Content app.log -Tail 50 | Select-String error",
        "findstr /s /i todo *.ts",
        "find . -name '*.md' -newer README.md",
        "head -n 20 a.txt; tail -n 5 b.txt",
        "rg foo 2>nul",
        "grep -r token . 2>/dev/null",
        "sort names.txt | cut -d, -f1",
        "rg.exe pattern",
        "echo done",
        'rg "a > b" src',
        'rg "cp|mv|rm" src',
        "git log --oneline --grep 'rm -rf; x' | head -5",
        "Get-ChildItem | Sort-Object Length | Select-Object -First 3",
        'grep -c "a{2}" x.txt',
        "sort -to -k2 a.csv",
        "tree --noreport",
        "git status\ngit diff --stat\n",
    ],
)
def test_readers_are_recognised_in_any_shell(command: str) -> None:
    assert reads_only(command)


@pytest.mark.parametrize(
    "command",
    [
        "",
        "dir > out.txt",
        "type a.txt >> b.txt",
        "echo hi | tee out.txt",
        "find . -name '*.tmp' -delete",
        "find . -exec rm {} ;",
        "fd -x rm",
        "sort -o names.txt names.txt",
        "sort /o out.txt in.txt",
        "git log --output=log.txt",
        "git diff --ext-diff",
        "git branch new",
        "git -C other status",
        "ls $(cat list)",
        "cat `which python`",
        'echo "$(rm -rf x)"',
        "Get-Content (Remove-Item a.txt)",
        "Get-ChildItem | ForEach-Object { Remove-Item $_ }",
        "Get-ChildItem | Remove-Item",
        "ls | xargs rm",
        "& Remove-Item a.txt",
        "cmd /c del a.txt",
        "powershell -c Get-Content a",
        "./script.sh",
        "C:\\tools\\rg.exe foo",
        "npm test",
        'python -c "print(1)"',
        "cat <(ls)",
        "dir 'unterminated",
        # A second line is a command too.
        "git status\nrm -rf src",
        "git log\r\ndel a.txt",
        "ls \\\n; rm x",
        "dir\n\n  npm test",
        # Options that write or run a program, joined or cut short.
        "rg --pre rm x src",
        "rg --pre=rm x src",
        "rg --hostname-bin=evil x",
        "fd . --exec=rm",
        "fd . --exec-batch rm",
        "sort -uo a.txt a.txt",
        "sort --ou=a.txt a.txt",
        "sort --compress-program=evil big.txt",
        "git diff --outp=x.txt",
        "git show --textc x",
        "tree -o x.txt",
        "tree -ao x.txt",
        "file -C -m rules",
        "fd . -0x rm",
        "tree -R -L 1 -H .",
        # Written so that only the shell puts it together.
        "rg --p\\re rm x",
        "rg {--pre,rm} x",
        "rg --pr$'e' rm x",
        "find . -del''ete",
        "fi\\nd . -delete",
    ],
)
def test_anything_that_could_write_or_run_is_asked(command: str) -> None:
    assert not reads_only(command)


@pytest.mark.parametrize(
    ("command", "readers", "not_readers"),
    [
        # An apostrophe quotes nothing in cmd, and `\\'` closes nothing in bash.
        ("echo 'a & python evil.py & echo '", ("sh", "bash", "powershell"), ("cmd",)),
        ("echo \\'; python evil.py; echo \\'", ("cmd",), ("sh", "bash")),
        ("echo don't", ("cmd",), ("sh", "powershell")),
        ("sort /^o x.txt a.txt", (), ("cmd",)),
        # A document is text, but only a POSIX shell has them (cmd runs one line).
        ("cat <<'EOF'\nrm x; rm y\nEOF", ("sh", "bash", "cmd", None), ("powershell",)),
        ("cat <<EOF\n$(rm x)\nEOF", (), ("sh", "bash")),
        ("ls `\n-la", ("powershell", "cmd"), ("sh",)),
        # A quote, a `#` or a tag that is not what it looks like.
        ("echo $'it\\'s'; python evil.py # don't", (), ("sh", "bash")),
        ("echo \\&#39; python evil.py", (), ("sh", "bash")),
        ("cat <<EOF+\na\nEOF+\npython evil.py\nEOF", (), ("sh", "bash")),
        ("echo 'a'# don't\npython evil.py\n# it's", (), ("powershell",)),
        ('echo <# " #> a; python evil.py # "', (), ("powershell",)),
        # The option that writes a file, or runs a program, in pieces.
        ('git diff --"output"=a.py', (), ("sh", "bash", "powershell", "cmd")),
        ("git diff --ou^tput=a.py", (), ("cmd",)),
        ("git diff --ou\\tput=a.py", (), ("sh", "bash")),
        ("sort --co=./tool.sh big.txt", (), ("sh", "bash", "powershell", "cmd")),
        ("file --com -m rules", (), ("sh", "bash", "powershell", "cmd")),
        # Git's own programs take `'...'` for a quote, and `{a,b}` for two words.
        ("find . '-delete'", (), ("sh", "bash", "powershell", "cmd", "argv")),
        ("find . {-delete,-print}", (), ("sh", "bash", "cmd")),
        ("sort '-oout' a", (), ("sh", "bash", "powershell", "cmd", "argv")),
        # A comment that is none, and a `'` that dash takes for a character.
        ("dir & rem/x & del x", (), ("cmd",)),
        ("dir & rem x & del x", ("cmd",), ("sh", "bash")),
        ('echo "${x:-\'}"; python evil.py; echo "\'}"', (), ("sh",)),
        # Only PowerShell has a `$null`; quoted in bash it is a file.
        ("cat a.txt > $null", ("powershell",), ("cmd",)),
        ("cat a.txt > '$null'", (), ("sh", "bash")),
    ],
)
def test_the_same_text_is_read_as_its_shell_reads_it(
    command, readers, not_readers, monkeypatch
) -> None:
    monkeypatch.setattr(command_line, "MAY_BE_CMD", True)
    for shell in readers:
        assert reads_only(command, shell), shell
    for shell in not_readers:
        assert not reads_only(command, shell), shell
    # When the shell is not known, no reading of it may do anything else.
    assert None in readers or not reads_only(command)


def _read_only_scope():
    from pathlib import Path

    from rinari.policy.engine import PermissionProfile, SessionScope

    return SessionScope(
        kind="PROJECT",
        root=Path("/proj"),
        cwd=Path("/proj"),
        profile=PermissionProfile.READ_ONLY,
        user_home=Path("/home/owner"),
    )


def test_read_only_mode_runs_readers_and_still_asks_the_rest() -> None:
    from dataclasses import replace
    from pathlib import Path

    from rinari.policy.engine import CAPABILITY_SHELL, PolicyAction, PolicyEngine

    engine = PolicyEngine()
    scope = _read_only_scope()

    def decide(command, where=scope):
        return engine.decide(CAPABILITY_SHELL, where, command=command)

    for command in ("dir", "git status & dir", "rg -n todo src | wc -l", "type README.md"):
        decision = decide(command)
        assert decision.action is PolicyAction.ALLOW, command
    # A writer is asked as before.
    assert decide("dir > list.txt").rule_id == "read_only_command"
    assert decide("npm test").action is PolicyAction.ASK
    # Also on a second line: it ran as part of the reader before it, or was
    # allowed for the whole conversation as part of the tests.
    for command in ("git status\nrm -rf src", "pytest -q\nrm -rf src", "pytest -q $(rm x)"):
        assert decide(command).rule_id == "read_only_command", command
    # A secret is asked even when the command only reads it.
    assert decide("cat /home/owner/.ssh/id_rsa").action is PolicyAction.ASK
    # Run in another folder: asked, as a command elsewhere always is here.
    elsewhere = replace(scope, command_cwd=Path("/elsewhere"))
    assert decide("dir", elsewhere).action is PolicyAction.ASK


@pytest.mark.parametrize(
    "command",
    [
        "cat /home/owner/.ssh/id_rsa",
        "cat ~/.ssh/id_rsa",
        "type %USERPROFILE%\\.ssh\\id_rsa",
        "cat $HOME/.aws/credentials",
        "rg token /home/owner/.ssh/id_ed25519",
    ],
)
def test_reading_a_system_secret_through_the_shell_is_asked_in_every_mode(command) -> None:
    """Only the paths of writing commands were checked: reading a key with
    `cat` ran without asking, in read-only mode too once readers run."""
    from dataclasses import replace

    from rinari.policy.engine import (
        CAPABILITY_SHELL,
        PermissionProfile,
        PolicyAction,
        PolicyEngine,
    )

    read_only = _read_only_scope()
    workspace = replace(read_only, profile=PermissionProfile.WORKSPACE)
    for scope in (read_only, workspace):
        decision = PolicyEngine().decide(CAPABILITY_SHELL, scope, command=command)
        assert decision.action is PolicyAction.ASK, (scope.profile, command)
