"""The turn's verdict says what was shown, not what was said (2026-12 review).

The cases of the delivery review, through `run_turn` with a scripted model: a
manual check counts once the turn looked at what it delivered, a skipped check
is no evidence, «0 failed» is no failure, a failure of any kind (or of another
command) keeps the work from DONE, and what the answer leaves or what blocks it
reaches the verdict.
"""

from __future__ import annotations

import sys

import pytest

from rinari.cli.agent_runtime import run_turn
from rinari.evals.fixtures import EvalFixture
from rinari.evals.scripted import answer, calls
from rinari.evals.spec import EvalCase
from rinari.verify.gate import (
    OUTCOME_BLOCKED,
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_IMPLEMENTED_UNVERIFIED,
    OUTCOME_PARTIAL,
)

PAGE = "<button>Buy</button>\n"
CHECK = (
    "import pathlib, sys\n"
    "text = pathlib.Path('app.js').read_text()\n"
    "print('purchase: 1 passed' if 'fixed' in text else 'purchase: 1 failed')\n"
    "sys.exit(0 if 'fixed' in text else 1)\n"
)
# The same check over the paths it is given (any runner takes paths so).
SCOPED = (
    "import pathlib, sys\n"
    "ok = 'fixed' in pathlib.Path('app.js').read_text()\n"
    "print(' '.join(sys.argv[1:]), ': 1 passed' if ok else ': 1 failed')\n"
    "sys.exit(0 if ok else 1)\n"
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from rinari.shared.paths import ENV_HOME

    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    return tmp_path


def _project(fixture) -> None:
    fixture.file("README.md", "A shop.\n")
    fixture.file("check_purchase.py", CHECK)
    fixture.file("check.py", SCOPED)
    fixture.git("add", "-A")
    fixture.git("-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "base")


def _verdict(tmp_path, name: str, *steps) -> dict:
    """Run one turn whose model makes `steps` (one response each, then the last
    is its answer) and return the completion verdict."""
    responses = [
        calls(*step, id_prefix=f"r{index}-") if isinstance(step, list) else step
        for index, step in enumerate(steps)
    ]
    case = EvalCase(
        case_id=f"tmp.{name}",
        suite="tmp",
        name=name,
        description="the turn's verdict on a delivery",
        prompt="make the shop page and check it",
        project=True,
        setup=_project,
        script=lambda f: responses,
    )
    base = tmp_path / name
    base.mkdir()
    fixture = EvalFixture(case=case, base_dir=base).build()
    try:
        completion = run_turn(fixture.session, case.prompt).completion
    finally:
        fixture.close()
    assert completion is not None, "the gate did not run"
    return completion


def _write(path: str, content: str) -> tuple[str, dict]:
    return ("fs.write", {"path": path, "content": content})


def _read(path: str) -> tuple[str, dict]:
    return ("fs.read", {"path": path})


def _record(kind: str, result: str, **extra) -> tuple[str, dict]:
    return ("verify.record", {"kind": kind, "result": result, **extra})


def _run(text: str, code: int = 0, kind: str = "test") -> tuple[str, dict]:
    argv = [sys.executable, "-c", f"import sys; print({text!r}); sys.exit({code})"]
    return ("shell.exec", {"argv": argv, "verifies": kind})


_PURCHASE = ("shell.exec", {"argv": [sys.executable, "check_purchase.py"], "verifies": "test"})


def _check(*args: str, **extra) -> tuple[str, dict]:
    return (
        "shell.exec",
        {"argv": [sys.executable, "check.py", *args], "verifies": "test", **extra},
    )


def _finish(text: str, left: list[dict] | None = None):
    arguments = {"answer": text, **({"left": left} if left else {})}
    return calls(("turn.finish", arguments), id_prefix="fin-", say="")


# -- manual checks -------------------------------------------------------------------


def test_a_manual_check_of_a_page_nobody_opened_is_declared_not_done(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "manual",
        [_write("index.html", PAGE)],
        [_record("manual", "passed")],
        answer("Done: the page works."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]
    assert verdict["reasons"][0].startswith("declared, not observed")


def test_a_manual_check_after_reading_the_page_back_is_done(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "observed",
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_record("manual", "passed", summary="the button is there")],
        answer("Done: the page works."),
    )
    assert verdict["outcome"] == OUTCOME_DONE, verdict["reasons"]


def test_a_look_before_the_last_write_does_not_count(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "look-then-write",
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_write("style.css", "button { color: red }\n")],
        [_record("manual", "passed")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]
    assert verdict["reasons"][0].startswith("declared, not observed")


@pytest.mark.parametrize("kind", ["custom", "test"])
def test_a_pass_recorded_by_hand_with_nothing_behind_it_is_declared(workspace, tmp_path, kind):
    """Only a manual pass needed backing: a custom one, or a test pass
    recorded by hand, closed the turn as DONE (2026-12 review)."""
    verdict = _verdict(
        tmp_path,
        f"declared-{kind}",
        [_write("docs/report.md", "# Report\n")],
        [_record(kind, "passed", summary="checked")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]
    assert verdict["reasons"][0].startswith("declared, not observed")


@pytest.mark.parametrize(
    ("printed", "named", "outcome"),
    [
        ("3 passed", True, OUTCOME_DONE),
        ("3 passed", False, OUTCOME_IMPLEMENTED_UNVERIFIED),
        # Exit 0 is the pipe's: the output says a test failed.
        ("1 failed, 2 passed", True, OUTCOME_IMPLEMENTED_UNVERIFIED),
    ],
    ids=["named", "not-named", "its-output-shows-a-failure"],
)
def test_a_test_pass_recorded_by_hand_counts_once_the_command_it_names_ended_well(
    workspace, tmp_path, printed, named, outcome
):
    command = f"echo {printed}"
    verdict = _verdict(
        tmp_path,
        "backed",
        [_write("app.js", "export const buy = () => 2; // fixed\n")],
        [("shell.exec", {"command": command})],
        [_read("app.js")],
        [_record("test", "passed", summary="checked", **({"command": command} if named else {}))],
        answer("Done."),
    )
    assert verdict["outcome"] == outcome, verdict["reasons"]


def test_a_page_with_no_record_is_unverified(workspace, tmp_path):
    verdict = _verdict(tmp_path, "empty", [_write("index.html", PAGE)], answer("Done."))
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert verdict["reasons"][0].startswith("no validation evidence")


def test_an_edit_after_the_check_makes_it_stale(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "stale",
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_record("manual", "passed")],
        [_write("index.html", "<button>Buy now</button>\n")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED
    assert verdict["reasons"][0].startswith("stale evidence")


# -- what counts as a pass or a failure ----------------------------------------------


def test_a_skipped_test_is_no_evidence(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "skipped",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_record("test", "skipped", summary="1 skipped")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]


def test_zero_failures_is_no_failure(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "no-failures",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_record("test", "passed", detail="10 passed, 0 failed")],
        [_run("test result: ok. 10 passed; 0 failed; 0 ignored")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_DONE, verdict["reasons"]


def test_a_failed_build_is_not_hidden_by_a_passing_test(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "failed-build",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_record("build", "failed", summary="build failed: missing import")],
        [_record("test", "passed", summary="3 passed")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_FAILED, verdict["reasons"]
    assert "build" in verdict["reasons"][0]


def test_a_failing_test_is_not_hidden_by_another_passing_one(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "two-tests",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_PURCHASE],
        [_run("home: 1 passed")],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_FAILED, verdict["reasons"]
    assert "check_purchase.py" in verdict["reasons"][0]


def test_the_same_check_passing_after_the_fix_resolves_its_failure(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "fixed",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_PURCHASE],
        [_write("app.js", "export const buy = () => 2; // fixed\n")],
        [_PURCHASE],
        answer("Fixed; the purchase test passes."),
    )
    assert verdict["outcome"] == OUTCOME_DONE, verdict["reasons"]


def test_a_failure_not_run_again_after_the_fix_is_unverified(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "not-rerun",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_PURCHASE],
        [_write("app.js", "export const buy = () => 2; // fixed\n")],
        [_run("home: 1 passed")],
        answer("Fixed."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]
    assert verdict["reasons"][0].startswith("failed before the last change")


def test_the_failing_file_then_the_whole_suite_passing_is_done(workspace, tmp_path):
    """The ordinary fix flow: the failing test file, the fix, then the whole
    suite. The gate said the failure was never run again (2026-12 review)."""
    verdict = _verdict(
        tmp_path,
        "broader",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_check("tests/test_app.py")],
        [_write("app.js", "export const buy = () => 2; // fixed\n")],
        [_check("-q", "tests")],
        answer("Fixed; the whole suite passes."),
    )
    assert verdict["outcome"] == OUTCOME_DONE, verdict["reasons"]


@pytest.mark.parametrize(
    "later",
    [("tests/test_other.py",), ("--only=fast", "tests")],
    ids=["another-file", "a-value-it-did-not-have"],
)
def test_a_run_that_is_not_broader_resolves_nothing(workspace, tmp_path, later):
    verdict = _verdict(
        tmp_path,
        "not-broader",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_check("tests/test_app.py")],
        [_write("app.js", "export const buy = () => 2; // fixed\n")],
        [_check(*later)],
        answer("Fixed."),
    )
    assert verdict["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, verdict["reasons"]
    assert verdict["reasons"][0].startswith("failed before the last change")


_SLOW = (
    "shell.exec",
    {
        "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
        "verifies": "test",
        "timeout_s": 1,
    },
)


def test_a_check_past_its_time_proves_nothing_either_way(workspace, tmp_path):
    """A run stopped at its time was a failure: FAILED, though nothing failed."""
    with_other = _verdict(
        tmp_path,
        "timeout",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_SLOW],
        [_run("home: 1 passed")],
        answer("Done."),
    )
    assert with_other["outcome"] == OUTCOME_PARTIAL, with_other["reasons"]
    assert with_other["reasons"][0].startswith("did not finish in its time")
    # The same, as a code and the command, for a client to say in Spanish.
    [detail] = with_other["details"]
    assert detail["code"] == "unfinished" and "time.sleep(30)" in detail["items"][0]
    alone = _verdict(
        tmp_path,
        "timeout-alone",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_SLOW],
        answer("Done."),
    )
    assert alone["outcome"] == OUTCOME_IMPLEMENTED_UNVERIFIED, alone["reasons"]
    assert "time.sleep(30)" in alone["reasons"][0]


# -- the policies agree, and the answer's own words count ----------------------------


def test_without_a_test_suite_the_turn_asks_what_the_tool_asked(workspace, tmp_path):
    """verify.evaluate said DONE (no suite: any check) and the turn closed as
    PARTIAL (a .js edit wanted a test the project cannot run)."""
    verdict = _verdict(
        tmp_path,
        "no-suite",
        [_write("app.js", "export const buy = () => 1;\n")],
        [_read("app.js")],
        [_record("manual", "passed", summary="buy() is exported")],
        [("verify.evaluate", {})],
        answer("Done."),
    )
    assert verdict["outcome"] == OUTCOME_DONE, verdict["reasons"]


def test_what_the_answer_leaves_is_partial(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "missing-flow",
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_record("manual", "passed")],
        _finish(
            "The desktop page is done; the mobile view is left.",
            [{"what": "Mobile view", "why": "needs a check on your phone"}],
        ),
    )
    assert verdict["outcome"] == OUTCOME_PARTIAL, verdict["reasons"]
    assert verdict["reasons"] == ["left: Mobile view (needs a check on your phone)"]


def test_a_blocker_the_turn_reported_keeps_it_blocked(workspace, tmp_path):
    verdict = _verdict(
        tmp_path,
        "blocked",
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_record("manual", "passed")],
        [("verify.evaluate", {"blocked_reason": "the payment key is missing"})],
        answer("The page is ready; payments wait for the key."),
    )
    assert verdict["outcome"] == OUTCOME_BLOCKED, verdict["reasons"]
    assert "payment key" in verdict["reasons"][0]


def test_a_blocked_step_of_the_turns_list_keeps_it_blocked(workspace, tmp_path):
    items = [
        {"id": "s1", "content": "Make the page", "status": "completed"},
        {
            "id": "s2",
            "content": "Payments",
            "status": "blocked",
            "blocked_reason": "the payment key is missing",
        },
    ]
    verdict = _verdict(
        tmp_path,
        "blocked-step",
        [("checklist.update", {"items": items})],
        [_write("index.html", PAGE)],
        [_read("index.html")],
        [_record("manual", "passed")],
        _finish("The page is ready; payments wait for the key."),
    )
    assert verdict["outcome"] == OUTCOME_BLOCKED, verdict["reasons"]
    assert verdict["reasons"] == ["blocked: Payments: the payment key is missing"]


# -- what the runtime logs, by tool ----------------------------------------------------


def test_the_runtime_logs_writes_and_looks_by_tool(tmp_path):
    from types import SimpleNamespace

    from rinari.tools.definition import TurnState, work_path
    from rinari.tools.runtime import _note_work

    state = TurnState()
    ctx = SimpleNamespace(turn_state=state, cwd=tmp_path)
    root = work_path(str(tmp_path), None)

    _note_work("fs.write", {"path": "index.html", "content": PAGE}, ctx)
    assert not state.looked_since_last_write(root)
    _note_work("browser.open", {"url": "https://example.com/"}, ctx)  # the web
    assert state.page is None and not state.looked_since_last_write(root)
    _note_work("browser.open", {"url": "http://localhost:5173/"}, ctx)
    assert state.looked_since_last_write(root)
    _note_work("fs.patch", {"files": [{"path": "style.css"}]}, ctx)
    assert not state.looked_since_last_write(root)
    _note_work("browser.screenshot", {}, ctx)  # the local page loaded before
    assert state.looked_since_last_write(root)
    # A command that rewrote files is a write too (the tracker reports them).
    state.note_write([work_path("dist/app.js", tmp_path)])
    _note_work("documents.validate", {"document": "artifact://doc/1"}, ctx)  # no file
    _note_work("fs.read", {"path": "notes/elsewhere.txt"}, ctx)  # not delivered
    assert not state.looked_since_last_write(root)
    _note_work("fs.read", {"paths": ["README.md", "index.html"]}, ctx)
    assert state.looked_since_last_write(root)


def test_a_look_at_what_was_delivered_is_not_forgotten_after_many_reads(tmp_path):
    """The log kept the last 64 looks: reading the delivered file back, then
    70 other files, lost the look (2026-12 review)."""
    from types import SimpleNamespace

    from rinari.tools.definition import TurnState, work_path
    from rinari.tools.runtime import _note_work

    state = TurnState()
    ctx = SimpleNamespace(turn_state=state, cwd=tmp_path)
    root = work_path(str(tmp_path), None)
    _note_work("fs.write", {"path": "docs/Report.md", "content": "# R"}, ctx)
    _note_work("fs.read", {"path": "docs/Report.md"}, ctx)
    for index in range(70):
        _note_work("fs.read", {"path": f"src/module_{index}.py"}, ctx)
    assert state.looked_since_last_write(root)


def test_files_a_command_rewrote_count_as_a_write(tmp_path):
    """The change tracker reports what a tool changed; a look before is stale."""
    from rinari.tools.definition import (
        RISK_LOW,
        SIDE_EFFECT_NONE,
        ClassifiedAction,
        ToolDefinition,
        ToolResult,
        TurnState,
        work_path,
    )
    from tests.unit.test_tool_runtime import _ctx, _runtime

    root = tmp_path / "proj"
    root.mkdir()
    (root / "index.html").write_text(PAGE, encoding="utf-8")

    class Tracker:
        def before_tool(self, tool, arguments, ctx):
            return tool

        def after_tool(self, observation):
            return [str(root / "index.html")] if observation == "test.rewrite" else []

    import dataclasses

    state = TurnState()
    ctx = dataclasses.replace(_ctx(tmp_path, root), turn_state=state, change_tracker=Tracker())
    runtime, _ = _runtime(ctx, tmp_path)
    for name in ("test.rewrite", "test.idle"):
        runtime.registry.register(
            ToolDefinition(
                name=name,
                description="test",
                input_schema={"type": "object", "properties": {}},
                risk=RISK_LOW,
                side_effects=SIDE_EFFECT_NONE,
                handler=lambda arguments, ctx: ToolResult(ok=True, data={}),
                classify=lambda arguments: ClassifiedAction("state.read"),
            )
        )
    assert runtime.execute("fs.read", {"path": "index.html"}, ctx).ok
    assert state.looked_since_last_write(work_path(str(root), None))
    assert runtime.execute("test.idle", {}, ctx).ok
    assert state.looked_since_last_write(work_path(str(root), None))
    assert runtime.execute("test.rewrite", {}, ctx).ok
    assert work_path(str(root / "index.html"), None) in state.written
    assert not state.looked_since_last_write(work_path(str(root), None))
