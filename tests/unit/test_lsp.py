"""LSP client/manager tests against a deterministic fake language server.

The fixture (tests/fixtures/fake_lsp_server.py) speaks real LSP framing on
stdio, so these tests cover handshake, framing, capability gating, documents,
diagnostics, crash/timeout behavior, and the tool boundary -- without any
network or installed language server.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from rinari.lsp import (
    LspClient,
    LspError,
    LspManager,
    LspProtocolError,
    LspRequestTimeout,
    LspServerCrashed,
    LspServerSpec,
    encode_message,
    language_id_for_path,
    read_message,
)
from rinari.policy.engine import normalize_profile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext, ToolErrorCode
from rinari.tools.native.lsp import lsp_definition, lsp_rename, lsp_symbols

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "fake_lsp_server.py"

_MANAGERS: list = []
_CLIENTS: list = []


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for manager in _MANAGERS:
        with contextlib.suppress(Exception):
            manager.shutdown_all()
    _MANAGERS.clear()
    for client in _CLIENTS:
        with contextlib.suppress(Exception):
            client.close()
    _CLIENTS.clear()


def _spec(mode: str = "full", request_timeout: float = 10.0) -> LspServerSpec:
    command = [sys.executable, str(FIXTURE)]
    if mode != "full":
        command.append(f"--{mode}")
    return LspServerSpec(
        name=f"fake-{mode}",
        languages=("python",),
        command=tuple(command),
        request_timeout=request_timeout,
    )


def _client(spec: LspServerSpec, root: Path) -> LspClient:
    client = LspClient(spec, root)
    client.start()
    _CLIENTS.append(client)
    return client


def _manager(root: Path, mode: str = "full", request_timeout: float = 10.0) -> LspManager:
    manager = LspManager(root, specs=[_spec(mode, request_timeout)])
    _MANAGERS.append(manager)
    return manager


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "mod.py").write_text(
        "from x import y\n\ndef alpha(x):\n    return x\n", encoding="utf-8"
    )
    return root


@pytest.mark.skipif(sys.platform != "win32", reason="npm installs cmd scripts on Windows")
def test_a_server_that_is_a_cmd_script_starts_and_ends(proj, tmp_path, monkeypatch) -> None:
    from rinari.tools.native.process_identity import started_at

    programs = tmp_path / "programs"
    programs.mkdir()
    (programs / "server.py").write_text(
        "import os, pathlib, runpy\n"
        "pathlib.Path(__file__).with_name('pid').write_text(str(os.getpid()))\n"
        f"runpy.run_path({str(FIXTURE)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    (programs / "fake-langserver.cmd").write_text(
        f'@"{sys.executable}" "%~dp0server.py" %*\r\n', encoding="utf-8"
    )
    monkeypatch.setenv("PATH", f"{programs};{os.environ['PATH']}")
    spec = LspServerSpec(name="fake", languages=("python",), command=("fake-langserver",))
    client = _client(spec, proj)
    assert client.server_info["name"] == "fake"
    server = int((programs / "pid").read_text())
    assert started_at(server) is not None
    client.close()
    assert started_at(server) is None


# -- framing ------------------------------------------------------------------


def test_framing_roundtrip(tmp_path) -> None:
    import io

    payload = {"jsonrpc": "2.0", "id": 1, "result": {"a": "héllo"}}
    stream = io.BytesIO(encode_message(payload))
    assert read_message(stream) == payload
    assert read_message(stream) is None  # EOF


def test_framing_invalid_header() -> None:
    import io

    with pytest.raises(LspProtocolError):
        read_message(io.BytesIO(b"garbage\r\n\r\n"))
    with pytest.raises(LspProtocolError):
        read_message(io.BytesIO(b"Content-Length: zz\r\n\r\n{}"))


# -- handshake ---------------------------------------------------------------


def test_client_handshake_stores_capabilities(proj) -> None:
    client = _client(_spec("full"), proj)
    assert client.alive
    assert client.server_info.get("name") == "fake"
    caps = client.capabilities.get("textDocument", {})
    assert caps.get("definitionProvider") is True
    assert caps.get("renameProvider") is True


def test_language_id_mapping(proj) -> None:
    assert language_id_for_path(proj / "a.py") == "python"
    assert language_id_for_path(proj / "a.ts") == "typescript"
    assert language_id_for_path(proj / "a.txt") is None


# -- manager operations ---------------------------------------------------------


def test_manager_symbols_flattened(proj) -> None:
    manager = _manager(proj)
    symbols = manager.symbols(proj / "src" / "mod.py")
    names = [s["qualified_name"] for s in symbols]
    assert "alpha" in names
    assert "alpha.beta" in names
    alpha = next(s for s in symbols if s["name"] == "alpha")
    assert alpha["line"] == 1  # fixture selectionRange start line 0 -> 1-based
    assert alpha["kind"] == 12


def test_manager_definition_maps_positions(proj) -> None:
    manager = _manager(proj)
    targets = manager.definition(proj / "src" / "mod.py", line=3, column=5)
    assert targets == [
        {"file": str(proj / "src" / "mod.py"), "relative": "src/mod.py", "line": 10, "column": 5}
    ]


def test_manager_references_multiple_files(proj) -> None:
    manager = _manager(proj)
    refs = manager.references(proj / "src" / "mod.py", line=2, column=1)
    assert [r["relative"] for r in refs] == ["src/mod.py", "src/mod.py.more"]
    assert refs[0]["line"] == 2 and refs[0]["column"] == 3
    assert refs[1]["line"] == 3 and refs[1]["column"] == 2


def test_manager_hover_and_signature(proj) -> None:
    manager = _manager(proj)
    hover = manager.hover(proj / "src" / "mod.py", line=3, column=5)
    assert hover["contents"] == "alpha: int"
    sig = manager.signature_help(proj / "src" / "mod.py", line=3, column=5)
    assert sig["active_signature"] == 0
    assert sig["signatures"][0]["label"] == "alpha(x: int, y: str = 'a')"
    assert sig["signatures"][0]["parameters"] == ["x: int", "y: str = 'a'"]


def test_manager_rename_plans_edit_without_applying(proj) -> None:
    manager = _manager(proj)
    plan = manager.rename(proj / "src" / "mod.py", line=3, column=5, new_name="omega")
    assert "src/mod.py" in plan["changes"]
    edits = plan["changes"]["src/mod.py"]
    assert edits[0]["new_text"] == "omega"
    assert (edits[0]["start"], edits[0]["end"]) == ((0, 6), (0, 11))
    original = (proj / "src" / "mod.py").read_text(encoding="utf-8")
    assert "alpha" in original  # file untouched: rename is plan-only

    with pytest.raises(LspError, match="invalid name"):
        manager.rename(proj / "src" / "mod.py", line=3, column=5, new_name="bad")


def test_manager_publish_diagnostics_on_open(proj) -> None:
    (proj / "boom.py").write_text("boom here\n", encoding="utf-8")
    manager = _manager(proj)
    # publishDiagnostics is a server push: poll briefly for it to land (the
    # tool reports the last published state, which settles in <<1s here).
    diags: list = []
    for _ in range(100):
        diags = manager.diagnostics(proj / "boom.py")
        if diags:
            break
        time.sleep(0.02)
    assert [d["message"] for d in diags] == ["boom detected"]
    assert diags[0]["severity"] == 1 and diags[0]["code"] == "E001"
    assert diags[0]["line"] == 1


def test_manager_position_validation(proj) -> None:
    manager = _manager(proj)
    with pytest.raises(LspError):
        manager.definition(proj / "src" / "mod.py", line=0, column=1)


# -- capability gating and availability -----------------------------------------


def test_capability_gating_blocks_unsupported_ops(proj) -> None:
    manager = _manager(proj, mode="minimal")
    assert not manager.supports("python", "definition")
    with pytest.raises(LspError, match="does not support definition"):
        manager.definition(proj / "src" / "mod.py", line=2, column=1)


def test_no_server_for_language_errors(proj) -> None:
    manager = LspManager(proj)  # no specs at all -> no server anywhere
    with pytest.raises(LspError, match="no LSP server available"):
        manager.definition(proj / "src" / "mod.py", line=2, column=1)


def test_unknown_language_errors(proj) -> None:
    manager = _manager(proj)
    (proj / "a.xyz").write_text("x\n", encoding="utf-8")
    with pytest.raises(LspError, match="no LSP language id"):
        manager.symbols(proj / "a.xyz")


# -- lifecycle: crash, timeout, shutdown ----------------------------------------


def test_request_timeout(proj) -> None:
    client = _client(_spec("full", request_timeout=0.5), proj)
    with pytest.raises(LspRequestTimeout):
        client.request("textDocument/hang", {}, timeout=0.5)


def test_crash_detection(proj) -> None:
    client = _client(_spec("crash"), proj)
    assert client.alive
    client.open_document(proj / "src" / "mod.py", "x", "python")  # server exits here
    time.sleep(0.3)
    assert not client.alive
    with pytest.raises(LspServerCrashed):
        client.request(
            "textDocument/definition",
            {"textDocument": {"uri": "file:///x"}, "position": {"line": 0, "character": 0}},
        )


def test_manager_remembers_spawn_failure(tmp_path) -> None:
    broken = LspServerSpec(
        name="broken",
        languages=("python",),
        command=(str(Path("nope-not-a-real-lsp") / "lsp"),),
        startup_timeout=2.0,
    )
    manager = LspManager(tmp_path / "proj", specs=[broken])
    # First attempt fails, is remembered: repeated calls stay fast and None.
    assert manager.server_for("python") is None
    started = time.monotonic()
    assert manager.server_for("python") is None
    assert time.monotonic() - started < 2.0
    with contextlib.suppress(Exception):
        manager.shutdown_all()
    _MANAGERS.append(manager)


def test_shutdown_all_closes_clients(proj) -> None:
    manager = _manager(proj)
    client = manager.server_for("python")
    assert client is not None and client.alive
    process = client._proc
    manager.shutdown_all()
    assert client.closed
    process.wait(timeout=10)
    assert manager.server_for("python") is None  # already torn down


@pytest.fixture
def received(tmp_path, monkeypatch):
    """What the server has read; with a line, waits for it."""
    log = tmp_path / "received.txt"
    monkeypatch.setenv("FAKE_LSP_LOG", str(log))

    def read(until: str | None = None) -> list[str]:
        deadline = time.monotonic() + 10
        while True:
            lines = log.read_text(encoding="utf-8").splitlines()
            if until is None or until in lines:
                return lines
            assert time.monotonic() < deadline, f"{until!r} never arrived: {lines}"
            time.sleep(0.01)

    return read


def test_a_server_is_asked_to_leave_and_leaves_by_itself(proj, received) -> None:
    """It was marked closed first, so `shutdown` never left and it was always killed."""
    client = _client(_spec(), proj)
    client.close()
    # As the protocol has them: an answer to `shutdown`, then `exit`, and no params.
    assert received()[-2:] == ["shutdown", "exit"]
    assert client._proc.returncode == 0  # not the code of a kill
    assert client.closed and not client.alive


@pytest.mark.parametrize("mode", ["stays", "deaf"])
def test_a_server_that_does_not_leave_is_killed(proj, monkeypatch, mode) -> None:
    monkeypatch.setattr("rinari.lsp.client.LEAVE_TIMEOUT", 0.5)
    client = _client(_spec(mode), proj)
    failed = []

    def write() -> None:
        try:  # more than fits in the pipe: with a server that does not read, it waits
            client.notify("textDocument/unanswered", {"text": "x" * 1_000_000})
        except LspServerCrashed as exc:
            failed.append(exc)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(0.5)
    assert writer.is_alive() == (mode == "deaf")
    started = time.monotonic()
    client.close()
    assert client._proc.poll() is not None
    assert time.monotonic() - started < 10
    writer.join(10)
    assert not writer.is_alive() and bool(failed) == (mode == "deaf")


def test_other_calls_fail_while_a_server_is_leaving(proj, received) -> None:
    client = _client(_spec("slow"), proj)
    ended: dict[str, tuple[type, bool]] = {}

    def call(name: str, ask) -> None:
        try:
            ask()
        except Exception as exc:
            ended[name] = (type(exc), client._proc.poll() is None)

    def ask():
        return client.request("textDocument/unanswered")

    waiting = threading.Thread(target=call, args=("waiting", ask))
    waiting.start()
    received(until="textDocument/unanswered with params")
    closing = threading.Thread(target=client.close)
    closing.start()
    received(until="shutdown")
    call("asked", ask)
    call("told", lambda: client.open_document(proj / "src" / "mod.py", "x", "python"))
    waiting.join(10)
    closing.join(10)
    # At once, while it was still there, and none of it reached the server.
    assert ended == dict.fromkeys(("waiting", "asked", "told"), (LspServerCrashed, True))
    assert received()[-2:] == ["shutdown", "exit"]
    assert client._proc.returncode == 0


def test_a_server_is_asked_to_leave_when_the_engine_ends(proj, received) -> None:
    """Most are closed here, where Python makes no new thread."""
    import subprocess

    code = (
        "import sys; from pathlib import Path\n"
        "from rinari.lsp import LspManager, LspServerSpec\n"
        "spec = LspServerSpec('fake', ('python',), (sys.executable, sys.argv[1]))\n"
        "manager = LspManager(Path(sys.argv[2]), specs=[spec])\n"
        "assert manager.server_for('python').alive\n"
    )
    command = [sys.executable, "-c", code, str(FIXTURE), str(proj)]
    ended = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert (ended.returncode, ended.stderr) == (0, "")
    assert received()[-2:] == ["shutdown", "exit"]


def test_a_server_that_does_not_start_is_not_left_running(proj, monkeypatch) -> None:
    monkeypatch.setattr("rinari.lsp.client.LEAVE_TIMEOUT", 0.2)
    client = LspClient(replace(_spec("mute"), startup_timeout=0.5), proj)
    with pytest.raises(LspRequestTimeout):
        client.start()
    assert client._proc.poll() is not None


# -- tool boundary ---------------------------------------------------------------


def _ctx(proj: Path, manager=None) -> ToolContext:
    return ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=proj,
        project_root=proj,
        user_home=proj.parent,
        profile=normalize_profile("workspace"),
        sandbox=FilesystemSandbox(read_root=proj, write_roots=(proj,)),
        limits=ProcessLimits(timeout_s=10, max_output_bytes=1024 * 1024),
        artifact_root=proj / "art",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
        lsp=manager,
    )


def test_tool_without_manager_advertises_fallback(proj) -> None:
    result = lsp_definition({"path": "src/mod.py", "line": 2, "column": 1}, _ctx(proj))
    assert not result.ok
    assert result.error.code is ToolErrorCode.DEPENDENCY_ERROR
    assert "search.*" in result.error.message


def test_tool_with_manager_returns_targets(proj) -> None:
    manager = _manager(proj)
    result = lsp_definition({"path": "src/mod.py", "line": 2, "column": 1}, _ctx(proj, manager))
    assert result.ok
    assert result.data[0]["relative"] == "src/mod.py"
    assert result.data[0]["line"] == 10

    symbols = lsp_symbols({"path": "src/mod.py"}, _ctx(proj, manager))
    assert symbols.ok
    assert {s["name"] for s in symbols.data} >= {"alpha", "beta"}

    rename = lsp_rename(
        {"path": "src/mod.py", "line": 3, "column": 5, "new_name": "omega"}, _ctx(proj, manager)
    )
    assert rename.ok
    assert "src/mod.py" in rename.data["changes"]


def test_tool_rejects_bad_positions(proj) -> None:
    manager = _manager(proj)
    result = lsp_definition({"path": "src/mod.py", "line": 0}, _ctx(proj, manager))
    assert not result.ok
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENT


def test_diagnostic_versions_reject_stale_notifications(proj, monkeypatch):
    client = LspClient(_spec(), proj)
    monkeypatch.setattr(client, "notify", lambda *args: None)
    path = proj / "src/mod.py"
    client.open_document(path, "one", "python")

    def publish(version):
        client._on_message(
            {
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": path.as_uri(), "version": version, "diagnostics": []},
            }
        )

    publish(1)
    assert client.diagnostics_state(path)["version_verified"]
    client.change_document(path, "two")
    assert client.diagnostics_state(path)["status"] == "waiting"
    publish(1)
    assert client.diagnostics_state(path)["status"] == "waiting"
    publish(2)
    assert client.diagnostics_state(path)["version_verified"]


@pytest.mark.parametrize("call", ["request", "notify"])
def test_a_server_that_reads_nothing_is_killed_at_the_deadline(proj, call) -> None:
    client = _client(_spec("deaf", request_timeout=0.5), proj)
    big = {"text": "x" * 1_000_000}
    ended: list[BaseException] = []

    def send() -> None:
        try:
            if call == "request":
                client.request("textDocument/unanswered", big, timeout=0.5)
            else:
                client.notify("textDocument/didOpen", big)
        except LspError as exc:
            ended.append(exc)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    sender.join(8)

    assert not sender.is_alive()
    assert [type(exc) for exc in ended] == [LspRequestTimeout]
    assert client._proc.poll() is not None and not client.alive
