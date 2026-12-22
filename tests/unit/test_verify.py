import os
from pathlib import Path

import pytest

from rinari.policy.engine import CAPABILITY_STATE_READ, CAPABILITY_STATE_WRITE
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.shared.errors import InvalidUsageError
from rinari.tools.definition import ToolContext
from rinari.tools.native.verify import verify_tools
from rinari.verify.gate import (
    OUTCOME_BLOCKED,
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_IMPLEMENTED_UNVERIFIED,
    OUTCOME_PARTIAL,
    evaluate_gate,
    is_false_success,
)
from rinari.verify.planner import plan_verification
from rinari.verify.service import VerificationService

# -- planner -----------------------------------------------------------------


def test_plan_targeted_via_test_map():
    plan = plan_verification(
        ["src/foo.py", "tests/test_bar.py"],
        test_map={"src/foo.py": ["tests/test_foo.py"]},
    )
    assert plan.targeted == ("tests/test_foo.py", "tests/test_bar.py")
    assert plan.risk == "medium"  # sources + tests
    assert "no test mapping for src/foo.py" not in plan.reasons


def test_plan_broader_on_config_change():
    plan = plan_verification(["pyproject.toml", "src/foo.py"])
    assert plan.broader == ("suite",)
    assert plan.risk == "high"
    assert any("broader suite" in r for r in plan.reasons)


def test_plan_risk_low_single_source():
    plan = plan_verification(["src/foo.py"], test_map={"src/foo.py": ["tests/test_foo.py"]})
    assert plan.risk == "low"
    assert plan.broader == ()


def test_plan_user_constraints_and_instructions():
    plan = plan_verification(
        ["src/foo.py"],
        test_map={"src/foo.py": ["tests/test_foo.py"]},
        user_constraints=["run integration suite too"],
        project_instructions=["Always run `pytest --cov` before finishing changes."],
    )
    assert plan.user_constraints == ("run integration suite too",)
    assert plan.project_instructions == ("Always run `pytest --cov` before finishing changes.",)
    assert any(r.startswith("project instruction:") for r in plan.reasons)


def test_plan_discovered_commands():
    plan = plan_verification(
        ["src/foo.py"],
        test_map={"src/foo.py": ["tests/test_foo.py"]},
        discovered={"test": ["uv run pytest"], "lint": ["uv run ruff check ."], "typecheck": []},
    )
    assert plan.test_commands == ("uv run pytest",)
    assert plan.lint_commands == ("uv run ruff check .",)


def test_plan_does_not_invent_a_suite_for_a_media_pipeline():
    """Card 03: `pytest work/gfx/test_scenes.py` for a project with no tests."""
    plan = plan_verification(
        ["work/gfx/scenes.py", "work/index.html", "render.ps1"],
        exists=lambda path: False,
        user_constraints=["validate the render with ffprobe; there is no test suite"],
    )
    assert plan.targeted == ()
    assert plan.adjacent == ()
    assert plan.test_commands == ()
    assert any("no automated test suite detected" in reason for reason in plan.reasons)


def test_plan_conventions_apply_only_to_python_and_existing_tests():
    plan = plan_verification(["web/app.js", "src/foo.py"], exists=lambda p: p == "src/test_foo.py")
    assert plan.targeted == ("src/test_foo.py",)
    assert plan.test_commands == ("pytest src/test_foo.py",)


# -- completion gate -----------------------------------------------------------


def _record(kind="test", result="passed", i=1, detail="ok output", summary="ok") -> dict:
    return {
        "id": f"val_{i:02d}",
        "kind": kind,
        "result": result,
        "summary": summary,
        "detail": detail,
        "created_at": f"2026-01-01T00:00:{i:02d}Z",
    }


def test_gate_done_when_latest_passes():
    records = [_record("test", "failed", 1), _record("test", "passed", 2)]
    decision = evaluate_gate(records=records)
    assert decision.outcome == OUTCOME_DONE
    assert decision.evidence[0]["result"] == "passed"


def test_gate_failed_on_failed_latest():
    records = [_record("test", "passed", 1), _record("test", "failed", 2)]
    decision = evaluate_gate(records=records)
    assert decision.outcome == OUTCOME_FAILED


def test_gate_rejects_false_success():
    records = [_record("test", "passed", 1, summary="3 failed")]
    assert is_false_success(records[0])
    assert evaluate_gate(records=records).outcome == OUTCOME_FAILED


def test_gate_rejects_zero_run():
    records = [_record("test", "passed", 1, detail="no tests ran in 0.01s")]
    assert evaluate_gate(records=records).outcome == OUTCOME_FAILED


def test_gate_no_evidence_is_unverified():
    assert evaluate_gate(records=[]).outcome == OUTCOME_IMPLEMENTED_UNVERIFIED


def test_gate_partial_when_required_kind_missing():
    records = [_record("test", "passed", 1)]
    decision = evaluate_gate(records=records, required_kinds=("test", "lint"))
    assert decision.outcome == OUTCOME_PARTIAL
    assert "lint" in decision.reasons[0]


def test_gate_blocked_wins():
    records = [_record("test", "passed", 1)]
    decision = evaluate_gate(records=records, blocked_reason="waiting on CI keys")
    assert decision.outcome == OUTCOME_BLOCKED


def test_gate_unresolved_failures_fail():
    records = [_record("test", "passed", 1)]
    assert (
        evaluate_gate(records=records, unresolved=["flake in tests/test_z.py"]).outcome
        == OUTCOME_FAILED
    )


def test_gate_task_done_when_blockers():
    records = [_record("test", "passed", 1)]
    task_report = {
        "title": "ship it",
        "id": "task_1",
        "can_complete": False,
        "acceptance": {"total": 1, "satisfied": 0, "ok": False, "missing": ["e2e passes"]},
        "implementation": {"total": 0, "satisfied": 0, "ok": True, "missing": []},
        "validation": {"total": 1, "satisfied": 1, "ok": True, "missing": []},
        "scope": {"total": 0, "satisfied": 0, "ok": True, "missing": []},
        "unresolved": [],
    }
    decision = evaluate_gate(records=records, tasks=[task_report])
    assert decision.outcome == OUTCOME_PARTIAL
    assert any("ship it" in r for r in decision.reasons)


# -- service + repository ------------------------------------------------------


def test_service_record_and_latest(app_ctx, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    service = VerificationService(app_ctx)
    first = service.record(
        project, kind="test", result="failed", command="pytest", detail="1 failed"
    )
    second = service.record(
        project, kind="test", result="passed", command="pytest", detail="5 passed"
    )
    assert first["id"] != second["id"]
    latest = service.latest(project)
    assert [row["id"] for row in latest] == [second["id"], first["id"]]
    decision = service.evaluate(project)
    assert decision.outcome == OUTCOME_DONE


def test_service_record_rejects_bad_kind(app_ctx, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    service = VerificationService(app_ctx)
    with pytest.raises(InvalidUsageError):
        service.record(project, kind="nonsense", result="passed")


# -- tools -----------------------------------------------------------------------


def _tool_ctx(app_ctx, tmp_path) -> ToolContext:
    root = tmp_path / "proj"
    root.mkdir()
    return ToolContext(
        session_id="ses_test",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=None,
        profile=None,
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(),
        artifact_root=root / ".artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=1.0),
        validation=VerificationService(app_ctx),
        project_trusted=True,
    )


def _handler(name: str):
    tool = next(t for t in verify_tools() if t.name == name)
    return tool


def _looked(ctx: ToolContext, name: str = "index.html") -> ToolContext:
    """The turn read a file of the project back (what fs.read leaves)."""
    import dataclasses

    from rinari.tools.definition import TurnState, work_path

    (ctx.project_root / name).write_text("<p>ok</p>\n", encoding="utf-8")
    state = ctx.turn_state or TurnState()
    state.note_look("file", work_path(name, ctx.cwd))
    return dataclasses.replace(ctx, turn_state=state)


def test_verify_record_tool(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    result = _handler("verify.record").handler(
        {"kind": "test", "result": "passed", "command": "pytest", "detail": "2 passed"}, ctx
    )
    assert result.ok
    assert result.data["kind"] == "test"
    assert result.data["id"].startswith("val_")


def test_verify_record_tool_requires_fields(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    result = _handler("verify.record").handler({"kind": "test"}, ctx)
    assert not result.ok
    assert result.error.code.value == "INVALID_ARGUMENT"


def test_verify_plan_and_evaluate_tools(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    (ctx.project_root / "src").mkdir()
    (ctx.project_root / "src" / "test_foo.py").write_text("def test_x(): pass\n", encoding="utf-8")
    plan = _handler("verify.plan").handler({"changed_files": ["src/foo.py"]}, ctx)
    assert plan.ok
    assert plan.data["targeted"] == ["src/test_foo.py"]
    # A test pass recorded by hand counts once that command ended well this turn.
    _handler("verify.record").handler(
        {"kind": "test", "result": "passed", "command": "pytest", "detail": "2 passed"},
        _ran(ctx, "pytest"),
    )
    decision = _handler("verify.evaluate").handler({"required_kinds": ["test"]}, ctx)
    assert decision.ok
    assert decision.data["outcome"] == OUTCOME_DONE


def test_verify_capabilities(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    assert _handler("verify.record").classify({}).capability == "state.evidence"
    assert _handler("verify.plan").classify({}).capability == CAPABILITY_STATE_READ
    assert _handler("verify.evaluate").classify({}).capability == CAPABILITY_STATE_READ
    from rinari.policy.engine import PolicyEngine

    engine = PolicyEngine()
    from rinari.policy.engine import PermissionProfile, SessionScope

    scope = SessionScope(
        kind="PROJECT", root=ctx.cwd, cwd=ctx.cwd, profile=PermissionProfile.WORKSPACE
    )
    assert engine.decide(CAPABILITY_STATE_READ, scope).action.value == "allow"
    assert engine.decide(CAPABILITY_STATE_WRITE, scope).action.value == "allow"
    readonly = SessionScope(
        kind="PROJECT", root=ctx.cwd, cwd=ctx.cwd, profile=PermissionProfile.READ_ONLY
    )
    assert engine.decide(CAPABILITY_STATE_WRITE, readonly).action.value == "deny"
    # Validation evidence is Rinari's own record, not the workspace: a read-only
    # REVIEW can record what it ran (owner's demo, 2026-11-01).
    evidence = _handler("verify.record").classify({}).capability
    assert evidence == "state.evidence"
    assert engine.decide(evidence, readonly).action.value == "allow"


# -- pty -------------------------------------------------------------------------


@pytest.mark.skipif(
    not hasattr(os, "openpty") or not Path("/bin/sh").exists(), reason="POSIX required"
)
def test_pty_roundtrip(tmp_path):
    from rinari.policy.engine import PermissionProfile
    from rinari.tools.native.ptytools import PtyRegistry, pty_tools

    registry = PtyRegistry()
    ctx = ToolContext(
        session_id="ses_pty",
        kind="PROJECT",
        cwd=tmp_path,
        project_root=tmp_path,
        user_home=None,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(read_root=tmp_path, write_roots=(tmp_path,)),
        limits=ProcessLimits(),
        artifact_root=tmp_path / ".artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=1.0),
        pty=registry,
    )
    by_name = {tool.name: tool.handler for tool in pty_tools()}
    started = by_name["pty.start"]({"command": "cat"}, ctx)
    assert started.ok
    handle = started.data["handle"]
    written = by_name["pty.write"]({"handle": handle, "data": "hello pty"}, ctx)
    assert written.ok
    import time

    deadline = time.monotonic() + 5.0
    output = ""
    while time.monotonic() < deadline:
        read = by_name["pty.read"]({"handle": handle, "timeout_s": 0.5}, ctx)
        assert read.ok
        output = read.data["output"]
        if "hello pty" in output:
            break
    assert "hello pty" in output
    terminated = by_name["pty.terminate"]({"handle": handle}, ctx)
    assert terminated.ok


@pytest.mark.skipif(hasattr(os, "openpty"), reason="only meaningful on non-POSIX")
def test_pty_unavailable_outside_posix(tmp_path):

    from rinari.tools.native.ptytools import pty_tools

    ctx = ToolContext(
        session_id="ses_pty",
        kind="CHAT",
        cwd=tmp_path,
        project_root=None,
        user_home=None,
        profile=None,
        sandbox=FilesystemSandbox(read_root=tmp_path),
        limits=ProcessLimits(),
        artifact_root=tmp_path,
        clock=FakeClock(start=1_700_000_000.0, step=1.0),
    )
    started = next(t for t in pty_tools() if t.name == "pty.start").handler(
        {"command": "echo hi"}, ctx
    )
    assert not started.ok
    assert started.error.code.value == "DEPENDENCY_ERROR"


def test_checks_made_stale_by_a_later_change_say_so(app_ctx, tmp_path):
    """A check recorded, then a file changed: "no evidence" was misleading."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n", encoding="utf-8")
    service = VerificationService(app_ctx)
    check = service.record(project, kind="test", result="passed", command="pytest")
    (project / "app.py").write_text("x = 2  # changed after the check\n", encoding="utf-8")
    decision = service.evaluate(project, record_ids={check["id"]})
    assert decision.outcome == "IMPLEMENTED_UNVERIFIED"
    assert decision.reasons[0].startswith("stale evidence")
    fresh = service.record(project, kind="test", result="passed", command="pytest")
    again = service.evaluate(project, record_ids={fresh["id"]})
    assert again.outcome == OUTCOME_DONE, again.reasons


# -- plan 0.4.0 #61c ------------------------------------------------------------------


def test_without_a_test_suite_manual_evidence_completes(app_ctx, tmp_path):
    ctx = _looked(_tool_ctx(app_ctx, tmp_path))
    recorded = _handler("verify.record").handler(
        {"kind": "manual", "result": "passed", "summary": "logo.png opens, 512x512"}, ctx
    )
    assert recorded.ok
    decision = _handler("verify.evaluate").handler({}, ctx)
    assert decision.ok and decision.data["outcome"] == OUTCOME_DONE


def test_the_ids_verify_record_returns_are_accepted(app_ctx, tmp_path):
    ctx = _looked(_tool_ctx(app_ctx, tmp_path))
    recorded = _handler("verify.record").handler(
        {"kind": "manual", "result": "passed", "summary": "checked"}, ctx
    )
    record_id = recorded.data["id"]
    for arguments in ({"task_ids": [record_id]}, {"record_ids": [record_id]}):
        decision = _handler("verify.evaluate").handler(arguments, ctx)
        assert decision.ok, decision.error
        assert decision.data["outcome"] == OUTCOME_DONE


def test_checklist_ids_passed_as_task_ids_are_read_from_the_checklist(app_ctx, tmp_path):
    # F27 bis: GPT passed its checklist ids as task_ids and was refused again
    # and again. An open item counts as unresolved; a completed one does not.
    import dataclasses
    from types import SimpleNamespace

    items = (
        {"id": "1", "content": "write the parser", "status": "completed"},
        {"id": "2", "content": "add tests", "status": "in_progress"},
    )
    checklist = SimpleNamespace(get=lambda session_id: SimpleNamespace(items=items))
    ctx = dataclasses.replace(_looked(_tool_ctx(app_ctx, tmp_path)), checklist=checklist)
    _handler("verify.record").handler({"kind": "manual", "result": "passed", "summary": "ok"}, ctx)

    done = _handler("verify.evaluate").handler({"task_ids": ["1"]}, ctx)
    assert done.ok, done.error
    assert done.data["outcome"] == OUTCOME_DONE
    assert done.data["checklist_ids"] == ["1"]

    open_item = _handler("verify.evaluate").handler({"task_ids": ["1", "2"]}, ctx)
    assert open_item.ok, open_item.error
    assert open_item.data["outcome"] != OUTCOME_DONE


def test_an_unknown_task_says_where_evidence_ids_go(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    decision = _handler("verify.evaluate").handler({"task_ids": ["task_missing"]}, ctx)
    assert not decision.ok
    assert "record_ids" in decision.error.message


def test_another_projects_task_is_not_read_here(app_ctx, tmp_path):
    """The verdict said its title and what it still lacked."""
    from rinari.tasks import TaskService

    ctx = _looked(_tool_ctx(app_ctx, tmp_path))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    tasks = TaskService(app_ctx)
    foreign = tasks.add(elsewhere, "Call the bank", acceptance="- [ ] they answered")
    refused = _handler("verify.evaluate").handler({"task_ids": [foreign["id"]]}, ctx)
    assert not refused.ok
    assert "not found in this project" in refused.error.message
    assert "bank" not in refused.error.message

    _handler("verify.record").handler({"kind": "manual", "result": "passed", "summary": "ok"}, ctx)
    mine = tasks.add(ctx.project_root, "Send the letter", acceptance="- [ ] sent")
    decision = _handler("verify.evaluate").handler({"task_ids": [mine["id"]]}, ctx)
    assert decision.ok and decision.data["outcome"] == OUTCOME_PARTIAL
    assert "Send the letter" in str(decision.data)


def test_with_a_test_suite_a_test_is_still_required(app_ctx, tmp_path):
    import json

    ctx = _tool_ctx(app_ctx, tmp_path)
    (ctx.project_root / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8"
    )
    _handler("verify.record").handler({"kind": "manual", "result": "passed"}, ctx)
    decision = _handler("verify.evaluate").handler({}, ctx)
    assert decision.ok and decision.data["outcome"] != OUTCOME_DONE


# -- 2026-12 review: only a pass is evidence, and a failure stays one -------------------


def _meta_record(
    kind, result, i, *, check=None, observed=None, stale=False, command="", **more
) -> dict:
    from rinari.verify.records import meta_line
    from rinari.verify.revision import PREFIX

    meta = {"by": "command" if check else "declared", **more}
    if check:
        meta["check"] = check
    if observed is not None:
        meta["observed"] = observed
    record = _record(kind, result, i, detail=f"{PREFIX}r1\n{meta_line(meta)}\nok output")
    return {**record, "stale": stale, "command": command}


def test_zero_failures_in_a_summary_is_no_failure():
    for text in (
        "test result: ok. 10 passed; 0 failed; 0 ignored",
        "ok | 3 passed | 0 failed",
        "passed=4 failed=0",
    ):
        record = _record("test", "passed", 1, summary=text)
        assert not is_false_success(record), text
        assert evaluate_gate(records=[record]).outcome == OUTCOME_DONE
    for text in ("1 failed, 9 passed", "10 failed", "failed=2"):
        assert is_false_success(_record("test", "passed", 1, summary=text)), text


def test_a_skipped_check_proves_nothing():
    decision = evaluate_gate(records=[_record("test", "skipped", 1)])
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    passed_then_skipped = [_record("test", "passed", 1), _record("test", "skipped", 2)]
    assert evaluate_gate(records=passed_then_skipped).outcome == OUTCOME_DONE


def test_a_failure_of_a_kind_nobody_required_still_fails():
    records = [_record("build", "failed", 1), _record("test", "passed", 2)]
    decision = evaluate_gate(records=records, required_kinds=("test",))
    assert decision.outcome == OUTCOME_FAILED
    assert "build" in decision.reasons[0]


def test_only_the_same_check_passing_later_resolves_a_command_failure():
    purchase = _meta_record("test", "failed", 1, check="aaa", command="npm test purchase")
    home = _meta_record("test", "passed", 2, check="bbb", command="npm test home")
    assert evaluate_gate(records=[purchase, home]).outcome == OUTCOME_FAILED
    again = _meta_record("test", "passed", 3, check="aaa", command="npm test purchase")
    assert evaluate_gate(records=[purchase, home, again]).outcome == OUTCOME_DONE
    # A failure recorded without a command is resolved by any later pass of its kind.
    declared = _record("test", "failed", 1)
    assert evaluate_gate(records=[declared, home]).outcome == OUTCOME_DONE


@pytest.mark.parametrize(
    ("failed", "later", "broader"),
    [
        # The ordinary fix flow: the failing file, then the whole folder.
        ("pytest tests/test_app.py", "pytest tests", True),
        ("pytest tests/test_app.py", "pytest", True),  # no path at all
        ("pytest tests/test_app.py", "pytest .", True),
        ("go test ./pkg/store", "go test ./...", True),
        ("pytest tests/unit/test_app.py", "pytest tests/*", True),
        ("pytest -x tests/test_app.py", "pytest -q tests", True),  # no-value options
        (
            "python -m pytest -q -p no:cacheprovider tests/test_app.py",
            "python -m pytest -q -p no:cacheprovider tests",
            True,
        ),
        # A value the failed run did not have may narrow the run.
        ("pytest tests/test_app.py", "pytest --maxfail=1 tests", False),
        ("pytest tests/test_app.py", "pytest -k fast tests", False),
        # Another check, or only part of the one that failed.
        ("pytest tests/test_app.py", "pytest tests/test_other.py", False),
        ("pytest tests/a.py tests/b.py", "pytest tests/a.py", False),
        ("pytest", "pytest tests", False),
        ("python -m pytest tests/test_app.py", "pytest tests", False),  # another program
        ("npm test", "npm run lint", False),
        # The folder it enters and where its output goes are not the run.
        ("cd app && pytest tests/test_app.py", "cd app && pytest", True),
        ("cd app; pytest tests/test_app.py", 'cd "app" && pytest -q tests', True),
        ("pytest app/tests/test_app.py", "cd app && pytest tests", True),
        ("cd app && pytest tests", "cd other && pytest tests", False),
        ("cd app && npm test", "cd other && npm test", False),
        ("cd app && pytest", "pytest", True),
        ("cd app && pytest", "cd other && pytest", False),
        # The whole of what ran in part, whatever comes before the paths.
        ("python -m pytest tests/test_app.py", "python -m pytest", True),
        ("npx vitest run src/a.test.ts", "npx vitest run", True),
        ("npm test -- a.test.js", "npm test", True),
        ("cargo test my_case", "cargo test", True),
        ("pytest -k slow tests/test_app.py", "pytest tests", True),
        ("pytest -p no:cacheprovider tests/a.py", "pytest -p no:cacheprovider", True),
        ("bun test", "bun test src/a.test.ts", False),
        ("npx vitest run", "npx vitest run src/a.test.ts", False),
        ("npm test", "npm test -- a.test.js", False),
        ("cargo test", "cargo test my_case", False),
        ("pytest tests/a.py tests/b.py", "python -m pytest", False),
        ("pytest tests/test_app.py", "pytest 2>&1 | tail -20", True),
        ("pytest tests/test_app.py 2>&1 | tail -5", "pytest tests > log.txt", True),
        ("pytest tests/a.py tests/b.py | tail -5", "pytest tests/a.py | tail -5", False),
        ("pytest tests/test_app.py", "pytest tests || true", False),
        ("pytest tests/test_app.py", "pytest tests && npm test", False),
    ],
)
def test_a_broader_run_of_the_same_check_is_told_from_the_text(failed, later, broader):
    from rinari.verify.gate import broader_command

    assert broader_command(later, "/proj", failed, "/proj") is broader


def test_the_same_words_in_another_folder_are_another_check():
    """`npm test` failing in one package was resolved by `npm test` in another."""
    from rinari.verify.gate import broader_command

    for command in ("npm test", "pytest tests", "pytest"):
        assert not broader_command(command, "/proj/b", command, "/proj/a"), command
        assert broader_command(command, "/proj/a", command, "/proj/a"), command
    # The project's `npm test` may not run the package's; `pytest` finds it.
    assert not broader_command("npm test", "/proj", "npm test", "/proj/a")
    assert broader_command("pytest", "/proj", "pytest", "/proj/a")


def test_a_bare_word_is_a_path_when_it_is_one_there():
    """`pytest tests unit` and `cargo test my_case` read the same: the disk tells."""
    from rinari.verify.gate import broader_command

    def broader(later, earlier, *folders):
        there = {f"/proj/{folder}" for folder in folders}
        return broader_command(
            later, "/proj", earlier, "/proj", lambda path: path.replace("c:", "") in there
        )

    assert broader("pytest tests", "pytest tests unit")  # nothing says they are folders
    assert not broader("pytest tests", "pytest tests unit", "tests", "unit")
    assert broader("pytest .", "pytest tests unit", "tests", "unit")
    # The command itself is no path, even beside a folder with its name.
    assert broader("npm test", "npm test -- a.test.js", "test", "a.test.js")
    assert not broader("npm test -- a.test.js", "npm test", "test", "a.test.js")
    assert not broader("bun test src/a.test.ts", "bun test", "test", "src/a.test.ts")


def test_a_broader_run_reads_windows_spellings():
    from rinari.verify.gate import broader_command

    failed = r"C:\Tools\Python\python.exe -m pytest tests\test_app.py"
    assert broader_command("python -m pytest TESTS", r"c:\proj", failed, r"C:\Proj")
    assert broader_command(r"python -m pytest \\?\C:\Proj\tests", "", failed, r"C:\Proj")
    # Run from the tests folder before, from the project after.
    assert broader_command("pytest tests", r"C:\Proj", "pytest test_app.py", r"C:\Proj\tests")
    assert not broader_command("pytest tests", r"C:\Proj", "pytest test_app.py", r"C:\Other\tests")


def test_a_broader_pass_resolves_a_failure_and_another_check_does_not():
    """`pytest tests/test_app.py` failed, the code was fixed and `pytest tests`
    passed: the gate said the failure was never run again (2026-12 review)."""
    failed = _meta_record(
        "test", "failed", 1, check="aaa", command="pytest tests/test_app.py", cwd="/proj"
    )
    broader = _meta_record("test", "passed", 2, check="bbb", command="pytest tests", cwd="/proj")
    other = _meta_record(
        "test", "passed", 2, check="ccc", command="pytest tests/test_other.py", cwd="/proj"
    )
    assert evaluate_gate(records=[failed, broader]).outcome == OUTCOME_DONE
    assert evaluate_gate(records=[failed, other]).outcome == OUTCOME_FAILED
    # A pass of another kind, however broad, is another check.
    lint = _meta_record("lint", "passed", 2, check="ddd", command="pytest tests", cwd="/proj")
    assert evaluate_gate(records=[failed, lint], required_kinds=()).outcome == OUTCOME_FAILED


def test_a_run_that_did_not_finish_is_never_a_failure():
    unfinished = _meta_record(
        "test", "error", 1, check="aaa", command="pytest tests", cwd="/proj", unfinished=True
    )
    alone = evaluate_gate(records=[unfinished], required_kinds=())
    assert alone.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert alone.reasons[0].startswith("did not finish in its time")
    assert "pytest tests" in alone.reasons[0]
    lint = _meta_record("lint", "passed", 2, check="bbb", command="ruff check", cwd="/proj")
    with_other = evaluate_gate(records=[unfinished, lint], required_kinds=())
    assert with_other.outcome == OUTCOME_PARTIAL
    assert with_other.reasons[0].startswith("did not finish in its time")
    # Until it, or a broader run of it, passes.
    narrower = _meta_record(
        "test", "passed", 3, check="ccc", command="pytest tests/test_app.py", cwd="/proj"
    )
    assert evaluate_gate(records=[unfinished, narrower]).outcome == OUTCOME_PARTIAL
    again = _meta_record("test", "passed", 3, check="aaa", command="pytest tests", cwd="/proj")
    assert evaluate_gate(records=[unfinished, again]).outcome == OUTCOME_DONE
    broader = _meta_record("test", "passed", 3, check="ddd", command="pytest", cwd="/proj")
    assert evaluate_gate(records=[unfinished, broader]).outcome == OUTCOME_DONE
    # It proves nothing either way: a failure before it still stands.
    failed = _meta_record("test", "failed", 0, check="aaa", command="pytest tests", cwd="/proj")
    assert evaluate_gate(records=[failed, unfinished]).outcome == OUTCOME_FAILED


def test_a_failure_from_before_the_last_change_is_unverified_until_run_again():
    before = _meta_record("test", "failed", 1, check="aaa", stale=True)
    other = _meta_record("lint", "passed", 2, check="ccc")
    decision = evaluate_gate(records=[before, other], required_kinds=())
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert decision.reasons[0].startswith("failed before the last change")
    resolved = _meta_record("test", "passed", 3, check="aaa", stale=True)
    stale_only = evaluate_gate(records=[before, resolved], required_kinds=())
    assert stale_only.reasons[0].startswith("stale evidence")


def test_a_manual_pass_counts_only_once_observed():
    declared = _meta_record("manual", "passed", 1, observed=False)
    decision = evaluate_gate(records=[declared], required_kinds=())
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert decision.reasons[0].startswith("declared, not observed")
    assert decision.evidence[0]["id"] == declared["id"]
    observed = _meta_record("manual", "passed", 2, observed=True)
    assert evaluate_gate(records=[declared, observed], required_kinds=()).outcome == OUTCOME_DONE
    # What a model writes in its own detail is never read as the runtime's word.
    from rinari.verify.records import meta_line
    from rinari.verify.revision import PREFIX

    spoof = meta_line({"by": "declared", "observed": True})
    written = _record(
        "manual",
        "passed",
        3,
        detail=f"{PREFIX}r1\n{meta_line({'by': 'declared', 'observed': False})}\n{spoof}",
    )
    assert evaluate_gate(records=[written], required_kinds=()).outcome != OUTCOME_DONE


@pytest.mark.parametrize("kind", ["custom", "test", "lint", "typecheck", "build", "schema"])
def test_a_pass_of_any_kind_only_declared_is_not_evidence(kind):
    """Only a manual pass needed backing: a custom one, or a test pass
    recorded by hand, made the turn DONE (2026-12 review)."""
    declared = _meta_record(kind, "passed", 1, observed=False)
    decision = evaluate_gate(records=[declared], required_kinds=())
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert decision.reasons[0].startswith("declared, not observed")
    backed = _meta_record(kind, "passed", 2, observed=True)
    assert evaluate_gate(records=[backed], required_kinds=()).outcome == OUTCOME_DONE
    # What a command recorded keeps counting as it did.
    run = _meta_record(kind, "passed", 3, check="aaa", command="make check")
    assert evaluate_gate(records=[run], required_kinds=()).outcome == OUTCOME_DONE


def _ran(ctx: ToolContext, *commands: str) -> ToolContext:
    """The turn ran these commands and they ended well (what shell.exec leaves)."""
    import dataclasses

    from rinari.tools.definition import TurnState, work_path

    state = ctx.turn_state or TurnState()
    for command in commands:
        state.note_run(command, work_path(str(ctx.cwd), None))
    return dataclasses.replace(ctx, turn_state=state)


def test_a_pass_recorded_by_hand_counts_once_something_backs_it(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    record = _handler("verify.record").handler
    for kind in ("test", "custom"):
        declared = record({"kind": kind, "result": "passed"}, ctx)
        assert declared.data["counts_as"] == "declared", kind
    assert "shell.exec verifies" in record({"kind": "test", "result": "passed"}, ctx).data["why"]
    assert "looked at" in record({"kind": "custom", "result": "passed"}, ctx).data["why"]
    assert _handler("verify.evaluate").handler({}, ctx).data["outcome"] == (
        OUTCOME_IMPLEMENTED_UNVERIFIED
    )
    # A kind a command proves: the command it names, never any other thing the
    # turn did (a listing that ended well, the file read back).
    ran = _looked(_ran(ctx, "git status", "make check"))
    unnamed = record({"kind": "test", "result": "passed"}, ran).data
    assert unnamed["counts_as"] == "declared" and "names no command" in unnamed["why"]
    made = {"kind": "test", "result": "passed", "command": "make check"}
    assert "counts_as" not in record(made, ran).data
    # A custom check without a command: only a look at what was delivered.
    only_ran = _ran(_tool_ctx_again(app_ctx, tmp_path, "a"), "make check")
    assert record({"kind": "custom", "result": "passed"}, only_ran).data["counts_as"] == "declared"
    assert "counts_as" not in record({"kind": "custom", "result": "passed"}, _looked(only_ran)).data
    # Naming a command: that command, or a broader run of it.
    named = {"kind": "test", "result": "passed", "command": "pytest tests"}
    narrower = _ran(_tool_ctx_again(app_ctx, tmp_path, "b"), "pytest tests/test_app.py")
    other = record(named, narrower).data
    assert other["counts_as"] == "declared" and "did not end well" in other["why"]
    assert "counts_as" not in record(named, _ran(narrower, "pytest")).data
    manual = {"kind": "manual", "result": "passed", "command": "pytest tests"}
    assert "counts_as" not in record(manual, _ran(narrower, "pytest tests")).data
    # A run before the turn's last write backs nothing.
    late = _ran(_tool_ctx_again(app_ctx, tmp_path, "c"), "make check")
    late.turn_state.note_write(["x"])
    assert record(made, late).data["counts_as"] == "declared"


def _tool_ctx_again(app_ctx, tmp_path, name):
    """Another project folder, so its records start empty."""
    (tmp_path / name).mkdir()
    return _tool_ctx(app_ctx, tmp_path / name)


def _details(decision) -> list[tuple[str, list[str]]]:
    data = decision.to_dict()
    assert len(data["details"]) == len(data["reasons"])  # parallel, in order
    return [(detail["code"], detail["items"]) for detail in data["details"]]


def test_each_reason_has_a_code_and_the_names_it_is_about():
    """The reasons are English sentences the owner may not read: `details`
    says the same as codes and names a client can word (2026-12 review)."""
    cmd = {"cwd": "/proj"}
    fails = _meta_record("test", "failed", 1, check="a", command="pytest tests/x.py", **cmd)
    false_pass = _meta_record("build", "passed", 2, check="b", command="make", **cmd)
    false_pass["summary"] = "2 FAILED"
    stale_fail = {**fails, "stale": True}
    late = _meta_record("test", "error", 1, check="c", command="pytest", unfinished=True, **cmd)
    stale_pass = _meta_record("lint", "passed", 1, check="d", command="ruff check", stale=True)
    declared = _meta_record("custom", "passed", 1, observed=False)
    lint = _meta_record("lint", "passed", 3, check="e", command="ruff check .", **cmd)
    blocked_task = {"title": "Checkout", "can_complete": False}

    def gate(records, **kwargs):
        return _details(evaluate_gate(records=records, **kwargs))

    assert gate([lint], blocked_reason="no key ") == [("blocked", ["no key"])]
    assert gate([fails, false_pass], unresolved=("the login",), required_kinds=()) == [
        ("failed", ["pytest tests/x.py", "make"]),
        ("unresolved", ["the login"]),
    ]
    assert gate([lint], left=("mobile view (your phone)",), required_kinds=()) == [
        ("left", ["mobile view (your phone)"])
    ]
    assert gate([stale_fail, lint], required_kinds=()) == [("failed_before", ["pytest tests/x.py"])]
    assert gate([late, lint], required_kinds=()) == [("unfinished", ["pytest"])]
    assert gate([stale_pass], required_kinds=()) == [("stale", ["ruff check"])]
    assert gate([declared], required_kinds=()) == [("declared", ["custom"])]
    assert gate([]) == [("no_evidence", [])]
    assert gate([lint], required_kinds=("test", "lint")) == [("missing", ["test"])]
    assert gate([lint], required_kinds=(), tasks=[blocked_task]) == [("tasks", ["Checkout"])]
    assert gate([lint], required_kinds=("lint",)) == [("passed", ["lint"])]
    from rinari.verify.gate import DETAIL_CODES

    assert len(DETAIL_CODES) == 12


def test_verify_evaluate_and_the_turns_verdict_carry_the_details(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    data = _handler("verify.evaluate").handler({"blocked_reason": "sin clave"}, ctx).data
    assert data["details"] == [{"code": "blocked", "items": ["sin clave"]}]
    assert data["reasons"] == ["blocked: sin clave"]


def test_what_is_left_is_partial_and_never_failed():
    records = [_record("test", "passed", 1)]
    decision = evaluate_gate(records=records, left=("mobile view (needs your phone)",))
    assert decision.outcome == OUTCOME_PARTIAL
    assert decision.reasons == ["left: mobile view (needs your phone)"]
    assert evaluate_gate(records=[], left=("x",)).outcome == OUTCOME_PARTIAL
    assert evaluate_gate(records=records, blocked_reason="no key").outcome == OUTCOME_BLOCKED


def test_a_manual_check_through_the_tool_says_when_it_was_only_declared(app_ctx, tmp_path):
    ctx = _tool_ctx(app_ctx, tmp_path)
    declared = _handler("verify.record").handler({"kind": "manual", "result": "passed"}, ctx)
    assert declared.ok and declared.data["counts_as"] == "declared"
    assert "looked at" in declared.data["why"]
    decision = _handler("verify.evaluate").handler({}, ctx)
    assert decision.data["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED
    looked = _looked(ctx)
    observed = _handler("verify.record").handler({"kind": "manual", "result": "passed"}, looked)
    assert "counts_as" not in observed.data
    assert _handler("verify.evaluate").handler({}, looked).data["outcome"] == OUTCOME_DONE
