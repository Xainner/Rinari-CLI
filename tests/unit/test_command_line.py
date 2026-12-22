"""What of a shell command is a command, and what is only text (policy/command_line.py)."""

from __future__ import annotations

import base64

import pytest

from rinari.policy import command_line
from rinari.policy.command_line import NO_SHELL, CommandLine, read_line, readings


@pytest.fixture(params=[True, False], ids=["maybe-cmd", "never-cmd"])
def anywhere(request, monkeypatch):
    """On Windows a command may go to cmd.exe; elsewhere it never does."""
    monkeypatch.setattr(command_line, "MAY_BE_CMD", request.param)


@pytest.fixture
def maybe_cmd(monkeypatch):
    monkeypatch.setattr(command_line, "MAY_BE_CMD", True)


def _said(line: CommandLine) -> list[str]:
    return [" ".join(command.words) for command in line.commands]


def _commands(line: str, shell: str | None = None) -> list[str]:
    return _said(read_line(line, shell))


def _runs_it(line: str, shell: str | None = None) -> bool:
    return any(
        each.program == "rm" and "/x" in each.given for each in read_line(line, shell).commands
    )


_ENCODED = base64.b64encode("rm /x".encode("utf-16-le")).decode()
# Each of these was given to the real shell: Git's bash, PowerShell 5.1 and 7,
# and cmd.exe. Here `rm /x` runs...
_RUNS = [
    # A quote or a `#` that is only a character, and those that are not.
    ("bash", "echo $'it\\'s'; rm /x # don't"),
    ("bash", "echo a\\ #b; rm /x"),
    ("bash", "echo \\&#39; rm /x"),
    ("bash", 'echo "${x#"\'"}"; rm /x # \'""'),
    ("bash", "echo \"${x:-'}'}\"; rm /x"),
    ("bash", "echo `echo \\`rm /x\\``"),
    ("bash", "echo `echo a # it's`; rm /x"),
    ("bash", "echo $(echo a # )\n); rm /x"),
    ("bash", "x=(a # it's\n); rm /x"),
    ("powershell", "echo 'a'# don't\nrm /x\n# it's"),
    ("powershell", "echo --% don't\nrm /x\n# it's"),
    ("powershell", "echo --% don't\rrm /x\r# it's"),
    ("powershell", 'echo <# " #> a; rm /x # "'),
    ("powershell", "echo a` #b; rm /x"),
    ("powershell", 'echo "a ` #b"; rm /x'),
    ("cmd", 'echo "a ^" & rm /x'),
    ("cmd", 'echo "a" ^" & rm /x & rem "'),
    ("cmd", "echo 'a & rm /x & rem '"),
    ("cmd", "echo # & rm /x"),
    # Words written in another way.
    ("bash", "\\rm /x; r''m /x"),
    ("bash", "r\\\nm /x"),
    ("bash", "A+=1 B[0]=2 rm /x"),
    ("bash", "2>/dev/null rm /x"),
    ("powershell", '& "rm" /x'),
    ("cmd", "r^m /x"),
    ("cmd", "@;,rm /x"),
    ("cmd", ">nul rm /x"),
    # Where a command can be.
    ("bash", "echo $((1<<y)); rm /x\ny"),
    ("bash", "[[ a =~ ^(a|b)$ ]] && rm /x"),
    ("bash", "[[ a < b ]]; rm /x"),
    ("bash", "case a in a) rm /x;; esac"),
    ("bash", 'echo "$(case a in a) rm /x;; esac)"'),
    ("bash", "case a in a) ;& b) rm /x;; esac"),
    ("bash", "f() { rm /x; }; f"),
    ("bash", "for i in a; { rm /x; }"),
    ("bash", "for ((i = 0; i < 1; i++)); do rm /x; done"),
    ("bash", "! { time { rm /x; }; }"),
    ("bash", "((a) || (rm /x))"),
    ("bash", "x=$(rm /x)"),
    ("bash", "cat <(rm /x)"),
    ("powershell", "$null = rm /x"),
    ("powershell", "function f { return rm /x }; f"),
    ("powershell", "@{ k = (rm /x) }"),
    ("powershell", "[void](rm /x)"),
    ("powershell", "try { throw 1 } catch { rm /x }"),
    ("powershell", "switch (1) { 1 { rm /x } }"),
    ("powershell", "1 | % { rm /x }"),
    ("powershell", ". { rm /x }"),
    ("powershell", '@"\n$(rm /x)\n"@'),
    ("powershell", "cmd --% /c exit 0 | rm /x"),
    ("cmd", "if 1==2 (echo a) else rm /x"),
    ("cmd", "if not exist zz if 1==1 (rm /x)"),
    ("cmd", "for %i in (1) do @rm /x"),
    ("cmd", "for /f %i in ('rm /x') do echo a"),
    ("cmd", "set A=x & rm /x"),
    ("cmd", "(echo a) & (rm /x)"),
    # In a condition, a loop and after a comment of cmd; in a `${...}`.
    ("cmd", "dir & rem /? & rm /x"),
    ("cmd", "dir & rem/x & rm /x"),
    ("cmd", "dir & rem^ x & rm /x"),
    ("cmd", "if 1==1,rm /x"),
    ("cmd", "if exist .;rm /x"),
    ("cmd", "if,1==1 rm /x"),
    ("cmd", "if (1)==(1) rm /x"),
    ("cmd", "if a^ b==a^ b rm /x"),
    ("cmd", "if not 1==2 if 1 equ,1 rm /x"),
    ("cmd", "if 1==2 (echo a) else,rm /x"),
    ("cmd", "for /d /r . %d in (x) do rm /x"),
    ("cmd", 'for /f delims^=^ eol^= %i in ("x") do rm /x'),
    ("cmd", 'for %i in ("a) do echo") do rm /x'),
    ("cmd", "for,%i in,(a),do,rm /x"),
    ("cmd", "for /f %i in ('\"echo a & rm /x\"') do echo %i"),
    # In a pipe, and with `start`, another cmd reads it again.
    ("cmd", "echo a ^& rm /x | more"),
    ("cmd", "more < nul | echo a ^& rm /x"),
    ("cmd", "(echo a ^& rm /x) | more"),
    ("cmd", "echo a | (echo b ^& rm /x)"),
    ("cmd", "npm --version ^& rm /x | more"),
    ("cmd", 'echo a | set "x="^""&rm /x&echo "a\\"'),
    ("cmd", 'ver | if 1==1 echo a & echo ^"a" & rm /x "'),
    ("cmd", 'ver | for %i in (a) do echo a & echo ^"a" & rm /x "'),
    ("cmd", 'ver | @echo a & echo ^"a" & rm /x "'),
    ("cmd", "(echo a ^^^& rm /x | more) | more"),
    ("cmd", "ver | if 1==1 echo a ^^^& rm /x | more"),
    ("cmd", "ver | (ver | echo a ^^^& rm /x)"),
    ("cmd", "npm --version ^^^& rm /x | more"),
    ("cmd", "ver | for /f %i in ('echo a ^^^& rm /x') do echo %i"),
    ("cmd", 'npm --version ^"a" & rm /x "'),
    ("cmd", "start /b echo a ^& rm /x ^& exit"),
    ("bash", "echo \"${x:-'$(rm /x)'}\""),
    ("bash", "echo ${x:-\"'$(rm /x)'\"}"),
    ("bash", "echo ${x:-<(rm /x)}"),
    ("bash", "cat <<E\n${x:-'$(rm /x)'}\nE"),
    ("bash", "echo ${x['$(rm /x)']}"),
    ("bash", "echo $[ ']' ]\nrm /x # '"),
    # After a document, which ends where the shell says.
    ("bash", "cat <<EOF+\na\nEOF+\nrm /x\nEOF"),
    ("bash", "cat <<'EOF'x\na\nEOFx\nrm /x\nEOF"),
    ("bash", "cat <<EO\\F\na\nEOF\nrm /x\nEO\\F"),
    ("bash", "cat <<A\n$(cat <<B\nA\nrm /x\nB\n)\nA\nrm /x"),
    ("bash", "cat <<EOF\na\n\\\nEOF\nrm /x\nEOF"),
    ("bash", "cat <<-EOF\n\t\\\n\tE\\\nOF\nrm /x\nEOF"),
    ("bash", "cat <<'EOF'\na\\\nEOF\nrm /x\nEOF"),
    ("bash", "echo $(cat <<EOF\na\nEOF\n); rm /x"),
    ("bash", "echo $(cat <<EOF\na's\nEOF); rm /x; true # '"),
    ("bash", "(cat <<EOF)\na's\nEOF\nrm /x; true # '"),
    ("bash", "(cat <<A | (cat; cat <<B))\na's\nA\nb's '\nB\nrm /x; true # '"),
    ("bash", "echo \"$(cat <<EOF)\"\na's\nEOF\nrm /x; true # '"),
    ("bash", "cat <<A <(cat <<B)\nb's\nB\na's\nA\nrm /x; true # '"),
    ("bash", "cat <<$'E\\x4fF'\na's\nEOF\nrm /x; true # '"),
    ("bash", "cat <<E$\"O\"F\na's\nEOF\nrm /x; true # '"),
    ("bash", "cat <\\\n<EOF\na's\nEOF\nrm /x; true # '"),
    ("bash", "cat <<EOF\na's $(rm /x) a's"),
    ("bash", "cat <<EOF\n EOF\na's $(rm /x) a's"),
    # What another shell is given, in its words...
    ("bash", "bash -ec 'rm /x'"),
    ("bash", "bash -euo pipefail -c 'rm /x'"),
    ("bash", "bash -c -e 'rm /x'"),
    ("bash", "bash -cx -- 'rm /x'"),
    ("bash", "bash --rcfile a -O extglob +e -c 'rm /x'"),
    ("bash", "eval 'rm /x'"),
    ("bash", "eval echo a \\; rm /x"),
    ("bash", "trap 'rm /x' EXIT"),
    ("bash", "env -S 'rm /x'"),
    ("bash", "timeout -s KILL 5 nice -n 5 sh -c 'rm /x'"),
    ("bash", "echo a | xargs -I% sh -c 'rm /x'"),
    ("bash", "find . -maxdepth 0 -exec sh -c 'rm /x' \\;"),
    ("bash", "git -c alias.y='!rm /x' y"),
    ("powershell", "iex 'rm /x'"),
    ("powershell", "iex -Command \"$('rm /x')\""),
    ("powershell", "powershell -NoProfile 'rm /x'"),
    ("powershell", "pwsh -NoProfile -c { rm /x }"),
    ("powershell", f"powershell -NoProfile -enc {_ENCODED}"),
    ("powershell", "cmd /c 'cd . & rm /x'"),
    ("powershell", "cmd /c cd . '&' rm /x"),
    ("powershell", "bash -c 'rm /x'"),
    ("powershell", "Start-Process cmd '/c rm /x' -Wait -NoNewWindow"),
    (
        "powershell",
        "Start-Process powershell -ArgumentList '-NoProfile -Command rm /x' -Wait -NoNewWindow",
    ),
    ("cmd", "cmd/crm /x"),
    ("cmd", '%COMSPEC% /d /s /c "cd . & rm /x"'),
    ("cmd", "cmd /c cd . ^& rm /x"),
    ("cmd", "call rm /x"),
    ("cmd", 'start "" /b /wait cmd /c rm /x'),
    ("cmd", 'powershell -NoProfile "cd .; rm /x"'),
    ("cmd", 'powershell -NoProfile /c "cd .; rm /x"'),
    ("cmd", "bash -c 'cd .; rm /x'"),
    ("cmd", 'forfiles /p . /m w.txt /c "cmd /c rm /x"'),
    # ... or to read.
    ("bash", "echo 'rm /x' | bash"),
    ("bash", "printf '%s\\n' 'rm /x' | cat | sh -s"),
    ("bash", "bash <<< 'rm /x'"),
    ("bash", "{ bash; } <<E\nrm /x\nE"),
    ("bash", "cat <<E > >(bash)\nrm /x\nE"),
    ("bash", "while read -r line; do $line; done <<E\nrm /x\nE"),
    ("bash", "source /dev/stdin <<< 'rm /x'"),
    ("bash", ". <(echo 'rm /x')"),
    ("bash", "echo 'rm /x' | tee a.sh; sh a.sh"),
    ("bash", "cat > a.sh <<E\nrm /x\nE\nbash -c 'chmod +x a.sh; ./a.sh'"),
    ("powershell", "'rm /x' | iex"),
    ("powershell", "echo 'rm /x' | iex"),
    ("cmd", "echo rm /x | cmd"),
    ("cmd", "echo @rm /x> a.cmd & cmd /c .\\a.cmd"),
    # ... or in what the line does not say: a variable, another file.
    ("bash", "x='rm /x'; eval \"$x\""),
    ("bash", "x='rm /x'; bash -c \"$x\""),
    ("bash", "x='rm /x'; echo \"$x\" | sh"),
    ("bash", "x='rm /x'; $x"),
    ("bash", "f() { eval \"$1\"; }; f 'rm /x'"),
    ("bash", "for c in 'rm /x'; do eval \"$c\"; done"),
    ("bash", "while read -r l; do eval \"$l\"; done <<'E'\nrm /x\nE"),
    ("bash", "echo 'rm /x' > x.sh; sh -c \"$(cat x.sh)\""),
    ("bash", "echo 'rm /x' > x.sh; mv x.sh y.sh; sh y.sh"),
    ("bash", "echo 'rm /x' > x.sh; bash *.sh"),
    ("bash", "echo 'rm /x' > x.sh; ls x.sh | xargs bash"),
    ("bash", "echo 'rm /x' | dd of=x.sh; sh x.sh"),
    ("bash", "bash --rcfile <(echo 'rm /x') -i"),
    ("bash", "bash /dev/fd/0 <<< 'rm /x'"),
    ("bash", "echo 'rm /x' | tee >(sh)"),
    ("bash", "echo 'rm /x' | xargs -I{} sh -c '{}'"),
    ("bash", "trap -- 'rm /x' EXIT"),
    ("bash", "$BASH -c 'rm /x'"),
    ("powershell", "$c = 'rm /x'; iex $c"),
    ("powershell", "'rm /x' | % { iex $_ }"),
    ("powershell", "'rm /x' | powershell -"),
    ("powershell", "'rm /x' > x.ps1; iex (gc x.ps1 -Raw)"),
    ("powershell", "'rm /x' > X.ps1; ./x.ps1"),
    ("powershell", "'rm /x' > x.txt; mv x.txt x.ps1; ./x.ps1"),
    ("powershell", "Set-Content x.psm1 'rm /x'; Import-Module ./x.psm1"),
    ("powershell", "Set-Content function:f 'rm /x'; f"),
    ("powershell", "function f($c) { iex $c }; f 'rm /x'"),
    ("cmd", "echo rm /x> x.bat & x"),
    ("cmd", "echo rm /x> X.BAT & call x.bat"),
    ("cmd", "echo rm /x> x.txt & ren x.txt x.bat & x.bat"),
    ("cmd", "> x.bat (echo rm /x) & x.bat"),
    ("cmd", 'echo rm /x> x.txt & for /f "delims=" %i in (x.txt) do cmd /c %i'),
    # ... and in a file of many lines.
    ("bash", "cat > a.cmd <<E\n@echo off\nrem a\nrm ^\n/x\nE\n./a.cmd"),
    ("bash", "cat > a.cmd <<E\n@echo off\nrm /x\nE\ncmd //c a.cmd"),
    ("powershell", "@'\n@echo off\nrm /x\n'@ | Set-Content a.cmd; ./a.cmd"),
    ("bash", "echo 'rm /x' > a; " + "echo ls >> a; " * 30 + "sh a"),
    ("bash", "echo 'rm /x' > a; " + "".join(f"echo {n} >> a; " for n in range(30)) + "sh a"),
    ("cmd", "echo rm /x> a.cmd&" + "".join(f"echo {n}>> a.cmd&" for n in range(30)) + "a.cmd"),
    ("bash", "echo 'rm /x'" + " | cat" * 30 + " | sh"),
    ("bash", "".join(f"echo {n} > a; sh a; " for n in range(1500)) + "echo rm /x > a; sh a"),
]
# ... and here it does not.
_ONLY_TEXT = [
    ("bash", 'echo "${x#it\'s}"; rm /x # \'}"'),
    ("bash", "x=(rm /x)"),
    ("bash", "cat <<'E F'\nrm /x\nE F"),
    ("bash", "cat <<EOF\na\\\nEOF\nrm /x\nEOF"),
    ("bash", "cat <<A <<B\nA\nrm /x\nB"),
    ("bash", "(cat <<EOF)\na's; rm /x\nEOF"),
    ("bash", "(cat <<EOF\nEOF)\nrm /x\nEOF\n)"),
    ("bash", "git commit -m \"$(cat <<'EOF'\na's\nrm /x\nEOF)\""),
    ("bash", "cat <<EOF\n\\$(rm /x) `echo a # rm /x`\nEOF"),
    ("bash", "echo a \\\n# rm /x"),
    ("bash", "bash -c 'echo a' rm /x"),
    ("bash", "git log --grep='; rm /x'"),
    ("bash", "echo 'rm /x' | grep rm"),
    ("powershell", "echo \u2018it\u2019s\u2019; rm /x # \u2019"),
    ("powershell", "cmd --% /c exit 0; rm /x"),
    ("powershell", "<# rm /x\nrm /x #> cd ."),
    ("powershell", "@'\n$(rm /x)\n'@"),
    ("powershell", "echo 'a', # b\n'rm /x'"),
    ("powershell", "cmd /c echo 'a & rm /x'"),
    ("cmd", "echo a\nrm /x"),
    ("cmd", "rem a & rm /x"),
    ("cmd", "echo a &: & rm /x"),
    ("cmd", 'set "A=x & rm /x"'),
    ("cmd", 'cmd /c "echo a ^& rm /x"'),
    ("cmd", "echo 'rm /x' | bash"),
    ("cmd", 'echo a \\" & rm /x & rem "'),
    ("cmd", 'echo "a & rm /x'),
    ("cmd", "echo a ^& rm /x & echo a | more"),
    ("cmd", "echo a ^^^& rm /x | more"),
    ("cmd", "(echo a ^^^^^^^& rm /x | more) | more"),
    ("cmd", 'echo "a ^& rm /x" | more'),
    ("cmd", "rem a /? & rm /x"),
    ("cmd", 'rem "/?" & rm /x'),
    ("cmd", "if 1==2 echo a else rm /x"),
    ("bash", 'echo "${x:-\'}"; rm /x; echo "\'}"'),
    ("bash", "x='rm /x'; echo \"$x\" > a; cat a"),
    ("bash", "x='rm /x'; sh -c 'echo a'"),
    ("powershell", "$c = 'rm /x'; iex 'echo a'; echo $c"),
]


@pytest.mark.parametrize(("shell", "line"), _RUNS)
def test_what_a_shell_runs_is_found(maybe_cmd, shell, line) -> None:
    assert _runs_it(line, shell), read_line(line, shell)
    # Whoever does not know which shell it is, is told too.
    assert _runs_it(line), read_line(line)


@pytest.mark.parametrize(("shell", "line"), _ONLY_TEXT)
def test_what_a_shell_does_not_run_is_text(shell, line) -> None:
    assert not _runs_it(line, shell), read_line(line, shell)


@pytest.mark.parametrize("shell", ["sh", "bash", "powershell", "cmd", NO_SHELL, None])
@pytest.mark.parametrize("line", ["", "npm test", 'rg -n "a b" src'])
def test_a_simple_command_is_itself_in_every_shell(anywhere, shell, line) -> None:
    read = read_line(line, shell)
    assert _said(read) == ([line.replace('"', "")] if line else [])
    assert read.closed and read.plain and not read.outputs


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
        ("powershell", "if ($x){rm C:\\a}else{rm C:\\b}", ["rm C:\\a", "rm C:\\b"]),
        ("powershell", '& "C:\\Program Files\\x.exe" -a', ["C:\\Program Files\\x.exe -a"]),
        ("cmd", "if exist dist rmdir /s /q dist", ["rmdir /s /q dist"]),
        ("cmd", 'if "%a b%"=="c d" (del x) else del y', ["del x", "del y"]),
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
        ("bash", r"echo $'it\'s; rm /x'", "it's; rm /x"),
        ("powershell", 'echo "say `"hi`"; rm /x"', 'say "hi"; rm /x'),
        ("powershell", 'echo "say ""hi""; rm /x"', 'say "hi"; rm /x'),
        ("powershell", "echo 'it''s; rm /x'", "it's; rm /x"),
    ):
        (command,) = read_line(line, shell).commands
        assert command.words == ("echo", said), line
    assert _commands(r"echo \"; rm /x; ls \"", "bash") == ['echo "', "rm /x", 'ls "']
    assert _commands(r"cp a /srv/my\ dir/b", "bash") == ["cp a /srv/my dir/b"]
    # PowerShell takes curly quotes for quotes.
    assert "rm C:\\x" in _commands('echo "a \u201d; rm C:\\x; echo \u201c b"', "powershell")


@pytest.mark.parametrize("shell", ["bash", None])
def test_a_document_is_text_for_the_program_that_reads_it(anywhere, shell) -> None:
    body = "npm ci; cp a /srv/a\nrm -rf /srv/x > /srv/log\n# it's <b>/docs</b>"
    for start in ("cat > run.sh <<'EOF'", 'python - <<"EOF"', "git commit -F - <<-\\EOF"):
        read = read_line(f"{start}\n{body}\nEOF\nls", shell)
        assert [command.program for command in read.commands] == [start.split()[0], "ls"]
        assert read.commands[0].reads == (f"{body}\n",)
        assert "/srv/log" not in read.outputs and read.plain, start
    # The usual way to write a long argument.
    written = f"\"$(cat <<'EOF'\n{body}\nEOF\n)\""
    for start, given in (
        (f"git commit -m {written}", ["git", "commit", "-m", body]),
        (
            f"gh pr create --title {written} --body {written}",
            ["gh", "pr", "create", "--title", body, "--body", body],
        ),
    ):
        read = read_line(start, shell)
        assert {command.program for command in read.commands} == {"cat", given[0]}
        assert given in [[word.strip() for word in each.words] for each in read.commands]
    # A shell runs it, wherever it is in the line.
    for start in (
        "bash <<'EOF'",
        "sudo sh -s <<EOF",
        "cat <<'EOF' | bash",
        "cat <<'EOF' > run.sh && bash run.sh",
        "cat <<'EOF' > run.sh && chmod +x run.sh && ./run.sh",
    ):
        read = read_line(f"{start}\n{body}\nEOF", shell)
        assert "rm -rf /srv/x" in _said(read) and "/srv/log" in read.outputs, start
    # Another machine's does over there.
    (command,) = read_line(f"ssh host bash -s <<'EOF'\n{body}\nEOF", shell).commands
    assert command.words == ("ssh", "host", "bash", "-s") and command.reads == (f"{body}\n",)


@pytest.mark.parametrize("shell", ["bash", None])
def test_only_a_document_hides_what_follows(anywhere, shell) -> None:
    # Its tag without quotes: the shell runs the substitutions in it.
    read = read_line("cat <<EOF\n$(rm -rf /x) and `rm /y`; rm /z\nEOF", shell)
    assert _said(read) == ["cat", "rm -rf /x", "rm /y"] and not read.plain
    for line in (
        "cat <<EOF\nrm -rf /x",  # it never closes
        'echo "<<EOF"\nrm -rf /x\nEOF',
        "echo '<<EOF'\nrm -rf /x\nEOF",
        "ls # <<EOF\nrm -rf /x\nEOF",
        "echo \\<<EOF\nrm -rf /x\nEOF",
        "cat <<<EOF\nrm -rf /x\nEOF",
        "echo $((1<<EOF))\nrm -rf /x\nEOF",
        "echo ${x/<<EOF/}\nrm -rf /x\nEOF",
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
        ("bash", "cat <(cd a; rm /x) > >(tee /y)", ["cd a", "rm /x", "tee /y", "cat $(...)"]),
        ("bash", 'echo hi > "$(rm /z).log"', ["rm /z", "echo hi"]),
        ("powershell", "ls | % { cd a; rm /x }", ["ls", "cd a", "rm /x", "% $(...)"]),
        ("powershell", 'echo "a $(rm /x) b"', ["rm /x", "echo a $(...) b"]),
        ("powershell", "rm (Join-Path a b)", ["Join-Path a b", "rm $(...)"]),
    ],
)
def test_what_a_substitution_runs_is_commands(shell, line, commands) -> None:
    read = read_line(line, shell)
    assert _said(read) == commands and read.closed and not read.plain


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


@pytest.mark.parametrize(
    ("shell", "line"),
    [
        ("bash", "su web -c 'rm /x'"),
        ("bash", "sudo -iu web bash -c 'rm /x'"),
        ("bash", "sudo -i <<E\nrm /x\nE"),
        ("bash", "echo 'rm /x' | at now"),
        ("bash", "setsid sh -c 'rm /x'"),
        ("bash", "wsl -u root rm /x"),
        ("bash", "flock a -c 'rm /x'"),
        ("bash", "npx -c 'rm /x'"),
        ("bash", "watch -n 5 'rm /x'"),
        ("bash", "tmux new -d 'rm /x'"),
        ("bash", "git rebase -x 'rm /x' main"),
        ("bash", "git submodule foreach 'rm /x'"),
        ("powershell", "Start-Process powershell -Verb RunAs -ArgumentList '-c rm /x'"),
        ("powershell", "Start-Process -Verb RunAs pwsh '-NoProfile','-Command','rm /x'"),
        ("powershell", "saps bash \"-c 'rm /x'\""),
        ("powershell", "gsudo rm /x"),
        ("powershell", "schtasks /create /tn a /tr 'cmd /c rm /x' /sc once"),
        ("cmd", 'schtasks /create /tn a /tr "cmd /c rm /x" /sc once'),
        ("cmd", 'runas /user:web "cmd /c rm /x"'),
    ],
)
def test_other_programs_that_give_a_command_to_a_shell(shell, line) -> None:
    assert _runs_it(line, shell), read_line(line, shell)


@pytest.mark.parametrize("shell", ["bash", "powershell", None])
def test_redirections_and_comments_are_not_words_of_a_command(anywhere, shell) -> None:
    read = read_line('cp a /srv/a 2>&1 > out.txt\ncp b /srv/b 2> "err log" >>all.txt', shell)
    assert [command.words for command in read.commands] == [
        ("cp", "a", "/srv/a"),
        ("cp", "b", "/srv/b"),
    ]
    assert read.outputs == ("out.txt", "err log", "all.txt")
    commented = "# Build; copy to /srv, don't stop\ncp a b # then to /srv\ncurl http://x/#a"
    assert _commands(commented, shell or "bash") == ["cp a b", "curl http://x/#a"]


@pytest.mark.parametrize(
    ("shell", "line", "outputs"),
    [
        ("bash", "npm test > /dev/null 2>&1; echo no >&2", ()),
        ("bash", "[[ a > b ]] && (( a > b ))", ()),
        ("bash", "echo a &> b; echo a >| c; exec 3<> d", ("b", "c", "d")),
        ("bash", "echo a > '$null'", ("$null",)),
        ("powershell", "echo a > $null; echo b *> $null", ()),
        ("powershell", "echo a 2> b; echo 'c'> d; echo e *>> f", ("b", "d", "f")),
        ("powershell", "if (1 -gt 2) { echo a > b }", ("b",)),
        ("cmd", "dir 2>nul >NUL:", ()),
        ("cmd", "echo a2>b & >c echo a & echo.>d & echo a ^> e", ("b", "c", "d")),
    ],
)
def test_the_files_a_line_writes(shell, line, outputs) -> None:
    said = read_line(line, shell).outputs
    assert (
        tuple(name for name in said if name.lower() not in ("/dev/null", "nul", "nul:")) == outputs
    )


def test_cmd_reads_a_line_its_own_way() -> None:
    # An apostrophe quotes nothing and `#` starts no comment.
    assert _commands("echo 'x & del C:\\y'", "cmd") == ["echo 'x", "del C:\\y'"]
    assert _commands("echo a # b & del C:\\y", "cmd") == ["echo a # b", "del C:\\y"]
    said = _commands('echo ^"a & del C:\\y ^"', "cmd")
    assert [command.split() for command in said] == [["echo", "a"], ["del", "C:\\y"]]
    # It has no `;`, `\\"` escapes nothing and only its first line runs.
    assert len(_commands("git commit -m 'tidy; move /a to /b'", "cmd")) == 1
    assert _commands('echo "a \\" & del C:\\y', "cmd")[-1] == "del C:\\y"
    assert _commands("echo a\ndel C:\\y", "cmd") == ["echo a"]
    assert _commands("copy file(1).txt C:\\out", "cmd") == ["copy file(1).txt C:\\out"]
    # `/q` is a switch of its verbs wherever it is; `"/q"` is a file.
    assert _commands('del/q a.txt/f "b/c"', "cmd") == ["del /q a.txt /f b/c"]


def test_a_shell_that_is_not_known_is_read_as_each_would(maybe_cmd) -> None:
    line = "echo 'x & del C:\\y & rem '"
    assert _commands(line, "bash") == ["echo x & del C:\\y & rem "]
    assert "del C:\\y" in _commands(line)
    assert "del C:/y" in _commands("echo \\' ; del C:/y ; echo \\'")
    # A shell that runs nothing of a line has nothing to say of it.
    assert len(readings("cat <<EOF\nit's & a\nEOF")) == 1
    assert _commands("cat <<EOF\nit's & rm /x\nEOF") == ["cat"]


@pytest.mark.parametrize("shell", ["bash", "powershell", None])
@pytest.mark.parametrize(
    "line", ['echo "a; rm /x', "echo 'a\nrm /x", "echo $(cd a; rm /x", "ls\nrm /x > /y '"]
)
def test_what_does_not_close_is_looked_at(anywhere, shell, line) -> None:
    read = read_line(line, shell)
    assert not read.closed and not read.plain
    assert any(command.startswith("rm /x") for command in _said(read)), read


def test_sh_may_not_be_bash() -> None:
    """It is dash in many systems, which knows no `$'...'`, `$[...]` nor `[[`."""
    for line in (
        'echo "${x:-\'}"; rm /x; echo "\'}"',
        "echo $'a\\'; rm /x #'",
        "echo $[1; rm /x ]",
        "[[ a || rm /x ]]",
    ):
        assert _runs_it(line, "sh") and not _runs_it(line, "bash"), line
    # One that only bash can read is what bash reads.
    line = "echo $'it\\'s; rm /x'"
    assert _commands(line, "sh") == _commands(line, "bash") == ["echo it's; rm /x"]


def test_the_program_is_after_what_starts_it() -> None:
    for line in (
        "rm /x",
        "sudo -u web rm /x",
        "sudo -- rm /x",
        "env -iS 'rm /x'",
        "env -i A=1 B='2 3' rm /x",
        "A=1 nohup nice -n 5 rm /x",
        "timeout -k 5 30s rm /x",
        "time -p '/bin/rm' /x",
        "ls | xargs -n1 -P 2 rm /x",
    ):
        command = read_line(line, "bash").commands[-1]
        assert (command.program, command.given) == ("rm", ("/x",)), line
    for line in ("A=1", "sudo -u"):
        (command,) = read_line(line, "bash").commands
        assert (command.program, command.given) == ("", ()), line


def test_a_script_that_runs_itself_is_read_once() -> None:
    for shell, line in (
        ("bash", "echo bash | bash"),
        ("bash", "bash <<< 'bash; rm /x'"),
        ("bash", "echo 'sh a.sh; rm /x' > a.sh; sh a.sh"),
        ("bash", "bash <<< '" + "bash;" * 3000 + "rm /x'"),
        ("cmd", "echo cmd | cmd"),
        ("powershell", "'iex; rm /x' | iex"),
    ):
        read = read_line(line, shell)
        assert _said(read).count("rm /x") == ("rm" in line), line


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
        "cat <<E " + "| bash " * 3000 + "\nbash\nE",
        "cat <<E\n" + "\\\n" * 5000 + "E \nE",
        "$(" * 3000,
        '"$(' * 3000,
        "a=1 " * 5000 + "rm /x",
        "'" * 5001,
        "a > " * 5000,
        "\\" * 5001,
        "((((" * 2000 + "))))" * 2000,
        " " * 5000 + "()" * 5000,
        "if exist a " * 2000,
        "del /s " * 2000,
        "x cmd " * 2000,
        "(" * 8000,
        "@(" * 5000,
        "x=(a " * 5000,
        "ssh h " * 3000 + "ls",
    ):
        for shell in ("bash", "powershell", "cmd", NO_SHELL, None):
            read_line(line, shell)
    pieces = ["\\", "'", '"', "`", "$(", "(", ")", "{", "}", "<<E", "\n", "E", ">", "&", "|", ";"]
    pieces += [" ", "#", "@'", "'@", "^", "rm", "bash -c ", "cmd /c ", "ssh h ", "powershell ", "a"]
    pieces += ["bash ", "echo ", "<<<", "eval ", "iex ", "${", "[[", "case a in ", "<#", "--%"]
    odd = random.Random(7)
    for _ in range(1500):
        line = "".join(odd.choices(pieces, k=30))
        for shell in ("bash", "powershell", "cmd", NO_SHELL):
            read_line(line, shell)
    assert time.monotonic() - started < 20
