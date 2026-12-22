"""What of a shell command is a command, and what is only text (policy/command_line.py)."""

from __future__ import annotations

import pytest

from rinari.policy import command_line
from rinari.policy.command_line import NO_SHELL, program_words, read_line, words


@pytest.fixture(params=[True, False], ids=["maybe-cmd", "never-cmd"])
def anywhere(request, monkeypatch):
    """On Windows a command may go to cmd.exe; elsewhere it never does."""
    monkeypatch.setattr(command_line, "MAY_BE_CMD", request.param)


@pytest.fixture
def maybe_cmd(monkeypatch):
    monkeypatch.setattr(command_line, "MAY_BE_CMD", True)


def _commands(line: str, shell: str | None = None) -> list[str]:
    return [" ".join(words(command)) for command in read_line(line, shell).commands]


@pytest.mark.parametrize("shell", ["sh", "bash", "powershell", "cmd", NO_SHELL, None])
@pytest.mark.parametrize("line", ["", "npm test", 'rg -n "a b" src'])
def test_a_simple_command_is_itself_in_every_shell(anywhere, shell, line) -> None:
    read = read_line(line, shell)
    assert list(read.commands) == ([line] if line else [])
    assert read.closed and read.plain and not read.outputs and not read.remote


@pytest.mark.parametrize(
    ("shell", "line", "commands"),
    [
        ("sh", "npm test && cp a /srv/a | tee b", ["npm test", "cp a /srv/a", "tee b"]),
        ("sh", "cd web\nnpm ci\r\nrm -rf /srv/x\n", ["cd web", "npm ci", "rm -rf /srv/x"]),
        # The line goes on in the next one.
        ("sh", "cp a \\\n  /srv/a", ["cp a /srv/a"]),
        ("powershell", "Copy-Item a `\r\n  D:\\out", ["Copy-Item a D:\\out"]),
        # A path that ends in a backslash does not go on, nor does a comment.
        ("powershell", "cd C:\\work\\\nrm x", ["cd C:\\work\\", "rm x"]),
        ("sh", "ls # all \\\nrm x", ["ls", "rm x"]),
        ("sh", "if [ -d /x ]; then rm -rf /x; else ls; fi", ["[ -d /x ]", "rm -rf /x", "ls"]),
        ("sh", "for f in a b; do cp $f /srv/; done", ["for f in a b", "cp $f /srv/"]),
        ("sh", "case $1 in a) rm -rf /x;; esac", ["case $1 in a", "rm -rf /x"]),
        ("sh", "(cd x && rm -rf /y)", ["cd x", "rm -rf /y"]),
        ("sh", "clean() { rm -rf /x; }; clean", ["rm -rf /x", "clean"]),
        ("powershell", "if ($x){rm C:\\a}else{rm C:\\b}", ["$x", "rm C:\\a", "rm C:\\b"]),
        ("powershell", '& "C:\\Program Files\\x.exe" -a', ["C:\\Program Files\\x.exe -a"]),
        ("cmd", "if exist dist rmdir /s /q dist", ["rmdir /s /q dist"]),
        ("cmd", 'if "%a b%"=="c d" (del x) else del y', ["del x"]),
        ("cmd", "@for /f %i in ('dir /b') do @del C:\\o\\%i", ["dir /b", "del C:\\o\\%i"]),
    ],
)
def test_each_command_of_a_line_is_one(shell, line, commands) -> None:
    # `$(...)` is where a block or a group was.
    assert [c for c in _commands(line, shell) if "$(...)" not in c] == commands


@pytest.mark.parametrize("shell", ["bash", "powershell", NO_SHELL])
@pytest.mark.parametrize(
    "line",
    [
        'git commit -m "docs: tidy; move /api/users to /v2/users"',
        'git commit -m "title\n\n- rename; then\nmove /a to /b & rm /c | tee /d > /e"',
        'grep -nE "x | rm /b" src/x.py',
        'python -c "import os; print(1); rm = 2 / 3"',
        'node -e "const f = () => /x/; rm(f)"',
        'echo "it\'s here; rm /x"',
    ],
)
def test_what_is_in_quotes_is_text(shell, line) -> None:
    read = read_line(line, shell)
    assert len(read.commands) == 1 and read.outputs == () and read.plain, read


def test_a_quote_that_is_a_character_closes_nothing() -> None:
    for shell, line, said in (
        ("bash", r'echo "say \"hi\"; rm /x"', 'say "hi"; rm /x'),
        ("bash", r"echo 'it'\''s; rm /x'", "it's; rm /x"),
        ("powershell", 'echo "say `"hi`"; rm /x"', 'say "hi"; rm /x'),
        ("powershell", "echo 'it''s; rm /x'", "its; rm /x"),
    ):
        (command,) = read_line(line, shell).commands
        assert words(command) == ["echo", said], line
    assert _commands(r"echo \"; rm /x; ls \"", "bash") == ['echo "', "rm /x", 'ls "']
    assert _commands(r"cp a /srv/my\ dir/b", "bash") == ["cp a /srv/my dir/b"]
    # PowerShell takes curly quotes for quotes.
    assert "rm C:\\x" in _commands('echo "a \u201d; rm C:\\x; echo \u201c b"', "powershell")


@pytest.mark.parametrize("shell", ["bash", None])
def test_a_document_is_text_for_the_program_that_reads_it(anywhere, shell) -> None:
    body = "npm ci; cp a /srv/a\nrm -rf /srv/x > /srv/log\n# it's <b>/docs</b>"
    for start in ("cat > run.sh <<'EOF'", 'python - <<"EOF"', "git commit -F - <<-\\EOF"):
        read = read_line(f"{start}\n{body}\nEOF\nls", shell)
        assert [words(command)[0] for command in read.commands] == [start.split()[0], "ls"]
        assert "/srv/log" not in read.outputs and read.plain, start
    # The usual way to write a long argument.
    written = f"\"$(cat <<'EOF'\n{body}\nEOF\n)\""
    assert _commands(f"git commit -m {written}", shell) == ["cat", "git commit -m $(...)"]
    assert _commands(f"gh pr create --title {written} --body {written}", shell) == [
        "cat",
        "gh pr create --title $(...) --body $(...)",
    ]
    # A shell runs it, wherever it is in the line.
    for start in (
        "bash <<'EOF'",
        "sudo sh -s <<EOF",
        "cat <<'EOF' | bash",
        "cat <<'EOF' > run.sh && bash run.sh",
    ):
        read = read_line(f"{start}\n{body}\nEOF", shell)
        assert "rm -rf /srv/x" in [" ".join(words(c)) for c in read.commands], start
        assert "/srv/log" in read.outputs, start
    # Another machine's does over there.
    read = read_line(f"ssh host bash -s <<'EOF'\n{body}\nEOF", shell)
    assert read.commands == ("ssh host bash -s",) and read.remote == (body,)


@pytest.mark.parametrize("shell", ["bash", None])
def test_only_a_document_hides_what_follows(anywhere, shell) -> None:
    # Its tag without quotes: the shell runs the substitutions in it.
    read = read_line("cat <<EOF\n$(rm -rf /x) and `rm /y`; rm /z\nEOF", shell)
    assert read.commands == ("cat", "rm -rf /x", "rm /y") and not read.plain
    for line in (
        "cat <<EOF\nrm -rf /x",  # it never closes
        'echo "<<EOF"\nrm -rf /x\nEOF',
        "echo '<<EOF'\nrm -rf /x\nEOF",
        "ls # <<EOF\nrm -rf /x\nEOF",
        "echo \\<<EOF\nrm -rf /x\nEOF",
        "cat <<<EOF\nrm -rf /x\nEOF",
    ):
        assert "rm -rf /x" in _commands(line, shell), line


@pytest.mark.parametrize(
    ("shell", "line", "commands"),
    [
        ("bash", 'echo "$(cd a; rm /x)" b; rm /y', ["cd a", "rm /x", "echo $(...) b", "rm /y"]),
        ("bash", "echo `cd a; rm /x`", ["cd a", "rm /x", "echo $(...)"]),
        (
            "bash",
            'V="$(git describe)"\nrm -rf /srv/old',
            ["git describe", "V=$(...)", "rm -rf /srv/old"],
        ),
        (
            "bash",
            "cat <(cd a; rm /x) > >(tee /y)",
            ["cd a", "rm /x", "tee /y", "cat <$(...) $(...)"],
        ),
        ("bash", 'echo hi > "$(rm /z).log"', ["rm /z", "echo hi"]),
        ("powershell", "ls | % { cd a; rm /x }", ["ls", "cd a", "rm /x", "% $(...)"]),
        ("powershell", 'echo "a $(rm /x) b"', ["rm /x", "echo a $(...) b"]),
        ("powershell", "rm (Join-Path a b)", ["Join-Path a b", "rm $(...)"]),
    ],
)
def test_what_a_substitution_runs_is_commands(shell, line, commands) -> None:
    read = read_line(line, shell)
    assert _commands(line, shell) == commands and read.closed and not read.plain


@pytest.mark.parametrize(
    ("shell", "line", "commands"),
    [
        ("bash", 'bash -lc "cd x; rm -rf /y"', ["cd x", "rm -rf /y"]),
        ("bash", "sudo -u web sh -c 'rm -rf /y'", ["rm -rf /y"]),
        ("bash", 'env A=1 bash -c "ls"', ["ls"]),
        ("bash", "bash -c 'echo '\\''a; b'\\''; rm /x'", ["echo a; b", "rm /x"]),
        ("bash", 'bash -c "cp a \\"/srv/a b\\""', ["cp a /srv/a b"]),
        ("bash", 'bash -c "echo \\`rm /x\\`"', ["rm /x", "echo $(...)"]),
        ("bash", """bash -c "bash -c 'a; rm /x'" """, ["a", "rm /x"]),
        ("cmd", 'bash -c "cp a \\"/srv/a b\\""', ["cp a /srv/a b"]),
        ("cmd", r'cmd /d /s /c "cd x & rd /s /q "C:\a b""', ["cd x", r"rd /s /q C:\a b"]),
        ("cmd", r"cmd /crd /s /q C:\y", [r"rd /s /q C:\y"]),
        (
            "cmd",
            r'powershell -NoProfile -ep bypass -Command "Get-Item a; Remove-Item C:\y"',
            ["Get-Item a", r"Remove-Item C:\y"],
        ),
        ("cmd", 'powershell "Get-Item a; rm C:\\y"', ["Get-Item a", "rm C:\\y"]),
        ("powershell", "pwsh -c Remove-Item C:\\y", ["Remove-Item C:\\y"]),
        # A program started without a shell can be one.
        (NO_SHELL, 'bash -c "a; rm -rf /x"', ["a", "rm -rf /x"]),
        (NO_SHELL, 'git commit -m "a; rm -rf /x"', ["git commit -m a; rm -rf /x"]),
        # It runs a file: nothing to look at.
        ("bash", "bash run.sh x.conf", ["bash run.sh x.conf"]),
        ("bash", "python -c 'rm /x'", ["python -c rm /x"]),
    ],
)
def test_what_a_shell_is_given_is_commands(shell, line, commands) -> None:
    assert _commands(line, shell) == commands


@pytest.mark.parametrize("shell", ["bash", "powershell", None])
def test_redirections_and_comments_are_not_words_of_a_command(anywhere, shell) -> None:
    read = read_line('cp a /srv/a 2>&1 > out.txt\ncp b /srv/b 2> "err log" >>all.txt', shell)
    assert [words(command) for command in read.commands] == [
        ["cp", "a", "/srv/a"],
        ["cp", "b", "/srv/b"],
    ]
    assert read.outputs == ("out.txt", "err log", "all.txt")
    assert read_line("npm test > /dev/null 2>&1; dir 2>nul; echo no >&2", shell).outputs == ()
    commented = "# Build; copy to /srv, don't stop\ncp a b # then to /srv\ncurl http://x/#a"
    assert _commands(commented, shell) == ["cp a b", "curl http://x/#a"]


def test_cmd_reads_a_line_its_own_way() -> None:
    # An apostrophe quotes nothing and `#` starts no comment.
    assert _commands("echo 'x & del C:\\y'", "cmd") == ["echo x", "del C:\\y"]
    assert _commands("echo a # b & del C:\\y", "cmd") == ["echo a", "del C:\\y"]
    assert _commands('echo ^"a & del C:\\y ^"', "cmd") == ['echo "a', 'del C:\\y "']
    # It has no `;`, `\\"` escapes nothing and only its first line runs.
    assert len(_commands("git commit -m 'tidy; move /a to /b'", "cmd")) == 1
    assert _commands('echo "a \\" & del C:\\y', "cmd") == ["echo a \\", "del C:\\y"]
    assert _commands("echo a\ndel C:\\y", "cmd") == ["echo a"]
    assert _commands("copy file(1).txt C:\\out", "cmd") == ["copy file(1).txt C:\\out"]
    # A quote that never closes goes on to the end.
    assert read_line('echo "a & del C:\\y', "cmd").commands == ('echo "a & del C:\\y',)


def test_a_shell_that_is_not_known_is_read_as_each_would(maybe_cmd) -> None:
    line = "echo 'x & del C:\\y'"
    assert _commands(line, "bash") == ["echo x & del C:\\y"]
    assert "del C:\\y" in _commands(line)
    assert "del C:\\y" in _commands("echo \\' ; del C:\\y ; echo \\'")


@pytest.mark.parametrize("shell", ["bash", "powershell", None])
@pytest.mark.parametrize(
    "line", ['echo "a; rm /x', "echo 'a\nrm /x", "echo $(cd a; rm /x", "ls\nrm /x > /y '"]
)
def test_what_does_not_close_is_looked_at(anywhere, shell, line) -> None:
    read = read_line(line, shell)
    assert not read.closed and not read.plain
    assert any(command.startswith("rm /x") for command in read.commands), read


def test_the_program_is_after_what_starts_it() -> None:
    for command in (
        "rm /x",
        "sudo -u web rm /x",
        "sudo -- rm /x",
        "env -i A=1 B='2 3' rm /x",
        "A=1 nohup nice -n 5 rm /x",
        "timeout -k 5 30s rm /x",
        "time -p '/bin/rm' /x",
    ):
        assert [word.rsplit("/", 1)[-1] for word in program_words(command)] == ["rm", "x"], command
    assert program_words("A=1") == program_words("sudo -u") == program_words("") == []


def test_odd_lines_are_read_in_no_time(anywhere) -> None:
    import random
    import time

    nested = "rm /x"
    for _ in range(40):
        nested = f"sh -c {nested}"
    started = time.monotonic()
    assert read_line(nested).commands
    for line in (
        "cat <<A <<B " * 300 + "\n" + "x <<A\n" * 3000,
        "$(" * 3000,
        '"$(' * 3000,
        "a=1 " * 5000 + "rm /x",
        "'" * 5001,
        "a > " * 5000,
        "\\" * 5001,
        "((((" * 2000 + "))))" * 2000,
        "if exist a " * 2000,
    ):
        for shell in ("bash", "powershell", "cmd", NO_SHELL, None):
            read_line(line, shell)
    pieces = ["\\", "'", '"', "`", "$(", "(", ")", "{", "}", "<<E", "\n", "E", ">", "&", "|", ";"]
    pieces += [" ", "#", "@'", "'@", "^", "rm", "bash -c ", "cmd /c ", "ssh h ", "powershell ", "a"]
    odd = random.Random(7)
    for _ in range(1500):
        line = "".join(odd.choices(pieces, k=30))
        for shell in ("bash", "powershell", "cmd", NO_SHELL):
            read_line(line, shell)
    assert time.monotonic() - started < 20
