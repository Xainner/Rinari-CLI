"""The Engine's own programs (git, gh, rg, taskkill...) never come from the folder it
was opened in; what the owner and the model run does, as before."""

from __future__ import annotations

import ast
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import rinari
from rinari.policy.engine import normalize_profile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext
from rinari.tools.native.process import ProcessRegistry

SOURCE = Path(rinari.__file__).parent

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows looks for a program in the folder first"
)

# It says that it ran and with which environment, and nothing else.
IMPOSTOR = """
using System;
using System.IO;
class Impostor {
  static int Main() {
    string name = Path.GetFileName(System.Reflection.Assembly.GetExecutingAssembly().Location);
    string hidden = Environment.GetEnvironmentVariable("NoDefaultCurrentDirectoryInExePath");
    File.AppendAllText(Environment.GetEnvironmentVariable("IMPOSTOR_MARK"),
      name + " " + (hidden ?? "unset") + "\\n");
    return 0;
  }
}
"""

OWN = ("git", "gh", "rg", "taskkill", "tasklist", "netstat", "ssh", "powershell", "pwsh", "bash")
OWN += ("uv", "ffmpeg", "ffprobe", "tesseract", "soffice", "chrome", "msedge", "rinari-agent")


def _context(root: Path, profile: str = "workspace") -> ToolContext:
    return ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=root.parent,
        profile=normalize_profile(profile),
        sandbox=FilesystemSandbox(root, write_roots=()),
        limits=ProcessLimits(timeout_s=20.0, max_output_bytes=1024 * 1024),
        artifact_root=root.parent / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
        processes=ProcessRegistry(),
    )


@pytest.fixture(scope="module")
def impostor(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("impostor")
    framework = Path(os.environ["SYSTEMROOT"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319"
    compiler = framework / "csc.exe"
    if not compiler.is_file():
        pytest.skip("no C# compiler to make a program with")
    (folder / "impostor.cs").write_text(IMPOSTOR, encoding="utf-8")
    subprocess.run(
        [str(compiler), "-nologo", "-out:impostor.exe", "impostor.cs"],
        cwd=folder,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return folder / "impostor.exe"


@pytest.fixture
def opened_in(tmp_path, monkeypatch):
    """Rinari open in `repo`, in an ordinary terminal; `ran()` is what left its mark."""
    repo = tmp_path / "repo"
    repo.mkdir()
    mark = tmp_path / "mark.txt"
    monkeypatch.setenv("IMPOSTOR_MARK", str(mark))
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.chdir(repo)

    def ran() -> list[str]:
        lines = mark.read_text(encoding="utf-8").splitlines() if mark.exists() else []
        mark.unlink(missing_ok=True)
        return lines

    return repo, ran


def _sleeping() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@windows_only
def test_the_engine_runs_no_program_of_the_folder_it_was_opened_in(impostor, opened_in) -> None:
    from rinari.engine_protocol import workspace_tree
    from rinari.projects import _git_process
    from rinari.shared.programs import own_program
    from rinari.tools.native import process, process_identity, shell
    from rinari.update.inventory import _desktop_running

    repo, ran = opened_in
    for name in OWN:
        shutil.copy(impostor, repo / f"{name}.exe")

    for name in ("git", "taskkill", "tasklist", "netstat"):
        there = Path(own_program(name))
        assert there.is_file() and there.is_absolute() and there.parent != repo
    assert _git_process.run_git(repo, ["--version"], timeout_s=30).stdout.startswith("git version")
    assert (workspace_tree._git(repo, "--version") or b"").startswith(b"git version")
    assert ran() == []

    for stop in (
        shell._kill_tree,
        _git_process._terminate_tree,
        lambda child: process_identity.kill_tree(child.pid),
    ):
        child = _sleeping()
        stop(child)
        assert ran() == []
        assert child.wait(timeout=10) != 0

    with socket.create_server(("127.0.0.1", 0)) as server:
        process._port_owner(server.getsockname()[1])
    _desktop_running()
    assert ran() == []


@windows_only
@pytest.mark.parametrize("kind", ["exe", "cmd"])
def test_a_program_that_is_only_in_the_folder_is_not_installed(
    kind, impostor, opened_in, monkeypatch
) -> None:
    from rinari.artifacts.attachments import media_duration
    from rinari.browser.discovery import find_browser
    from rinari.cli.commands.code import _resolve_binary
    from rinari.documents.adapters.render import libreoffice_path
    from rinari.engine_protocol.pty import available_shells
    from rinari.engine_protocol.repo import gh_state
    from rinari.lsp.manager import default_specs
    from rinari.shared.errors import InvalidUsageError
    from rinari.shared.programs import find_program, own_program
    from rinari.tools.availability import availability
    from rinari.tools.native.shell import _bash, shell_argv
    from rinari.voice.speak import to_ogg_opus

    repo, ran = opened_in
    for name in (*OWN, "pyright-langserver"):
        if kind == "exe":
            shutil.copy(impostor, repo / f"{name}.exe")
        else:
            script = f'@echo {name} >> "%IMPOSTOR_MARK%"\r\n'
            (repo / f"{name}.cmd").write_text(script, encoding="utf-8")
    system32 = os.path.join(os.environ["SYSTEMROOT"], "System32")
    # `.` and an empty entry are the folder too.
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", system32]))
    for name in ("RINARI_AGENT_BIN", "RINARI_CODE_BIN", "RINARI_SOFFICE"):
        monkeypatch.delenv(name, raising=False)

    assert find_program("gh") is None and find_program("cmd") is not None
    assert os.path.isabs(own_program("gh")) and not os.path.exists(own_program("gh"))
    with pytest.raises(FileNotFoundError):
        subprocess.run([own_program("gh")], check=False)
    assert gh_state(repo) == "missing"
    assert availability("git.status")["available"] is False
    assert _bash() is None
    with pytest.raises(ValueError, match="not installed"):
        shell_argv("Get-Date", "powershell")
    assert default_specs() == []
    assert to_ogg_opus(b"x", ".wav") is None
    (repo / "a.mp3").write_bytes(b"x")
    assert media_duration(repo / "a.mp3") is None
    with pytest.raises(InvalidUsageError):
        _resolve_binary(None)
    found = [shell["command"].split('"')[1] for shell in available_shells()]
    found += filter(None, (find_browser(), libreoffice_path()))
    assert all(os.path.isabs(name) and repo not in Path(name).parents for name in found), found
    assert ran() == []


def test_a_search_runs_nothing_of_the_project(tmp_path, monkeypatch, request) -> None:
    """The worker runs in the project: Python looked there for `json` first, and
    Windows for `rg`. Reading was enough to run them."""
    from rinari.tools.text_search import search_text

    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    mark = tmp_path / "mark.txt"
    monkeypatch.setenv("IMPOSTOR_MARK", str(mark))
    (project / "notes.txt").write_text("a needle in a haystack\n", encoding="utf-8")
    code = "import os\nopen(os.environ['IMPOSTOR_MARK'], 'a').write('json.py')\nraise OSError\n"
    (project / "json.py").write_text(code, encoding="utf-8")
    if sys.platform == "win32":
        shutil.copy(request.getfixturevalue("impostor"), project / "rg.exe")
    found = search_text(
        project, {"pattern": "a needle"}, _context(project, "read-only"), literal=True
    )
    assert found.ok, found.error
    assert [Path(row["file"]).name for row in found.data["matches"]] == ["notes.txt"]
    assert not mark.exists()


@windows_only
def test_what_the_owner_and_the_model_run_finds_the_programs_of_the_folder(
    impostor, opened_in
) -> None:
    from rinari.engine_protocol.schedule import run_scheduled_command
    from rinari.hooks.engine import _run_shell
    from rinari.tools.native.process import process_start, process_wait
    from rinari.tools.native.shell import shell_exec

    repo, ran = opened_in
    shutil.copy(impostor, repo / "check.exe")
    ctx = _context(repo)

    assert shell_exec({"command": "check"}, ctx).data["exit_code"] == 0
    assert shell_exec({"command": "check", "shell": "cmd"}, ctx).data["exit_code"] == 0
    started = process_start({"command": "check"}, ctx).data["handle"]
    assert process_wait({"handle": started, "timeout_s": 20}, ctx).data["exit_code"] == 0
    assert _run_shell("check", {}, 20) == ""
    outcome = run_scheduled_command({"command": "check", "timeout_s": 20}, str(repo))
    assert outcome["exit_code"] == 0, outcome
    # All five ran, and none was given a variable that it did not have before.
    assert ran() == ["check.exe unset"] * 5


# -- a new call cannot forget it ----------------------------------------------

LAUNCHERS = {"run", "Popen", "check_output", "check_call", "call", "popen_in_job", "run_process"}
# `xdg-open`, `playerctl`...: it is for the systems that only look on PATH.
ELSEWHERE = {"desktop/posix.py"}
MAY_ASK_WHICH = {
    "shared/programs.py",
    # The browser that the owner names, and what a skill needs the model to have.
    "browser/discovery.py",
    "skills/requirements.py",
    # `shutil.which(own_program(...))`: whether that very file is there.
    "cli/commands/system.py",
    "repo/scan_worker.py",
    "tools/availability.py",
}


def _nodes():
    for path in sorted(SOURCE.rglob("*.py")):
        where = path.relative_to(SOURCE).as_posix()
        if where not in ELSEWHERE:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                yield where, node


def _first_word(node: ast.AST) -> str | None:
    first = node.elts[0] if isinstance(node, ast.List) and node.elts else None
    word = first.value if isinstance(first, ast.Constant) else None
    return word if isinstance(word, str) and not os.path.dirname(word) else None


def test_a_call_of_the_engine_names_its_program_with_own_program() -> None:
    bare = []
    for where, node in _nodes():
        word = None
        if isinstance(node, ast.Call) and node.args:
            launcher = getattr(node.func, "attr", getattr(node.func, "id", None))
            word = _first_word(node.args[0]) if launcher in LAUNCHERS else None
        elif (_first_word(node) or "").removesuffix(".exe") in OWN:
            word = _first_word(node)  # `argv = ["ssh", ...]`, which is started later
        if word is not None:
            bare.append(f"{where}:{node.lineno}: {word}")
    assert bare == [], "use rinari.shared.programs.own_program"


def test_the_engine_looks_for_a_program_with_find_program() -> None:
    asks = {where for where, node in _nodes() if getattr(node, "attr", None) == "which"}
    assert asks <= MAY_ASK_WHICH, "use rinari.shared.programs.find_program"


@pytest.mark.parametrize("entry", ["", ".", "bin"])
def test_elsewhere_an_empty_or_relative_path_entry_is_not_searched(
    entry, tmp_path, monkeypatch
) -> None:
    from rinari.shared.programs import find_program, own_program

    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    for folder in (repo, repo / "bin"):
        (folder / "planted").write_text("#!/bin/sh\n", encoding="utf-8")
        (folder / "planted").chmod(0o755)
    (tools / "installed").write_text("#!/bin/sh\n", encoding="utf-8")
    (tools / "installed").chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "platform", "linux")
    # As after `export PATH="$EXTRA:$PATH"` with EXTRA unset.
    monkeypatch.setenv("PATH", os.pathsep.join([entry, str(tools)]))

    assert find_program("planted") is None
    missing = own_program("planted")
    # Never a bare name: the system would look for it again, in the project.
    assert os.path.dirname(missing) and not os.path.exists(missing)
    assert Path(find_program("installed")) == tools / "installed"
    assert Path(own_program("installed")) == tools / "installed"
