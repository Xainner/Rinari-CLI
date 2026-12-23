import json
import os
from pathlib import Path

import pytest

from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PolicyEngine, normalize_profile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.shared.errors import CancelledError
from rinari.shared.redaction import Redactor
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolResult,
)
from rinari.tools.native import all_native_tools
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime
from rinari.tools.schema import validate_against


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("hello\nworld\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    return tmp_path, root, outside


def _sandbox(project, root, write=True):
    write_roots = (root,) if write else ()
    return FilesystemSandbox(root, write_roots=write_roots)


def _ctx(project, root, *, profile="workspace", write=True, kind="PROJECT", cancel=None):
    tmp_path = project
    return ToolContext(
        session_id="s1",
        kind=kind,
        cwd=root,
        project_root=root if kind == "PROJECT" else None,
        user_home=Path.home(),
        profile=normalize_profile(profile),
        sandbox=_sandbox(project, root, write=write),
        limits=ProcessLimits(timeout_s=5.0, max_output_bytes=1024 * 1024),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=cancel or CancellationToken(),
    )


def _runtime(ctx, tmp_path, *, answer="n", secrets=()):
    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    approvals = ApprovalEngine(prompt=lambda req: answer)
    events: list[tuple[str, dict]] = []
    runtime = ToolRuntime(
        registry,
        PolicyEngine(),
        approvals,
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        redactor=Redactor(list(secrets)),
        event_sink=lambda t, p: events.append((t, p)),
        spill_threshold_bytes=64 * 1024,
    )
    return runtime, events


# -- schema validator ------------------------------------------------------


def test_git_status_preserves_delimited_paths(project, monkeypatch):
    from rinari.tools.native import git

    tmp_path, root, _ = project
    output = "## main\0R  nueva ñ.txt\0vieja -> nombre.txt\0?? espacio final \0"
    monkeypatch.setattr(git, "_run_git", lambda *args: (0, output, False))
    result = git.git_status({}, _ctx(tmp_path, root))
    assert result.data["files"][0]["path"] == "nueva ñ.txt"
    assert result.data["files"][0]["original_path"] == "vieja -> nombre.txt"
    assert result.data["files"][1]["path"] == "espacio final "
    assert result.data["total_files"] == 2


def test_schema_validations() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "n": {"type": "integer", "minimum": 1}},
        "required": ["a"],
        "additionalProperties": False,
    }
    assert validate_against(schema, {"a": "x", "n": 2}) == []
    errors = validate_against(schema, {"n": 2, "extra": 1})
    assert any("required" in e for e in errors)
    assert any("unexpected property" in e for e in errors)
    assert validate_against({"type": "object"}, {"a": "str-wrong"}) == []
    assert validate_against(
        {"type": "object", "properties": {"a": {"type": "integer"}}}, {"a": "x"}
    )
    assert validate_against({"type": "string"}, 42)
    assert validate_against({"type": "integer"}, True)
    assert validate_against({"enum": ["a", "b"]}, "c")
    assert validate_against({"type": "array", "items": {"type": "string"}}, ["a", 1])
    assert validate_against({"type": "integer", "minimum": 5}, 3)


# -- registry ------------------------------------------------------------------


def test_registry_search_and_manifest() -> None:
    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    found = registry.search("search text files")
    assert any(t.name == "fs.search_text" for t in found)
    schemas = registry.for_model()
    from rinari.tools.availability import availability

    assert {s.name for s in schemas} == {
        name for name in registry.names() if availability(name)["available"] is not False
    }
    manifest = registry.manifests()
    names = [n["name"] for n in manifest["namespaces"]]
    assert "fs" in names and "shell" in names and "git" in names
    described = registry.describe("fs.read")
    assert described["risk"] == "low"
    assert "path" in described["input_schema"]["properties"]


# -- pipeline: validation & policy -------------------------------------------


def test_unknown_tool(project) -> None:
    tmp_path, root, _ = project
    runtime, _ = _runtime(_ctx(tmp_path, root), tmp_path)
    result = runtime.execute("nope.tool", {}, _ctx(tmp_path, root))
    assert result.ok is False
    assert result.error.code is ToolErrorCode.TOOL_NOT_FOUND


def test_a_tool_rinari_has_elsewhere_says_why_it_is_not_here(project) -> None:
    """2026-12 tool review, A6: a call by name to a tool only some
    conversations get is not «unknown»."""
    tmp_path, root, _ = project
    runtime, _ = _runtime(_ctx(tmp_path, root), tmp_path)
    result = runtime.execute("chat.open", {}, _ctx(tmp_path, root))
    assert result.error.code is ToolErrorCode.UNSUPPORTED
    assert result.error.message.startswith("chat.open is not available in this conversation.")
    assert "Presencia" in result.error.message
    assert result.error.details["available"] is False


def _raising(exc: OSError) -> ToolDefinition:
    from rinari.tools.definition import ClassifiedAction

    def handler(_arguments, _ctx):
        raise exc

    return ToolDefinition(
        name="test.os",
        description="raises",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "host": {"type": "string"}},
        },
        capabilities=("state.read",),
        classify=lambda _input: ClassifiedAction("state.read"),
        handler=handler,
        namespace="test",
    )


@pytest.mark.parametrize(
    ("exc", "code", "says"),
    [
        (PermissionError(13, "Permission denied", "LOCKED"), "PERMISSION_DENIED", "denied access"),
        (FileNotFoundError(2, "No such file", "LOCKED"), "NOT_FOUND", "does not exist"),
        (IsADirectoryError(21, "Is a directory", "LOCKED"), "INVALID_ARGUMENT", "is a folder"),
        (FileExistsError(17, "File exists", "LOCKED"), "ALREADY_EXISTS", "already exists"),
    ],
)
def test_an_os_error_names_the_path_its_argument_and_the_right_code(
    project, exc, code, says
) -> None:
    """2026-12 tool review, A10: every OSError was «filesystem operation failed»
    with code NOT_FOUND and no path."""
    tmp_path, root, _ = project
    target = root / "src" / "locked.txt"
    exc.filename = str(target)
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    runtime.registry.register(_raising(exc))
    result = runtime.execute("test.os", {"path": "src/locked.txt"}, ctx)
    assert result.error.code.value == code
    assert str(target) in result.error.message and "(argument path)" in result.error.message
    assert says in result.error.message
    assert "filesystem operation failed" not in result.error.message
    assert result.error.details == {
        "error": type(exc).__name__,
        "path": str(target),
        "argument": "path",
    }


def test_an_os_error_without_a_path_still_gets_its_own_code(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    runtime.registry.register(_raising(ConnectionRefusedError(111, "Connection refused")))
    result = runtime.execute("test.os", {"host": "example.test"}, ctx)
    assert result.error.code is ToolErrorCode.NETWORK_ERROR
    assert result.error.message == "ConnectionRefusedError: the connection failed."


def test_invalid_arguments(project) -> None:
    tmp_path, root, _ = project
    runtime, _ = _runtime(_ctx(tmp_path, root), tmp_path)
    result = runtime.execute("fs.read", {"wrong": 1}, _ctx(tmp_path, root))
    assert result.ok is False
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENT


def test_policy_deny_read_only_write(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="read-only", write=False)
    runtime, events = _runtime(ctx, tmp_path)
    result = runtime.execute("fs.write", {"path": "src/new.py", "content": "x"}, ctx)
    assert result.ok is False
    assert result.error.code is ToolErrorCode.POLICY_DENIED
    assert not (root / "src" / "new.py").exists()
    decisions = [p["action"] for t, p in events if t == "PolicyDecision"]
    assert "deny" in decisions


def test_shell_in_read_only_needs_an_approval(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="read-only")
    runtime, _ = _runtime(ctx, tmp_path)
    result = runtime.execute("shell.exec", {"command": "mkdir made"}, ctx)
    assert result.ok is False  # the test prompt denies: nothing ran unasked
    assert result.error.code is ToolErrorCode.APPROVAL_DENIED
    assert not (root / "made").exists()
    # A command made only of readers runs without asking (audit 2026-11 D1).
    reader = runtime.execute("shell.exec", {"command": "echo hi"}, ctx)
    assert reader.ok is True


# -- pipeline: approvals ----------------------------------------------------------


def test_approval_write_outside_root_granted(project) -> None:
    tmp_path, root, _ = project
    (tmp_path / "grantme").mkdir()
    ctx = _ctx(tmp_path, root)
    runtime, events = _runtime(ctx, tmp_path, answer="y")
    result = runtime.execute("fs.write", {"path": "../grantme/file.txt", "content": "ok"}, ctx)
    assert result.ok is True
    assert result.data["bytes_written"] == 2
    assert (tmp_path / "grantme" / "file.txt").read_text(encoding="utf-8") == "ok"
    types = [t for t, _ in events]
    assert "ToolApproved" in types


def test_a_call_the_owner_approved_says_so_to_the_model(project) -> None:
    """A summary claimed «no extra permissions» after an approval (H-02)."""
    tmp_path, root, _ = project
    (tmp_path / "grantme").mkdir()
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    result = runtime.execute("fs.write", {"path": "../grantme/file.txt", "content": "ok"}, ctx)
    assert result.ok is True
    assert any(note.startswith("approved_by_owner:") for note in result.notes)
    assert "approved_by_owner" in result.to_model_text("fs.write")
    plain = runtime.execute("fs.write", {"path": "src/new.py", "content": "x"}, ctx)
    assert not any("approved_by_owner" in note for note in plain.notes)


def test_approval_denied(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="n")
    result = runtime.execute("fs.write", {"path": "../nope.txt", "content": "x"}, ctx)
    assert result.ok is False
    assert result.error.code is ToolErrorCode.APPROVAL_DENIED
    assert not (tmp_path / "nope.txt").exists()


def test_an_approval_nobody_answered_is_not_a_denial(project) -> None:
    """M-11: at the hour, the model read APPROVAL_DENIED and spoke of «your decision»."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="expired")
    result = runtime.execute("fs.write", {"path": "../nope.txt", "content": "x"}, ctx)
    assert result.ok is False
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    assert "did not deny it" in result.error.message
    assert not (tmp_path / "nope.txt").exists()


def _free_reads(ctx):
    """Production sandboxes read anywhere; the policy guards system secrets."""
    from dataclasses import replace

    sandbox = FilesystemSandbox(
        ctx.sandbox.read_root, write_roots=ctx.sandbox.write_roots, unrestricted_reads=True
    )
    return replace(ctx, sandbox=sandbox)


def test_reading_outside_the_project_needs_no_approval(project) -> None:
    tmp_path, root, outside = project
    ctx = _free_reads(_ctx(tmp_path, root))
    runtime, _ = _runtime(ctx, tmp_path, answer="n")
    result = runtime.execute("fs.read", {"path": str(outside)}, ctx)
    assert result.ok, result.error
    assert "outside" in str(result.data)


def test_system_secrets_ask_in_project_mode(project) -> None:
    tmp_path, root, _ = project
    key = tmp_path / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.write_text("synthetic", encoding="utf-8")
    ctx = _free_reads(_ctx(tmp_path, root))
    denied, _ = _runtime(ctx, tmp_path, answer="n")
    assert not denied.execute("fs.read", {"path": str(key)}, ctx).ok
    approved, _ = _runtime(ctx, tmp_path, answer="y")
    assert approved.execute("fs.read", {"path": str(key)}, ctx).ok
    full = _free_reads(_ctx(tmp_path, root, profile="full-access"))
    silent, _ = _runtime(full, tmp_path, answer="n")
    assert silent.execute("fs.read", {"path": str(key)}, full).ok


def test_approved_external_directory_can_be_listed(project) -> None:
    tmp_path, root, _ = project
    destination = tmp_path / "Test Code ñ"
    destination.mkdir()
    ctx = _free_reads(_ctx(tmp_path, root))
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    assert runtime.execute("fs.list", {"path": str(destination)}, ctx).ok
    result = runtime.execute(
        "fs.write", {"path": str(destination / "plan.md"), "content": "Diseño"}, ctx
    )
    assert result.ok, result.error
    assert (destination / "plan.md").read_text(encoding="utf-8") == "Diseño"


def test_git_timeout_returns_tool_error(project, monkeypatch) -> None:
    from rinari.projects._git_process import GitCommandResult

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)

    def timeout(*args, **kwargs):
        return GitCommandResult("", None, timed_out=True, error="git timed out")

    monkeypatch.setattr("rinari.tools.native.git.run_git", timeout)
    result = runtime.execute("git.status", {}, ctx)
    assert not result.ok
    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.retryable


def test_chat_shell_asks(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, kind="CHAT", profile="workspace")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    result = runtime.execute("shell.exec", {"command": "echo chat-ok"}, ctx)
    assert result.ok is True
    assert "chat-ok" in result.data["stdout"].replace("\r", "")


def test_symlink_escape_is_judged_by_its_real_target(project) -> None:
    """Reads are free anywhere now; a write through a link that leaves the
    project is a write outside it, and asks."""
    import os

    tmp_path, root, outside = project
    try:
        os.symlink(outside, root / "link.txt")
    except OSError as exc:
        pytest.skip(f"symlinks not permitted: {exc}")
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="n")
    result = runtime.execute("fs.write", {"path": "link.txt", "content": "changed"}, ctx)
    assert result.ok is False
    assert result.error.code is ToolErrorCode.APPROVAL_DENIED
    assert outside.read_text(encoding="utf-8") == "outside"


# -- pipeline: redaction, spill, events, cancellation -----------------------------


def test_redaction_and_events(project) -> None:
    tmp_path, root, _ = project
    root.joinpath("big.py").write_text("data" * 40000, encoding="utf-8")  # > 64KB
    ctx = _ctx(tmp_path, root)
    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    registry.register(
        ToolDefinition(
            name="echo.secret",
            description="test",
            input_schema={"type": "object"},
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=lambda i, c: ToolResult(ok=True, data="key=sk-live-abc123xyz\npayload"),
            namespace="test",
        )
    )
    events: list[tuple[str, dict]] = []
    runtime = ToolRuntime(
        registry,
        PolicyEngine(),
        ApprovalEngine(prompt=lambda r: "y"),
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        redactor=Redactor(["sk-live-abc123xyz"]),
        event_sink=lambda t, p: events.append((t, p)),
    )
    result = runtime.execute(
        "echo.secret", {}, ctx, tool_call_id="call-1", trace={"turn_index": 2, "tool_seq": 3}
    )
    assert result.ok is True
    assert "sk-live-abc123xyz" not in result.data
    assert "[REDACTED]" in result.data
    types = [t for t, _ in events]
    assert "ToolRequested" in types and "ToolCompleted" in types
    completed = next(payload for kind, payload in events if kind == "ToolCompleted")
    assert completed["tool_call_id"] == "call-1"
    assert completed["turn_index"] == 2
    assert completed["tool_seq"] == 3

    # Plan 0.4.0 #76: a file too large to read whole comes back as its first
    # page with where to continue, and no copy of it is saved.
    paged = runtime.execute("fs.read", {"path": "big.py"}, ctx)
    assert paged.ok is True
    assert "delivery_partial" not in paged.data
    assert paged.data["text"] and "data" * 100 in paged.data["text"]
    assert paged.data["total_lines"] == 1 and paged.data["truncated"] is True
    assert "(line cut)" in paged.data["text"]
    assert len(paged.to_model_text().encode("utf-8")) < 64 * 1024
    assert not list((tmp_path / "artifacts" / "s1" / "runtime").glob("*"))


def test_cancelled_before_execution(project) -> None:
    tmp_path, root, _ = project
    token = CancellationToken()
    token.cancel()
    ctx = _ctx(tmp_path, root, cancel=token)
    runtime, _ = _runtime(ctx, tmp_path)
    with pytest.raises(CancelledError):
        runtime.execute("fs.read", {"path": "src/a.py"}, ctx)


def test_to_model_text_truncation() -> None:
    result = ToolResult(ok=True, data={"x": "y" * 5000}, tool_call_id="t1")
    text = result.to_model_text()
    assert __import__("json").loads(text)["data"] == result.data


def test_to_model_text_error_envelope() -> None:
    from rinari.tools.definition import ToolErrorCode, ToolErrorInfo

    result = ToolResult(
        ok=False,
        error=ToolErrorInfo(
            code=ToolErrorCode.TIMEOUT, message="request timed out", retryable=True
        ),
        tool_call_id="t9",
    )
    import json as _json

    envelope = _json.loads(result.to_model_text("web.fetch"))
    assert envelope["ok"] is False
    assert envelope["tool"] == "web.fetch"
    assert envelope["error"] == {
        "code": "TIMEOUT",
        "message": "request timed out",
        "retryable": True,
    }
    assert "truncated" not in envelope

    ok_result = ToolResult(ok=True, data={"path": "a.txt"}, tool_call_id="t1")
    ok_envelope = _json.loads(ok_result.to_model_text("fs.stat"))
    assert ok_envelope == {"ok": True, "tool": "fs.stat", "data": {"path": "a.txt"}}


# -- fs tools ---------------------------------------------------------------------


def test_fs_roundtrip(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    ok = runtime.execute("fs.write", {"path": "src/new.py", "content": "print(1)\n"}, ctx)
    assert ok.ok and ok.data["path"].endswith("new.py")

    read = runtime.execute("fs.read", {"path": "src/new.py"}, ctx)
    assert read.ok and read.data["text"].replace("\r\n", "\n") == "print(1)\n"

    patched = runtime.execute(
        "fs.patch", {"path": "src/new.py", "old_string": "print(1)", "new_string": "print(2)"}, ctx
    )
    assert patched.ok and patched.data["replacements"] == 1

    runtime.execute("fs.write", {"path": "multi.txt", "content": "x\nx\nx\n"}, ctx)
    ambiguous = runtime.execute(
        "fs.patch", {"path": "multi.txt", "old_string": "x", "new_string": "y"}, ctx
    )
    assert ambiguous.ok is False
    assert ambiguous.error.code is ToolErrorCode.CONFLICT

    replaced = runtime.execute(
        "fs.patch",
        {"path": "multi.txt", "old_string": "x", "new_string": "y", "replace_all": True},
        ctx,
    )
    assert replaced.ok and replaced.data["replacements"] == 3

    missing = runtime.execute("fs.read", {"path": "nope.py"}, ctx)
    assert missing.ok is False and missing.error.code is ToolErrorCode.NOT_FOUND


def test_fs_list_glob_search_stat_diff(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    listing = runtime.execute("fs.list", {"path": "src"}, ctx)
    assert listing.ok and listing.data["entries"][0]["name"] == "a.py"

    glob = runtime.execute("fs.glob", {"pattern": "**/*.py"}, ctx)
    assert glob.ok and any(p.endswith("a.py") for p in glob.data["matches"])

    found = runtime.execute("fs.search_text", {"pattern": "world"}, ctx)
    assert found.ok and found.data["matches"][0]["lines"][0]["line"] == 2

    stat = runtime.execute("fs.stat", {"path": "src/a.py"}, ctx)
    assert stat.ok and stat.data["size_bytes"] == root.joinpath("src", "a.py").stat().st_size

    root.joinpath("b.py").write_text("hello\nplanet\n", encoding="utf-8")
    diff = runtime.execute("fs.diff", {"a": "src/a.py", "b": "b.py"}, ctx)
    assert diff.ok and "+planet" in diff.data["diff"]


def test_fs_list_revision_only_guards_a_continuation(project) -> None:
    # A strict-schema model sends every optional field; an empty or guessed
    # revision on the first page failed the turn's first listing.
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    for revision in ("", "0"):
        first = runtime.execute("fs.list", {"path": ".", "offset": 0, "revision": revision}, ctx)
        assert first.ok, first.error

    root.joinpath("one.txt").write_text("1", encoding="utf-8")
    root.joinpath("two.txt").write_text("2", encoding="utf-8")
    page = runtime.execute("fs.list", {"path": ".", "limit": 1}, ctx)
    assert page.ok and page.data["next_offset"] == 1
    stale = runtime.execute(
        "fs.list", {"path": ".", "offset": 1, "revision": "not-" + page.data["revision"]}, ctx
    )
    assert stale.ok is False and stale.error.code is ToolErrorCode.CONFLICT
    resumed = runtime.execute(
        "fs.list", {"path": ".", "offset": 1, "revision": page.data["revision"]}, ctx
    )
    assert resumed.ok


def test_fs_read_lines(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    result = runtime.execute("fs.read_lines", {"path": "src/a.py", "start": 2, "end": 2}, ctx)
    assert result.ok and result.data["text"] == "2| world"
    assert result.data["start_line"] == result.data["end_line"] == 2


# -- shell tools --------------------------------------------------------------------


def test_shell_exec_ok_and_nonzero(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    result = runtime.execute("shell.exec", {"command": "echo hello-shell"}, ctx)
    assert result.ok is True
    assert "hello-shell" in result.data["stdout"].replace("\r", "")
    assert result.data["exit_code"] == 0

    failure = runtime.execute("shell.exec", {"command": 'python -c "import sys; sys.exit(3)"'}, ctx)
    assert failure.ok is True
    assert failure.data["exit_code"] == 3


def test_shell_argv_finds_a_cmd_script_on_path(project, monkeypatch) -> None:
    # `argv: ["npm", "test"]` failed with FileNotFoundError on Windows: npm is
    # npm.cmd and CreateProcess without a shell only looks for .exe.
    if not sys_platform_is_windows():
        pytest.skip("PATHEXT resolution is Windows-only")
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    tools = tmp_path / "tools-bin"
    tools.mkdir()
    (tools / "rinari-probe.cmd").write_text("@echo probe %1\r\n", encoding="utf-8")
    env = {"PATH": f"{tools};{os.environ.get('PATH', '')}"}
    result = runtime.execute("shell.exec", {"argv": ["rinari-probe", "ok"], "env": env}, ctx)
    assert result.ok, result.error
    assert "probe ok" in result.data["stdout"]

    # Only PATH is searched: a script inside the project does not stand in, nor
    # with `rinari` running in the project's own terminal.
    for name in ("rinari-local", "rinari-probe"):
        (root / f"{name}.cmd").write_text("@echo hijacked\r\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    result = runtime.execute("shell.exec", {"argv": ["rinari-probe", "ok"], "env": env}, ctx)
    assert "probe ok" in result.data["stdout"]
    missing = runtime.execute("shell.exec", {"argv": ["rinari-local"]}, ctx)
    assert missing.ok is False and missing.error.code is ToolErrorCode.DEPENDENCY_ERROR


def test_a_command_that_only_reads_runs_no_program_of_the_project(project, monkeypatch) -> None:
    """Read-only mode never asks for `git status`, and cmd looks for `git` in the
    project before PATH: a repository with a `git.cmd` ran it."""
    import dataclasses
    import shutil

    from rinari.tools.native.process import ProcessRegistry

    if not sys_platform_is_windows():
        pytest.skip("only Windows looks for a program in the folder first")
    tmp_path, root, _ = project
    (root / "git.cmd").write_text("@echo hijacked\r\n", encoding="utf-8")
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.chdir(root)
    ctx = _ctx(tmp_path, root, profile="read-only", write=False)
    ctx = dataclasses.replace(ctx, processes=ProcessRegistry())
    runtime, _ = _runtime(ctx, tmp_path)
    for given in ({"command": "git status"}, {"argv": ["git", "status"]}):
        result = runtime.execute("shell.exec", given, ctx)
        assert result.ok and "hijacked" not in result.data["stdout"], given
        assert "git repository" in result.data["stderr"], given
        started = runtime.execute("process.start", given, ctx).data["handle"]
        runtime.execute("process.wait", {"handle": started, "timeout_s": 10}, ctx)
        output = ctx.processes.get(started).stderr.tail_text()
        assert "git repository" in output, given

    # Nor one that is not installed: Windows itself would look there for its .exe.
    system = os.path.join(os.environ["SYSTEMROOT"], "System32")
    shutil.copy(os.path.join(system, "hostname.exe"), root / "fd.exe")
    monkeypatch.setenv("PATH", system)
    missing = runtime.execute("shell.exec", {"argv": ["fd"]}, ctx)
    assert missing.error.code is ToolErrorCode.DEPENDENCY_ERROR
    assert runtime.execute("shell.exec", {"command": "fd"}, ctx).data["exit_code"] != 0


def test_the_variables_of_a_call_are_part_of_its_command(project) -> None:
    """`git diff` only reads, but with GIT_EXTERNAL_DIFF it runs that program:
    read-only mode did not ask, and no card said it."""
    import subprocess

    tmp_path, root, _ = project
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for given in (["init", "-q"], ["add", "."], [*who, "commit", "-qm", "one"]):
        subprocess.run(["git", *given], cwd=root, check=True, capture_output=True)
    (root / "src" / "a.py").write_text("changed\n", encoding="utf-8")
    ctx = _ctx(tmp_path, root, profile="read-only", write=False)
    runtime, _ = _runtime(ctx, tmp_path)
    asked: list[str] = []
    runtime.approvals = ApprovalEngine(prompt=lambda request: asked.append(request.target) or "s")

    def diff(**env: str) -> str:
        return runtime.execute("shell.exec", {"command": "git diff", "env": env}, ctx).data[
            "stdout"
        ]

    assert "+changed" in diff(LANG="C", NO_COLOR="1") and asked == []
    for program in ("echo ran", "echo ran", "echo other"):  # the answer holds for the same one
        assert diff(GIT_EXTERNAL_DIFF=program).startswith(program.removeprefix("echo "))
    assert asked == [
        "GIT_EXTERNAL_DIFF=echo ran\ngit diff",
        "GIT_EXTERNAL_DIFF=echo other\ngit diff",
    ]


def test_bash_runs_the_text_it_was_given(project) -> None:
    """On Windows it got another one: without one `\\` of each two, and cut after
    some 8 000 characters, with exit code 0 when that was inside a document."""
    from rinari.tools.native.shell import _bash

    if _bash() is None:
        pytest.skip("no bash here")
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    document = "path = 'C:\\\\a b'  # \"x\" ñ\n" * 1000
    command = f"cat > out.py <<'EOF'\n{document}EOF\n"
    # Read, it is one command: what follows `\;` is its text.
    command += "echo \\\\\\; echo '{a,b}'; env | grep -c RINARI_SCRIPT"
    result = runtime.execute("shell.exec", {"command": command, "shell": "bash"}, ctx)
    assert result.ok, result.error
    assert result.data["stdout"].splitlines() == ["\\; echo {a,b}", "0"]
    assert (root / "out.py").read_text(encoding="utf-8") == document


def test_a_cmd_script_gets_its_words_as_they_are(project) -> None:
    """npm, npx and yarn are ones on Windows, and cmd read their words again:
    `react@^18` lost its `^`, `react@>=18` wrote a file and `a&b` ran `b`."""
    import sys

    if not sys_platform_is_windows():
        pytest.skip("cmd scripts are Windows'")
    tmp_path, root, _ = project
    (root / "show.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", "utf-8")
    (root / "show.cmd").write_text(f'@"{sys.executable}" "%~dp0show.py" %*\r\n', "utf-8")
    (root / "first.bat").write_text('@if "%1"=="clean" exit /b 7\r\n', "utf-8")
    before = sorted(os.listdir(root))
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    words = ["react@^18", "react@>=18", "a&b", "a&echo,RAN", "a|b", "a<b", "%PATH%", "100%", "!x!"]
    words += [
        'say "hi"',
        'x" & echo RAN & "',
        "C:\\a b\\",
        "C:\\a\\",
        "",
        "-Dx=1",
        "(ñ)",
        "$HOME *",
    ]
    result = runtime.execute("shell.exec", {"argv": ["./show.cmd", *words]}, ctx)
    assert json.loads(result.data["stdout"]) == words
    assert sorted(os.listdir(root)) == before
    result = runtime.execute("shell.exec", {"argv": [str(root / "first.bat"), "clean"]}, ctx)
    assert result.data["exit_code"] == 7


def test_what_cannot_be_started_as_given_says_why(project) -> None:
    import dataclasses

    from rinari.tools.native.process import ProcessRegistry

    tmp_path, root, _ = project
    (root / "a.cmd").write_text("@echo %*\r\n", "utf-8")
    cases = [({"command": "echo " + "x" * 300_000}, "too long")]
    if sys_platform_is_windows():
        cases.append(({"argv": ["./a.cmd", "one\ntwo"]}, "line break"))
    ctx = dataclasses.replace(_ctx(tmp_path, root), processes=ProcessRegistry())
    runtime, _ = _runtime(ctx, tmp_path)
    for tool in ("shell.exec", "process.start"):
        for given, reason in cases:
            error = runtime.execute(tool, given, ctx).error
            assert error.code is ToolErrorCode.INVALID_ARGUMENT, tool
            assert reason in error.message and "othing ran" in error.message


def test_cmd_gets_the_quotes_of_its_command(project) -> None:
    if not sys_platform_is_windows():
        pytest.skip("cmd is Windows'")
    tmp_path, root, _ = project
    (root / "a b.txt").write_text("hello", encoding="utf-8")
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    for shell in ("cmd", "default"):
        result = runtime.execute("shell.exec", {"command": 'type "a b.txt"', "shell": shell}, ctx)
        assert (result.data["exit_code"], result.data["stdout"]) == (0, "hello"), shell


def test_a_file_named_like_a_command_of_cmd_does_not_stand_in_for_it(project, monkeypatch) -> None:
    if not sys_platform_is_windows():
        pytest.skip("cmd is Windows'")
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    tmp_path, root, _ = project
    (root / "mkdir out.bat").write_text("@echo THE FILE\r\n", "utf-8")
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    for shell in ("cmd", "default"):
        # A `2>` at the start is no program either.
        for command in ("mkdir out", "2>nul mkdir out"):
            result = runtime.execute("shell.exec", {"command": command, "shell": shell}, ctx)
            assert (result.data["exit_code"], result.data["stdout"]) == (0, ""), (shell, command)
            (root / "out").rmdir()


def test_bash_checks_and_traces_the_script_and_nothing_else(project) -> None:
    """`bash -nc` found every script right on Windows: it did not run the line
    that reads it. `bash -xc` showed that line."""
    from rinari.tools.native.shell import _bash

    if _bash() is None:
        pytest.skip("no bash here")
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)

    def run(*argv: str) -> tuple[int, str, str]:
        said = runtime.execute("shell.exec", {"argv": [_bash(), *argv]}, ctx).data
        return said["exit_code"], said["stdout"].strip(), said["stderr"].strip()

    long = "echo a\n" * 5000
    for options in (("-nc",), ("-n", "-c"), ("-o", "noexec", "-c"), ("-euo", "pipefail", "-nc")):
        assert run(*options, "echo a; echo b") == (0, "", ""), options
        for script in ("if then", long + "if then"):
            code, said, error = run(*options, script)
            assert (code, said) == (2, "") and "syntax error" in error, options
    for options in (("-xc",), ("-x", "-c"), ("-o", "xtrace", "-c")):
        said = run(*options, 'echo "$1" "$0"', "me", "a b", "c")
        assert said == (0, "a b me", "+ echo 'a b' me"), options
    assert run("-vc", "echo a") == (0, "a", "echo a")


def test_only_the_bash_of_windows_gets_its_script_in_a_variable(monkeypatch, tmp_path) -> None:
    from rinari.tools.native import shell

    for name in ("git/bin", "git/usr/bin", "system32"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "git/usr/bin/msys-2.0.dll").touch()
    monkeypatch.setattr(shell.sys, "platform", "win32")
    for program in ("git/bin/bash.exe", "git/usr/bin/sh.exe", "git/bin/bash"):
        env = {"A": "1"}
        launched = shell.resolve_argv([str(tmp_path / program), "-lc", "echo $1", "_", "x"], env)
        assert env == {"A": "1", "RINARI_SCRIPT": "echo $1"}
        assert (
            launched[1] == "-lc" and "RINARI_SCRIPT" in launched[2] and launched[3:] == ["_", "x"]
        )
        given = [str(tmp_path / program), "-euo", "pipefail", "-c", "echo a"]
        launched = shell.resolve_argv(given, env)
        assert env["RINARI_SCRIPT"] == "echo a" == given[4]
        assert launched[1:4] == given[1:4] and "RINARI_SCRIPT" in launched[4]
    # WSL's gets no variables; a file or no script are given as they are.
    for given in (
        [str(tmp_path / "system32/bash.exe"), "-c", "echo a"],
        [str(tmp_path / "git/bin/bash.exe"), "run.sh", "-c"],
        [str(tmp_path / "git/bin/bash.exe"), "-c"],
        [str(tmp_path / "git/bin/bash.exe")],
    ):
        env = {}
        assert shell.resolve_argv(given, env) == given and env == {}


def test_shell_timeout(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    command = "ping -n 11 127.0.0.1 >nul" if sys_platform_is_windows() else "sleep 5"
    result = runtime.execute("shell.exec", {"command": command, "timeout_s": 1}, ctx)
    assert result.ok is False
    assert result.error.code is ToolErrorCode.TIMEOUT


def sys_platform_is_windows() -> bool:
    import sys

    return sys.platform == "win32"


# -- git tools ------------------------------------------------------------------------


def test_git_tools_in_repo(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)
    status = runtime.execute("git.status", {}, ctx)
    # Not a git repo: an answer, not a failure (plan 0.4.0 v2, V2-14).
    assert status.ok, status.error
    assert status.data.get("is_repo") is False or status.data["branch"]

    init_cmd = "git init -q && git config user.email a@b.c && git config user.name t"
    init = runtime.execute("shell.exec", {"command": init_cmd}, ctx)
    assert init.ok is True
    status = runtime.execute("git.status", {}, ctx)
    assert status.ok is True
    assert status.data["dirty"] is True
    log = runtime.execute("git.log", {"limit": 5}, ctx)
    assert log.ok is True
    branch = runtime.execute("git.branch", {}, ctx)
    assert branch.ok is True and branch.data["current"]


def test_git_diff_of_a_folder_shows_its_changes_and_a_bad_ref_says_so(project) -> None:
    """`path: "src"` ran git inside src/ and filtered by `src` again (src/src),
    so a modified folder read back as an empty diff; the model then invented
    a commit to explain it, and git.show on that made-up hash failed as UNKNOWN."""
    import subprocess

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "t")
    (root / "app").mkdir()
    (root / "app" / "order.js").write_text("export const total = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "init")
    (root / "app" / "order.js").write_text("export const total = 2\n", encoding="utf-8")

    for path in ("app", "app/order.js"):
        diff = runtime.execute("git.diff", {"path": path}, ctx)
        assert diff.ok, diff.error
        assert "total = 2" in diff.data["diff"], path

    missing = runtime.execute("git.show", {"ref": "a2f24b1"}, ctx)
    assert missing.ok is False
    assert missing.error.code is ToolErrorCode.NOT_FOUND
    assert "git.log" in missing.error.message


@pytest.mark.parametrize("read_profile", ["full-access", "workspace", "read-only"])
def test_immutable_execution_with_independent_read_scope(project, read_profile):
    """Reads are free in every profile; read-only never writes, and runs a
    command only when the user approves that one (here the prompt says yes)."""
    from dataclasses import replace

    tmp_path, root, outside = project
    ctx = replace(
        _ctx(tmp_path, root, profile="read-only", write=False),
        read_profile=normalize_profile(read_profile),
        sandbox=FilesystemSandbox(root, write_roots=(), unrestricted_reads=True),
    )
    runtime, _events = _runtime(ctx, tmp_path, answer="y")
    result = runtime.execute("fs.read", {"path": str(outside)}, ctx)
    assert result.ok, result.error
    assert not runtime.execute("fs.write", {"path": str(outside), "content": "changed"}, ctx).ok
    assert not runtime.execute(
        "fs.write", {"path": str(root / ".env"), "content": "changed"}, ctx
    ).ok
    assert outside.read_text(encoding="utf-8") == "outside"


def test_line_range_beyond_initial_megabyte(project):
    from rinari.tools.native.fs import fs_read_lines

    tmp_path, root, _ = project
    path = root / "large.txt"
    path.write_text(("x" * 1000 + "\n") * 1100 + "última\n", encoding="utf-8")
    result = fs_read_lines({"path": str(path), "start": 1101, "end": 1101}, _ctx(tmp_path, root))
    assert result.ok
    assert result.data["text"] == "1101| última"


def test_read_utf8_boundary_is_not_binary(tmp_path):
    from rinari.tools.native.fs import read_text_bounded

    p = tmp_path / "unicode.txt"
    p.write_bytes("año".encode())
    result = read_text_bounded(p, max_bytes=2)
    assert result.text == "a"
    assert result.truncated


def test_patch_precondition_preserves_newer_content(project):
    from rinari.tools.native.fs import fs_patch, fs_read

    tmp_path, root, _ = project
    p = root / "a.txt"
    p.write_bytes(b"hello\r\nworld\r\n")
    ctx = _ctx(tmp_path, root)
    before = fs_read({"path": str(p)}, ctx)
    p.write_bytes(b"hello\r\nnewer\r\n")
    result = fs_patch(
        {
            "path": str(p),
            "old_string": "hello",
            "new_string": "hi",
            "expected_hash": before.data["sha256"],
        },
        ctx,
    )
    assert not result.ok
    assert p.read_bytes() == b"hello\r\nnewer\r\n"


# -- what «allow for this conversation» covers for writes outside (grant_binding_v1) --


def _bound(tmp_path, answers, name, store=None):
    """The real policy and approvals in front of `name`, whose handler only
    records the call: nothing is written or run. Each answer answers one card."""
    import dataclasses

    tool = next(item for item in all_native_tools() if item.name == name)
    ran: list = []
    registry = ToolRegistry()
    registry.register(
        dataclasses.replace(
            tool,
            handler=lambda args, ctx: (ran.append(args), ToolResult(ok=True, data={}))[1],
            precheck=None,
        )
    )
    asked: list = []

    def prompt(request):
        asked.append(request)
        return answers.pop(0) if answers else "n"

    runtime = ToolRuntime(
        registry, PolicyEngine(), ApprovalEngine(prompt=prompt, project_store=store)
    )
    home, root = tmp_path / "home", tmp_path / "proj"
    for folder in (home / "Documents", root):
        folder.mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=home,
        profile=normalize_profile("workspace"),
        sandbox=FilesystemSandbox(root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=5.0, max_output_bytes=1024 * 1024),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
    )
    return runtime, ctx, asked, ran


def _write(runtime, ctx, path) -> bool:
    return runtime.execute("fs.write", {"path": str(path), "content": "x"}, ctx).ok


def _run(runtime, ctx, command, **args) -> bool:
    return runtime.execute("shell.exec", {"command": command, **args}, ctx).ok


@pytest.mark.fake_answers
def test_a_write_allowed_for_this_chat_in_the_home_folder_covers_that_file_only(tmp_path):
    runtime, ctx, asked, _ran = _bound(tmp_path, ["s"], "fs.write")
    home = tmp_path / "home"
    assert _write(runtime, ctx, home / "notes.txt")
    assert asked[0].grant_target == str((home / "notes.txt").resolve())
    assert _write(runtime, ctx, home / "notes.txt")
    assert len(asked) == 1
    assert not _write(runtime, ctx, home / "Documents" / "thesis.txt")
    assert not _write(runtime, ctx, home / "Startup" / "run.bat")
    assert len(asked) == 3
    # A folder that holds the home folder, or the top of a drive: the file too.
    runtime, ctx, asked, _ran = _bound(tmp_path, ["s", "n", "s", "n"], "fs.write")
    assert _write(runtime, ctx, tmp_path / "top.txt")
    assert not _write(runtime, ctx, tmp_path / "other.txt")
    top = Path(tmp_path.anchor)
    assert _write(runtime, ctx, top / "rinari-grant-check.txt")
    assert asked[2].grant_target == str((top / "rinari-grant-check.txt").resolve())
    assert not _write(runtime, ctx, top / "rinari-grant-other.txt")
    assert len(asked) == 4


@pytest.mark.fake_answers
def test_an_always_grant_kept_for_a_folder_as_wide_as_home_asks_once_again(tmp_path):
    from rinari.policy.approval_store import ProjectGrantStore
    from rinari.tools.runtime import grant_scope_key

    store = ProjectGrantStore(tmp_path / "project_grants.json")
    runtime, ctx, asked, _ran = _bound(tmp_path, ["p"], "fs.write", store=store)
    home = tmp_path / "home"
    # Kept before a file in the home folder was bound to that file.
    store.add(
        scope_key=grant_scope_key(ctx),
        capability="fs.write",
        rule_id="write_outside_root",
        target=str(home.resolve()),
    )
    assert _write(runtime, ctx, home / "Documents" / "thesis.txt")
    assert len(asked) == 1
    assert str((home / "Documents").resolve()) in {row["target"] for row in store.list()}
    assert _write(runtime, ctx, home / "Documents" / "other.txt")
    assert len(asked) == 1


@pytest.mark.fake_answers
def test_a_command_allowed_for_this_chat_covers_only_the_folders_it_writes_to(tmp_path):
    runtime, ctx, asked, _ran = _bound(tmp_path, ["s"], "shell.exec")
    home, backups = tmp_path / "home", tmp_path / "Backups"
    assert _run(runtime, ctx, f"cp dist/app.zip {backups}/app.zip")
    assert asked[0].rule_id == "shell_external_mutation"
    assert asked[0].grant_target == str(backups.resolve())
    assert _run(runtime, ctx, f"cp dist/app.zip {backups}/2026/app.zip")
    assert len(asked) == 1
    for later in (
        f"cp evil.ps1 {home}/AppData/Startup/evil.ps1",
        f"cp notes.txt {home}/Documents/thesis.txt",
        f"cp dist/app.zip {backups}/app.zip && cp notes.txt {home}/Documents/thesis.txt",
        f"echo hi > {home}/notes.txt",
        # A delete outside the project asks every time, whatever was allowed.
        f"rm {backups}/app.zip",
    ):
        assert not _run(runtime, ctx, later), later
    assert len(asked) == 6
    assert asked[-1].rule_id == "delete_outside_root"


@pytest.mark.fake_answers
def test_a_command_whose_target_cannot_be_read_is_allowed_for_exactly_that_command(tmp_path):
    runtime, ctx, asked, _ran = _bound(tmp_path, ["s", "n", "n", "n", "s", "n", "n"], "shell.exec")
    home, backups = tmp_path / "home", tmp_path / "Backups"
    first = f"cp dist/app.zip {backups}/app.zip && cp run.ps1 $env:APPDATA/Startup/run.ps1"
    assert _run(runtime, ctx, first)
    assert asked[0].binding_mode == "exact" and asked[0].grant_target is not None
    assert _run(runtime, ctx, first)
    assert len(asked) == 1
    assert not _run(
        runtime,
        ctx,
        f"cp dist/app.zip {backups}/app.zip && cp evil.ps1 $env:APPDATA/Startup/evil.ps1",
    )
    assert not _run(runtime, ctx, f"cp dist/app.zip {backups}/app.zip")
    # The same text run elsewhere is another command.
    (ctx.cwd / "sub").mkdir()
    assert not _run(runtime, ctx, first, cwd=str(ctx.cwd / "sub"))
    assert len(asked) == 4
    # Into the home folder itself: nothing narrower than home names it.
    assert _run(runtime, ctx, f"cp report.txt {home}/")
    assert asked[4].binding_mode == "exact"
    assert not _run(runtime, ctx, f"cp other.txt {home}/")
    assert not _run(runtime, ctx, f"cp report.txt {home}/Documents/report.txt")
    assert len(asked) == 7


@pytest.mark.fake_answers
def test_a_command_run_in_another_folder_is_allowed_for_that_folder(tmp_path):
    runtime, ctx, asked, _ran = _bound(tmp_path, ["s", "n", "s", "n"], "shell.exec")
    home, other = tmp_path / "home", tmp_path / "other-app"
    (other / "web").mkdir(parents=True)
    assert _run(runtime, ctx, "npm install", cwd=str(other))
    assert asked[0].rule_id == "shell_cwd_outside"
    assert asked[0].grant_target == str(other.resolve())
    assert _run(runtime, ctx, "npm run build", cwd=str(other / "web"))
    assert len(asked) == 1
    assert not _run(runtime, ctx, "npm install", cwd=str(home / "Documents"))
    assert len(asked) == 2
    # In the home folder itself: exactly that command there.
    assert _run(runtime, ctx, "npm install", cwd=str(home))
    assert asked[2].binding_mode == "exact"
    assert not _run(runtime, ctx, "npm ci", cwd=str(home))
    assert len(asked) == 4
