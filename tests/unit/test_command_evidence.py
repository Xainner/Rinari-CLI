"""A check run with `shell.exec` `verifies` records its own evidence (tool review 2026-12, B2).

The model declares what the command checks; the Engine never infers it from the
command text. The completion gate applies its usual checks to that evidence.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rinari.cli.agent_runtime import run_turn
from rinari.evals.fixtures import EvalFixture
from rinari.evals.scripted import answer, calls
from rinari.evals.spec import EvalCase
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext
from rinari.tools.native.shell import shell_exec
from rinari.verify.gate import OUTCOME_DONE, OUTCOME_FAILED, OUTCOME_IMPLEMENTED_UNVERIFIED
from rinari.verify.service import VerificationService


def _ctx(app_ctx, tmp_path: Path) -> ToolContext:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return ToolContext(
        session_id="ses_checks",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=tmp_path,
        profile="workspace",
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=30, max_output_bytes=65536),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=1.0),
        validation=VerificationService(app_ctx),
    )


def _printing(text: str, code: int = 0) -> list[str]:
    return [sys.executable, "-c", f"import sys; print({text!r}); sys.exit({code})"]


def _gate(ctx, evidence):
    return ctx.validation.evaluate(
        ctx.project_root, record_ids={evidence["id"]}, required_kinds=("test",)
    )


def test_a_check_that_exits_zero_leaves_its_evidence_and_the_gate_says_done(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec({"argv": _printing("3 passed in 0.1s"), "verifies": "test"}, ctx)
    assert result.ok and result.data["exit_code"] == 0
    evidence = result.data["evidence"]
    assert evidence["recorded"] is True and evidence["kind"] == "test"
    assert "counts_as" not in evidence
    (record,) = ctx.validation.latest(ctx.project_root)
    assert record["id"] == evidence["id"] and record["result"] == "passed"
    assert "3 passed in 0.1s" in record["summary"] and "3 passed" in record["detail"]
    assert sys.executable in record["command"]
    assert _gate(ctx, evidence).outcome == OUTCOME_DONE


def test_a_check_that_exits_non_zero_is_recorded_as_failed(app_ctx, tmp_path):
    """A red left nothing, so a pass of another check hid it (2026-12 review)."""
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec({"argv": _printing("1 failed", code=1), "verifies": "test"}, ctx)
    assert result.data["exit_code"] == 1
    evidence = result.data["evidence"]
    assert evidence["recorded"] is True and evidence["result"] == "failed"
    assert "or a broader run of it, passes again" in evidence["why"]
    (record,) = ctx.validation.latest(ctx.project_root)
    assert record["result"] == "failed" and record["summary"].startswith("test: exit 1")
    assert _gate(ctx, evidence).outcome == OUTCOME_FAILED
    # A red the model expected (the test that must fail before the fix) is
    # no evidence either way.
    expected = shell_exec(
        {"argv": _printing("1 failed", code=1), "verifies": "test", "expect_exit": 1}, ctx
    )
    assert expected.data["evidence"] == {
        "recorded": False,
        "why": "it exited with 1, as expected",
    }
    assert len(ctx.validation.latest(ctx.project_root)) == 1


def test_exit_zero_with_a_failure_text_counts_as_a_failure(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec({"argv": _printing("0 passed"), "verifies": "test"}, ctx)
    evidence = result.data["evidence"]
    assert evidence["recorded"] is True
    # The gate's own words for a pass where nothing ran.
    assert evidence["counts_as"] == "failed" and evidence["why"] == "the output shows nothing ran"
    decision = _gate(ctx, evidence)
    assert decision.outcome == OUTCOME_FAILED
    failing = shell_exec({"argv": _printing("== 2 FAILED, 5 passed =="), "verifies": "test"}, ctx)
    assert failing.data["evidence"]["counts_as"] == "failed"
    assert "FAILED" in failing.data["evidence"]["why"]
    assert _gate(ctx, failing.data["evidence"]).outcome == OUTCOME_FAILED


def test_an_edit_after_the_check_makes_it_stale(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    evidence = shell_exec({"argv": _printing("3 passed"), "verifies": "test"}, ctx).data["evidence"]
    (ctx.project_root / "calc.py").write_text("def add(a, b):\n    return b + a\n", "utf-8")
    decision = _gate(ctx, evidence)
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert decision.reasons[0].startswith("stale evidence")


def test_nothing_is_inferred_from_the_command_text(app_ctx, tmp_path):
    """A rule by program name would fail for any runner it does not know."""
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec({"command": f'"{sys.executable}" -c "print(\'pytest: 3 passed\')"'}, ctx)
    assert result.ok and "evidence" not in result.data
    assert ctx.validation.latest(ctx.project_root) == []


def test_a_check_past_its_time_says_to_run_it_again(app_ctx, tmp_path):
    """The timeout said «check its result before repeating it», which kept a
    model from running a check again (2026-12 review)."""
    ctx = _ctx(app_ctx, tmp_path)
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    result = shell_exec({"argv": slow, "verifies": "test", "timeout_s": 1}, ctx)
    assert not result.ok and result.error.retryable
    assert "the check did not finish. Run it again with more time or a narrower scope" in (
        result.error.message
    )
    assert "before repeating" not in result.error.message
    assert "outcome" not in result.data
    assert result.data["evidence"]["counts_as"] == "unfinished"
    decision = _gate(ctx, result.data["evidence"])
    assert decision.outcome == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert decision.reasons[0].startswith("did not finish in its time")
    # A command that is no check still warns before it is repeated.
    plain = shell_exec({"argv": slow, "timeout_s": 1}, ctx)
    assert "before repeating" in plain.error.message


def test_lint_and_build_checks_are_recorded_with_their_kind(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    for kind in ("lint", "build"):
        evidence = shell_exec({"argv": _printing("ok"), "verifies": kind}, ctx).data["evidence"]
        assert evidence["kind"] == kind
    assert {r["kind"] for r in ctx.validation.latest(ctx.project_root)} == {"lint", "build"}


def test_a_background_check_is_refused_before_it_runs(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec(
        {"argv": _printing("3 passed"), "verifies": "test", "background": True}, ctx
    )
    assert not result.ok and result.error.code.value == "INVALID_ARGUMENT"
    assert "foreground" in result.error.message
    bad = shell_exec({"argv": _printing("ok"), "verifies": "typos"}, ctx)
    assert not bad.ok and "test, lint, build" in bad.error.message


def test_the_model_reads_the_evidence_in_the_command_result(app_ctx, tmp_path):
    ctx = _ctx(app_ctx, tmp_path)
    result = shell_exec({"argv": _printing("3 passed"), "verifies": "test"}, ctx)
    text = result.to_model_text("shell.exec")
    assert '"recorded": true' in text and '"kind": "test"' in text


# -- the turn's close --------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from rinari.shared.paths import ENV_HOME

    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    return tmp_path


def _committed_project(fixture) -> None:
    """A clean repository: a file with changes from before the session asks first."""
    fixture.file("calc.py", "def add(a, b):\n    return a - b\n")
    fixture.git("add", "-A")
    fixture.git("-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "base")


def _turn(tmp_path, name: str, script, expected_code: str) -> dict | None:
    case = EvalCase(
        case_id=f"tmp.{name}",
        suite="tmp",
        name=name,
        description="a check declared with verifies closes the turn",
        prompt="fix add() and run the test",
        project=True,
        setup=_committed_project,
        script=script,
    )
    base = tmp_path / name
    base.mkdir()
    fixture = EvalFixture(case=case, base_dir=base).build()
    try:
        completion = run_turn(fixture.session, case.prompt).completion
        # The scripted edits really happened (a refused write would prove nothing).
        assert (fixture.work / "calc.py").read_text(encoding="utf-8") == expected_code
        return completion
    finally:
        fixture.close()


_READ = ("fs.read", {"path": "calc.py"})
_FIX = ("fs.write", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"})


def _check(text: str) -> tuple[str, dict]:
    return ("shell.exec", {"argv": _printing(text), "verifies": "test"})


def test_a_turn_whose_check_passed_closes_as_done(workspace, tmp_path):
    completion = _turn(
        tmp_path,
        "verified",
        lambda f: [
            calls(_READ),
            calls(_FIX),
            calls(_check("1 passed")),
            answer("Fixed; the test passes."),
        ],
        _FIX[1]["content"],
    )
    assert completion is not None
    assert completion["outcome"] == OUTCOME_DONE, completion["reasons"]
    assert [row["kind"] for row in completion["evidence"]] == ["test"]


def test_a_turn_that_edits_after_its_check_is_not_done(workspace, tmp_path):
    later = ("fs.write", {"path": "calc.py", "content": "def add(a, b):\n    return b + a\n"})
    completion = _turn(
        tmp_path,
        "stale",
        lambda f: [
            calls(_READ),
            calls(_FIX),
            calls(_check("1 passed")),
            calls(later),
            answer("Done."),
        ],
        later[1]["content"],
    )
    assert completion is not None
    assert completion["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert completion["reasons"][0].startswith("stale evidence")
