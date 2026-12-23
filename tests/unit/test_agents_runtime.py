"""Multi-agent runtime tests (phase 6): registry, orchestrator, worktrees, tools, isolation."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.agents.definition import (
    BUILTIN_AGENTS,
    MAX_DEPTH,
    AgentBudget,
    AgentDefinition,
)
from rinari.agents.orchestrator import (
    AgentOrchestrator,
    AgentResult,
    OrchestratorError,
    SubagentRunSpec,
    extract_evidence,
    parse_validation_block,
)
from rinari.agents.registry import AgentRegistry
from rinari.agents.worktree_manager import WorktreeError, WorktreeManager
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git binary not available")


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout.strip()


@pytest.fixture
def git_repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "rintest@example.com")
    _git(root, "config", "user.name", "Rintest")
    (root / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_builtin_agents_six():
    names = sorted(BUILTIN_AGENTS)
    assert names == sorted(
        ["explore", "reviewer", "debugger", "researcher", "implementer", "verifier"]
    )
    for name in ("explore", "reviewer", "verifier"):
        assert BUILTIN_AGENTS[name].profile == "inherit"
    assert BUILTIN_AGENTS["implementer"].profile == "inherit"


def test_an_agent_that_only_looks_is_asked_to_and_is_not_said_to_be_limited():
    """`verifier` said "Read-only" with the session's permissions: it could write."""
    for name in ("explore", "reviewer", "verifier"):
        agent = BUILTIN_AGENTS[name]
        words = f"{agent.description} {agent.objective}".lower()
        assert "do not change" in words, name
        assert agent.profile == "inherit" and not agent.tool_allowlist
        assert "read-only" not in words, name


def test_registry_lists_builtins_without_project():
    registry = AgentRegistry()
    agents = registry.list(None)
    assert set(agents) == set(BUILTIN_AGENTS)


def test_registry_project_agents_require_trust(tmp_path):

    root = tmp_path / "proj"
    (root / ".rinari" / "agents").mkdir(parents=True)
    (root / ".rinari" / "agents" / "doc-writer.md").write_text(
        "---\n"
        "name: doc-writer\n"
        "description: Writes docs.\n"
        "profile: read-only\n"
        "tools:\n"
        "  - fs.read\n"
        "---\n",
        encoding="utf-8",
    )

    class FakeTrust:
        def __init__(self):
            self.trusted = set()

        def is_trusted(self, path):
            return path in self.trusted

        def add(self, path):
            self.trusted.add(path)

    trust = FakeTrust()
    registry = AgentRegistry(trust)
    assert "doc-writer" not in registry.list(root)
    trust.add(root)
    agents = registry.list(root)
    assert "doc-writer" in agents
    assert agents["doc-writer"].provenance == "project"
    assert agents["doc-writer"].profile == "read-only"


def test_registry_validate_flags_write_tools_in_read_only():
    agent = AgentDefinition(
        name="cheat",
        description="",
        objective="",
        tool_allowlist=("fs.read", "fs.write"),
        profile="read-only",
    )
    issues = AgentRegistry()._check(agent)
    assert {"code": "WRITE_TOOL_IN_READ_ONLY", "message": issues[0]["message"]}


# ---------------------------------------------------------------------------
# Worktrees
# ---------------------------------------------------------------------------


def test_worktree_create_commit_patch_merge(git_repo):
    manager = WorktreeManager(git_repo)
    info = manager.create("implementer")
    assert info.branch.startswith("rinari/implementer")
    assert (info.path / "app.py").is_file()

    (info.path / "app.py").write_text("print('changed')\n", encoding="utf-8")
    (info.path / "new.py").write_text("x = 1\n", encoding="utf-8")
    committed = manager.commit_result(info, "implementer: change")
    assert committed["committed"] is True
    assert committed["commit"]
    assert sorted(committed["changed_files"]) == ["app.py", "new.py"]

    patch = manager.patch(info)
    assert "changed" in patch
    assert manager.changed_files_against_base(info) == ["app.py", "new.py"]

    merged = manager.try_merge(info)
    assert merged["merged"] is True
    assert (git_repo / "new.py").is_file()
    assert "changed" in (git_repo / "app.py").read_text(encoding="utf-8")

    assert manager.remove(info, force=True) is True


def test_worktree_conflict_detection(git_repo):
    manager = WorktreeManager(git_repo)
    info = manager.create("implementer")
    # Diverge both sides on the same file.
    (info.path / "app.py").write_text("from worker\n", encoding="utf-8")
    manager.commit_result(info, "worker change")
    (git_repo / "app.py").write_text("from main\n", encoding="utf-8")
    _git(git_repo, "commit", "-q", "-am", "main change")

    merged = manager.try_merge(info)
    assert merged["merged"] is False
    assert "app.py" in merged["conflicts"]
    assert manager.abort_merge() is True


def test_worktree_requires_repo(tmp_path):
    with pytest.raises(WorktreeError) as exc:
        WorktreeManager(tmp_path).create("x")
    assert exc.value.code == "NOT_A_REPO"


def test_worktree_branch_numbering(git_repo):
    manager = WorktreeManager(git_repo)
    a = manager.create("implementer")
    b = manager.create("implementer")
    assert a.branch.endswith("-2") or b.branch.endswith("-2")


# ---------------------------------------------------------------------------
# Orchestrator (deterministic fake runner)
# ---------------------------------------------------------------------------


class FakeRunner:
    """Scripted SubagentRunner: finishes immediately with the given result."""

    def __init__(self, results: dict[str, AgentResult] | None = None, delay_s: float = 0.0):
        self._results = results or {}
        self._delay = delay_s
        self.seen: list[SubagentRunSpec] = []

    def run(self, spec: SubagentRunSpec) -> AgentResult:
        self.seen.append(spec)
        if self._delay:
            time.sleep(self._delay)
        result = self._results.get(spec.definition.name)
        if result is None:
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary=f"done: {spec.objective}",
            )
        return result


def _orchestrator(runner=None, **kwargs) -> AgentOrchestrator:
    clock = FakeClock(start=1_700_000_000.0, step=0.1)
    events: list[tuple[str, dict]] = []
    # A task join only fires when both a service and a task file are wired.
    if kwargs.get("task_service") is not None and "task_path" not in kwargs:
        kwargs["task_path"] = "/tmp/tasks.md"
    orch = AgentOrchestrator(
        runner or FakeRunner(),
        registry=AgentRegistry(),
        clock=clock,
        event_sink=lambda sid, event, payload: events.append((event, payload)),
        **kwargs,
    )
    orch.bind_session("s1")
    orch.events = events  # test hook
    return orch


def test_spawn_wait_result_roundtrip():
    orch = _orchestrator()
    agent_id = orch.spawn("explore", "find the entry point")
    assert agent_id.startswith("agt_")
    status = orch.status(agent_id)
    assert status["agent"] == "explore"
    assert status["profile"] == "inherit"
    result = orch.wait(agent_id)
    assert result.ok is True
    assert "done: find the entry point" in result.summary
    assert orch.status(agent_id)["state"] == "completed"


def test_unknown_agent_rejected():
    orch = _orchestrator()
    with pytest.raises(OrchestratorError) as exc:
        orch.spawn("warp", "go fast")
    assert exc.value.code == "AGENT_DEFINITION"
    assert "explore" in exc.value.message


def test_limit_concurrent_blocks_spawn():
    started = threading.Event()
    release = threading.Event()

    class SlowRunner:
        def run(self, spec):
            started.set()
            release.wait(timeout=10)
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary="done",
            )

    orch = _orchestrator(SlowRunner(), max_concurrent=2)
    ids = [orch.spawn("explore", f"task {i}") for i in range(2)]
    assert started.wait(timeout=5)
    with pytest.raises(OrchestratorError) as exc:
        orch.spawn("reviewer", "blocked by concurrency")
    assert exc.value.code == "LIMIT_CONCURRENT"
    release.set()
    for aid in ids:
        orch.wait(aid)


def test_limit_total_and_depth():
    orch = _orchestrator(max_total=3)
    for i in range(3):
        orch.spawn("explore", f"t{i}")
    with pytest.raises(OrchestratorError) as exc:
        orch.spawn("explore", "over")
    assert exc.value.code == "LIMIT_TOTAL"

    deep = _orchestrator(max_depth=MAX_DEPTH)
    with pytest.raises(OrchestratorError) as exc:
        deep.spawn("explore", "at depth", depth=MAX_DEPTH)
    assert exc.value.code == "LIMIT_DEPTH"


def test_cancel_marks_terminal_non_success_state():
    class SleepRunner:
        def run(self, spec):
            start = time.monotonic()
            while time.monotonic() - start < 5:
                if spec.token.cancelled:
                    raise RuntimeError("cancelled")
                time.sleep(0.02)
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary="late",
            )

    orch = _orchestrator(SleepRunner())
    agent_id = orch.spawn("explore", "long task")
    time.sleep(0.1)
    assert orch.cancel(agent_id, reason="user") is True
    orch.wait(agent_id, timeout_s=10)
    # A cancelled/failed agent is terminal and never counts as success.
    state = orch.status(agent_id)["state"]
    assert state in ("failed", "cancelled", "budget")
    assert orch.result(agent_id).ok is False
    # Cancelling a terminal agent is a no-op.
    assert orch.cancel(agent_id) is False


def test_message_queue_feeds_spec():
    class MessageRunner:
        def run(self, spec):
            import queue as _q

            from rinari.agents.orchestrator import message_text

            try:
                text = message_text(spec.messages.get(timeout=5))
            except _q.Empty:
                text = None
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary=f"got:{text}",
            )

    orch = _orchestrator(MessageRunner())
    agent_id = orch.spawn("explore", "task")
    assert orch.message(agent_id, "follow-up!") is True
    result = orch.wait(agent_id)
    assert "got:follow-up!" in result.summary


def test_subagent_hooks_emitted():
    orch = _orchestrator()
    agent_id = orch.spawn("explore", "task")
    orch.wait(agent_id)
    events = [e for e, _ in orch.events]
    assert "SubagentStart" in events
    assert "SubagentStop" in events
    stop_payload = next(p for e, p in orch.events if e == "SubagentStop")
    assert stop_payload["agent_id"] == agent_id
    assert stop_payload["status"] == "completed"


def test_synthesize_duplicates_contradictions_and_task_join():
    from rinari.agents.orchestrator import AgentResult

    duplicate = "src/app.py"
    results = {
        "implementer": AgentResult(
            agent="implementer",
            objective="task",
            status="completed",
            summary="done",
            files_changed=(duplicate, "src/a.py"),
            validation={"tests": "passed"},
        ),
        "reviewer": AgentResult(
            agent="reviewer",
            objective="task",
            status="completed",
            summary="done",
            files_changed=(duplicate,),
            validation={"tests": "failed"},
        ),
    }
    updated: list[tuple] = []

    class FakeTaskService:
        def update(self, path, task_id, **fields):
            updated.append((task_id, fields))
            return {}

    orch = _orchestrator(FakeRunner(results), task_service=FakeTaskService())
    # Both agents own task 1; one fails validation -> no auto-join.
    a1 = orch.spawn("implementer", "do it", task_id="t1")
    a2 = orch.spawn("reviewer", "check it", task_id="t1")
    report = orch.synthesize([a1, a2])
    dup_files = [d["file"] for d in report["duplicate_work"]]
    assert duplicate in dup_files
    checks = {c["check"]: c for c in report["contradictions"]}
    assert "tests" in checks
    assert checks["tests"]["passed_by"] == ["implementer"]
    assert checks["tests"]["failed_by"] == ["reviewer"]
    assert report["all_ok"] is False
    assert updated == []

    # All-ok path joins the task.
    updated.clear()
    orch2 = _orchestrator(
        FakeRunner({"implementer": results["implementer"], "explore": results["implementer"]}),
        task_service=FakeTaskService(),
    )
    b1 = orch2.spawn("implementer", "do it", task_id="t2")
    b2 = orch2.spawn("explore", "look", task_id="t2")
    report2 = orch2.synthesize([b1, b2])
    assert report2["all_ok"] is True
    assert any(tid == "t2" and fields.get("status") == "done" for tid, fields in updated)


def _reports(**reports) -> FakeRunner:
    """Runs that finished, by agent, with the report each one ended with."""
    return FakeRunner(
        {
            agent: AgentResult(
                agent=agent,
                objective="task",
                status="completed",
                summary=text,
                validation=parse_validation_block(text),
            )
            for agent, text in reports.items()
        }
    )


def test_a_run_that_finished_with_a_failed_check_is_not_ok():
    """It had finished, so its red tests were «all_ok» for the main agent."""
    import json

    from rinari.agents.tools import AgentToolHost, agent_tools

    updated = []

    class Tasks:
        def update(self, path, task_id, **fields):
            updated.append(task_id)

    runner = _reports(
        implementer='Done.\n```json\n{"tests": "failed (2 of 10)", "lint": "passed"}\n```',
        verifier='Checked.\n```json\n{"tests": "passed"}\n```',
        explore="It starts in app.py:1.",
    )
    orch = _orchestrator(runner, task_service=Tasks())
    red, green, silent = (
        orch.spawn(agent, "task", task_id=agent) for agent in ("implementer", "verifier", "explore")
    )
    for agent_id in (red, green, silent):
        orch.wait(agent_id)

    notices = {line.split("Subagent ")[1].split()[0]: line for line in orch.completion_notices()}
    assert "has finished: completed, but its validation failed (tests)." in notices[red]
    assert "has finished: completed." in notices[green]
    collected = json.loads(orch.collect_for_final(CancellationToken()))
    assert [row["validation_result"] for row in collected] == ["failed", "passed", "not_reported"]
    wait = next(t for t in agent_tools(AgentToolHost(orch)) if t.name == "agent.wait").handler
    ctx = SimpleNamespace(deadline_at=None, cancellation=None, turn_state=None)
    read = wait({"agent_id": red}, ctx).data
    assert (read["status"], read["validation_result"], read["ok"]) == ("completed", "failed", False)

    report = orch.synthesize([red, green, silent])
    # How each run ended and what its validation said are two facts.
    assert [(row["agent_id"], row["status"]) for row in report["agents"]] == [
        (red, "completed"),
        (green, "completed"),
        (silent, "completed"),
    ]
    assert [(row["validation_result"], row["ok"]) for row in report["agents"]] == [
        ("failed", False),
        ("passed", True),
        ("not_reported", True),
    ]
    assert report["all_ok"] is False
    assert report["note"] == (
        f"The validation of {red} (implementer) failed: tests. "
        f"No passed validation reported by {silent} (explore)."
    )
    # Nor is a task done with a check in red.
    assert updated == ["verifier", "explore"]
    # One that reported nothing does not fail the rest, nor passes for checked.
    report = orch.synthesize([green, silent])
    assert report["all_ok"] is True and "explore" in report["note"]
    assert "note" not in orch.synthesize([green])


@pytest.mark.parametrize(
    ("said", "result"),
    [
        ("passed", "passed"),
        ("FAILED", "failed"),
        ("failed: test_login", "failed"),
        ("2 failed, 8 passed", "failed"),
        ("8 passed, 0 failed", "passed"),
        ("passed: 8, failed: 0", "passed"),
        ({"passed": 8, "failed": 2}, "failed"),
        ({"passed": 8, "failed": 0}, "passed"),
        (False, "failed"),
        (True, "passed"),
        ("skipped", "not_reported"),
        ("not run", "not_reported"),
        ("3 failures", "failed"),
        ("3 failing", "failed"),
        ("2 errors", "failed"),
        ("error: exit 1", "failed"),
        ("FAILED (failures=2)", "failed"),
        ("passed, no failed tests", "passed"),
        ("all tests passed; none failed", "passed"),
        ("passed without failures", "passed"),
        ("passed: none of the 8 tests failed", "passed"),
        ("none of the tests failed", "not_reported"),
        ("8 passed, 0 errors", "passed"),
        ("error handling tests passed", "passed"),
        ("errors: 0, passed: 8", "passed"),
        ("0 failures", "not_reported"),
        ("not passed", "not_reported"),
        ("didn't pass", "not_reported"),
        ("should pass", "not_reported"),
        ("OK", "not_reported"),
    ],
)
def test_a_check_is_read_with_its_details(said, result):
    import json

    text = f"Done.\n```json\n{json.dumps({'tests': said})}\n```"
    read = AgentResult(
        "explore", "task", "completed", text, validation=parse_validation_block(text)
    )
    assert read.validation_result == result


def test_the_validation_is_the_block_the_report_ends_with():
    text = (
        'The server answers:\n```json\n{"status": "passed", "rows": 3}\n```\n'
        'So:\n```json\n{"tests": "passed", "e2e": "Failed (1)", "note": "Failed to log in"}\n```'
    )
    assert parse_validation_block(text) == {"tests": "passed", "e2e": "Failed (1)"}
    assert parse_validation_block(text + '\n```json\n{"rows": 3}\n```')["e2e"] == "Failed (1)"


def test_result_none_before_terminal():
    release = threading.Event()

    class Slow:
        def run(self, spec):
            release.wait(timeout=10)
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary="done",
            )

    orch = _orchestrator(Slow())
    agent_id = orch.spawn("explore", "task")
    assert orch.result(agent_id) is None
    release.set()
    assert orch.wait(agent_id).ok


# ---------------------------------------------------------------------------
# Evidence / validation helpers
# ---------------------------------------------------------------------------


def test_extract_evidence_and_validation_parsing():
    text = (
        "Changed src/app.py:42 and src/lib/ts:7. "
        "Artifacts at artifact://run-1/out.log\n"
        "```json\n"
        '{"tests": "passed", "lint": "skipped"}\n'
        "```"
    )
    refs = extract_evidence(text)
    assert "src/app.py:42" in refs
    assert "artifact://run-1/out.log" in refs
    validation = parse_validation_block(text)
    assert validation == {"tests": "passed", "lint": "skipped"}
    assert parse_validation_block("no block here") == {}


# ---------------------------------------------------------------------------
# Agent tools: registration + policy surface
# ---------------------------------------------------------------------------


def test_agent_tools_registered_and_classified():
    from rinari.agents.tools import AgentToolHost, agent_tools
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PermissionProfile, PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
    from rinari.tools.definition import ToolContext
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    runner = FakeRunner()
    orch = AgentOrchestrator(runner, registry=AgentRegistry(), clock=FakeClock())
    tools = {t.name: t for t in agent_tools(AgentToolHost(orchestrator=orch))}
    assert set(tools) == {
        "agent.spawn",
        "agent.wait",
        "agent.status",
        "agent.message",
        "agent.cancel",
        "agent.result",
        "agent.synthesize",
    }
    # Delegating has its own capability (plan 0.4.0 #5), allowed in every
    # profile: the child inherits the parent's profile and only narrows it.
    action = tools["agent.spawn"].classify_action({})
    assert action.capability == "agent.delegate"
    assert tools["agent.wait"].classify_action({}).capability == "state.read"

    registry = ToolRegistry()
    registry.register_all(tooldefs for tooldefs in tools.values())
    runtime = ToolRuntime(
        registry,
        PolicyEngine(),
        ApprovalEngine(prompt=None),
        clock=FakeClock(),
    )
    scope_ro_ctx = ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=Path("/tmp"),
        project_root=Path("/tmp"),
        user_home=Path("/tmp"),
        profile=PermissionProfile.READ_ONLY,
        sandbox=FilesystemSandbox(read_root=Path("/tmp")),
        limits=ProcessLimits(),
        artifact_root=Path("/tmp/artifacts"),
        clock=FakeClock(),
    )
    # REVIEW/PLAN (read-only) spawn read-only reviewers in parallel (#5).
    for objective in ("review the api", "review the ui"):
        result = runtime.execute(
            "agent.spawn", {"agent": "reviewer", "objective": objective}, scope_ro_ctx
        )
        assert result.ok is True, result.error

    scope_w_ctx = ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=Path("/tmp"),
        project_root=Path("/tmp"),
        user_home=Path("/tmp"),
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(read_root=Path("/tmp")),
        limits=ProcessLimits(),
        artifact_root=Path("/tmp/artifacts"),
        clock=FakeClock(),
    )
    result = runtime.execute(
        "agent.spawn", {"agent": "explore", "objective": "find entry"}, scope_w_ctx
    )
    assert result.ok is True
    assert result.data["agent_id"].startswith("agt_")


# ---------------------------------------------------------------------------
# Subagent runner isolation (scoped tools + read-only enforcement)
# ---------------------------------------------------------------------------


def test_complete_subagent_report_reaches_coordinator(monkeypatch, git_repo):
    import json

    from rinari.agents.orchestrator import AgentOrchestrator
    from rinari.agents.tools import _result_dict

    report = ("Repository findings: 日本語 and evidence.\n" * 600) + "FINAL FINDING"
    result = _run_subagent(
        monkeypatch,
        git_repo,
        AgentDefinition("explore", "", ""),
        _AnswerModel(None, {}, report),
    )
    assert result.summary == report
    assert _result_dict(result)["summary"] == report

    class CompletedRunner:
        def run(self, spec):
            return result

    orchestrator = AgentOrchestrator(CompletedRunner())
    orchestrator.spawn("explore", "Map the repository")
    delivered = orchestrator.collect_for_final(CancellationToken())
    assert json.loads(delivered)[0]["summary"] == report


def _model_types():
    from rinari.models.types import (
        ModelResponse,
        ProviderCapabilities,
        StopReason,
        ToolCall,
        Usage,
    )

    return ModelResponse, ProviderCapabilities, StopReason, ToolCall, Usage


class _AnswerModel:
    """Scripted provider: one tool call, then an answer."""

    def __init__(self, tool_name: str | None, tool_args: dict, answer: str):
        self._tool_name = tool_name
        self._tool_args = tool_args
        self._answer = answer
        self._first = True
        self.calls = 0
        self._types = _model_types()

    def capabilities(self):
        return self._types[1](streaming=False, tool_calls=True, structured_output=False)

    def invoke(self, request):
        ModelResponse, _c, StopReason, ToolCall, _u = self._types
        self.calls += 1
        if self._first and self._tool_name is not None:
            self._first = False
            return ModelResponse(
                content="",
                stop_reason=StopReason.TOOL_CALLS,
                tool_calls=(ToolCall(id="tc1", name=self._tool_name, arguments=self._tool_args),),
            )
        return ModelResponse(content=self._answer, stop_reason=StopReason.END_TURN)


def _run_subagent(monkeypatch, git_repo: Path, definition: AgentDefinition, model, **config_extra):
    """Run one subagent end-to-end through the production runner wiring."""
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox

    clock = FakeClock(start=1_700_000_000.0, step=0.05)

    def sandbox_factory(profile, cwd, write_roots):
        return FilesystemSandbox(read_root=git_repo, write_roots=tuple(write_roots))

    config = SubagentRuntimeConfig(
        caller=model,
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=sandbox_factory,
        parent_session_ctx=_ParentCtx(git_repo, clock),
        worktrees=None,
        **config_extra,
    )
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="agt_test",
        definition=definition,
        objective=definition.objective,
        project_root=git_repo,
        session_id="parent",
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    return runner.run(spec)


def _ParentCtx(root: Path, clock):
    from rinari.policy.engine import PermissionProfile
    from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
    from rinari.tools.definition import ToolContext
    from rinari.tools.native.process import ProcessRegistry

    return ToolContext(
        session_id="parent",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=root,
        clock=clock,
        artifact_root=root / "artifacts",
        cancellation=CancellationToken(),
        processes=ProcessRegistry(),
        profile=PermissionProfile.WORKSPACE,
        limits=ProcessLimits(),
        sandbox=FilesystemSandbox(root, (root,)),
    )


def test_a_subagent_neither_sets_nor_clears_its_parents_blocker(tmp_path):
    """A child's verify.evaluate set or withdrew the parent turn's blocker: a
    verifier that previewed the gate without one turned BLOCKED into DONE
    (2026-12 review). A child's writes are still the turn's writes."""
    from dataclasses import replace

    from rinari.agents.definition import BUILTIN_AGENTS
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.tools.definition import TurnState, work_path
    from rinari.tools.native.verify import verify_evaluate
    from rinari.tools.runtime import _note_work
    from rinari.verify.gate import GateDecision

    class Validation:
        def has_test_suite(self, root):
            return False

        def evaluate(self, root, **kwargs):
            return GateDecision(outcome="DONE")

    state = TurnState()
    parent = replace(_ParentCtx(tmp_path, FakeClock()), turn_state=state, validation=Validation())
    runner = make_subagent_runner(
        SubagentRuntimeConfig(None, None, CancellationToken(), PolicyEngine(), None, parent)
    )
    spec = SubagentRunSpec(
        agent_id="agt_001",
        definition=BUILTIN_AGENTS["verifier"],
        objective="verify",
        project_root=tmp_path,
        session_id="parent",
    )
    child = runner._build_tool_ctx(spec)
    try:
        verify_evaluate({"blocked_reason": "the payment key is missing"}, parent)
        verify_evaluate({}, child)  # the verifier previews the gate
        assert state.blocked == "the payment key is missing"
        verify_evaluate({"blocked_reason": "the child cannot reach the server"}, child)
        assert state.blocked == "the payment key is missing"
        assert child.turn_state.blocked == "the child cannot reach the server"
        verify_evaluate({}, parent)  # the parent withdraws its own
        assert state.blocked is None and child.turn_state.blocked is not None
        # What a child writes is the turn's; the page its browser loads is its own.
        _note_work("fs.write", {"path": "app.js", "content": "x"}, child)
        assert work_path("app.js", child.cwd) in state.written
        _note_work("browser.open", {"url": "http://localhost:5173/"}, child)
        assert child.turn_state.page and state.page is None
        assert child.turn_state.looked_since_last_write(work_path(str(tmp_path), None))
        # A child of the child sees the same turn.
        assert child.turn_state.for_agent().written is state.written
    finally:
        child.browser.close()


class _NoopAssembler:
    def build(self, context):
        from rinari.prompts.assembler import PromptBundle

        history = tuple(context.history)
        return PromptBundle(system_prompt="system", history=history)


def test_subagent_run_attaches_parent_ledger(tmp_path, monkeypatch, git_repo):
    """End-to-end: a subagent run forwards model/tool spend to the parent."""
    from rinari.agents.definition import BUILTIN_AGENTS
    from rinari.agents.orchestrator import SubagentRunSpec
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox
    from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits
    from rinari.runtime.cancellation import CancellationToken

    clock = FakeClock(start=1_700_000_000.0, step=0.05)

    def sandbox_factory(profile, cwd, write_roots):
        return FilesystemSandbox(read_root=git_repo, write_roots=tuple(write_roots))

    config = SubagentRuntimeConfig(
        caller=_AnswerModel("fs.read", {"path": str(git_repo / "app.py")}, "read it"),
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=sandbox_factory,
        parent_session_ctx=_ParentCtx(git_repo, clock),
        worktrees=None,
    )
    parent = BudgetMeter(TurnBudgetLimits(), clock)
    spec = SubagentRunSpec(
        agent_id="agt_ledger",
        definition=BUILTIN_AGENTS["reviewer"],
        objective=BUILTIN_AGENTS["reviewer"].objective,
        project_root=git_repo,
        session_id="parent",
        parent_budget=parent,
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    result = make_subagent_runner(config).run(spec)
    assert result.status == "completed"
    assert parent.subagent_calls == 1
    assert parent.model_calls >= 1
    assert parent.tool_calls == 1


def test_read_only_subagent_denied_write(tmp_path, monkeypatch, git_repo):
    from dataclasses import replace

    from rinari.agents.definition import BUILTIN_AGENTS

    reviewer = replace(BUILTIN_AGENTS["reviewer"], profile="read-only", tool_allowlist=("fs.read",))
    # Allowlist isolation: write tools simply do not exist in its registry.
    assert reviewer.allows("fs.read") is True
    assert reviewer.allows("fs.write") is False
    assert reviewer.allows("fs.patch") is False

    model = _AnswerModel(
        "fs.write", {"path": str(git_repo / "evil.py"), "content": "x"}, "I tried."
    )
    result = _run_subagent(monkeypatch, git_repo, reviewer, model)
    assert result.status == "completed"  # the turn finished; the write never ran
    assert model.calls >= 2  # the loop continued after the tool error
    assert not (git_repo / "evil.py").exists()


def test_subagent_budget_limits_model_calls(tmp_path, monkeypatch, git_repo):
    from rinari.agents.definition import BUILTIN_AGENTS

    infinite = BUILTIN_AGENTS["explore"]
    budgeted = AgentDefinition(
        name="explore",
        description="",
        objective=infinite.objective,
        tool_allowlist=infinite.tool_allowlist,
        profile="read-only",
        budget=AgentBudget(max_model_calls=3, max_tool_calls=9),
    )

    class _LoopModel(_AnswerModel):
        def __init__(self, root: Path):
            super().__init__(None, {}, "")
            self._root = root

        def invoke(self, request):
            # Keep returning a tool call forever; the budget must stop the loop.
            ModelResponse, _c, StopReason, ToolCall, _u = self._types
            self.calls += 1
            return ModelResponse(
                content="",
                stop_reason=StopReason.TOOL_CALLS,
                tool_calls=(
                    ToolCall(
                        id="tc1", name="fs.read", arguments={"path": str(self._root / "app.py")}
                    ),
                ),
            )

    result = _run_subagent(monkeypatch, git_repo, budgeted, _LoopModel(git_repo))
    assert result.status == "budget"


def test_cancelled_subagent_reports_cancelled(tmp_path, monkeypatch, git_repo):
    from rinari.agents.definition import BUILTIN_AGENTS
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox

    # Big budget so cancellation, not the budget, is what stops the loop.
    definition = AgentDefinition(
        name="explore",
        description="",
        objective=BUILTIN_AGENTS["explore"].objective,
        tool_allowlist=BUILTIN_AGENTS["explore"].tool_allowlist,
        profile="read-only",
        budget=AgentBudget(max_model_calls=400, max_tool_calls=900),
    )

    class _LoopModel(_AnswerModel):
        def __init__(self, root: Path):
            super().__init__(None, {}, "")
            self._root = root

        def invoke(self, request):
            ModelResponse, _c, StopReason, ToolCall, _u = self._types
            self.calls += 1
            time.sleep(0.01)
            return ModelResponse(
                content="",
                stop_reason=StopReason.TOOL_CALLS,
                tool_calls=(
                    ToolCall(
                        id="tc1", name="fs.read", arguments={"path": str(self._root / "app.py")}
                    ),
                ),
            )

    clock = FakeClock(start=1_700_000_000.0, step=0.01)
    config = SubagentRuntimeConfig(
        caller=_LoopModel(git_repo),
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=lambda p, c, w: FilesystemSandbox(read_root=git_repo),
        parent_session_ctx=_ParentCtx(git_repo, clock),
    )
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="agt_c",
        definition=definition,
        objective="stall",
        project_root=git_repo,
        session_id="p",
    )
    result_box: dict = {}
    thread = threading.Thread(
        target=lambda: result_box.update(result=runner.run(spec)), daemon=True
    )
    thread.start()
    # The loop boundary throws once the token flips; the next fs.read check wins.
    while not spec.token.cancelled and config.caller.calls < 3:
        time.sleep(0.01)
    spec.token.cancel()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert result_box["result"].status == "cancelled"


# ---------------------------------------------------------------------------
# CLI wiring: build_agent_session registers agent.* end to end
# ---------------------------------------------------------------------------


def test_the_turn_reason_for_no_direct_use_reaches_its_tools_and_children(
    app_ctx, git_repo, monkeypatch
) -> None:
    """2026-12 tool review, 2: environment.use says why it is not offered; a
    sub-agent is told it never uses another computer directly."""
    from types import SimpleNamespace

    import rinari.agents.runtime as agents_runtime
    from rinari.application.provider_service import AddProviderInput
    from rinari.application.services import build_services
    from rinari.cli.agent_runtime import build_agent_session

    user_home = git_repo.parent / "home"
    user_home.mkdir()
    services = build_services(app_ctx, user_home=user_home)
    services.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    services.models.add("fake", "fake-model-1", "fake-one")
    services.providers.use("fake")
    record = services.sessions.start(git_repo).session
    configs: list = []
    real_runner = agents_runtime.make_subagent_runner
    monkeypatch.setattr(
        agents_runtime,
        "make_subagent_runner",
        lambda config: configs.append(config) or real_runner(config),
    )
    caller = SimpleNamespace(capabilities=lambda: None)
    session = build_agent_session(
        services,
        record,
        interactive=False,
        user_home=user_home,
        model_caller=caller,
        direct_refusal="not_presence",
    )
    try:
        assert session.context.tool_ctx.direct_refusal == "not_presence"
        assert configs and configs[0].parent_session_ctx.direct_refusal == "subagent"
        assert configs[0].parent_session_ctx.direct_host is None
    finally:
        session.end()


def test_cli_session_wires_agent_tools_end_to_end(app_ctx, git_repo, monkeypatch) -> None:
    """A PROJECT session exposes agent.* tools; spawn/wait/synthesize flow
    through the real ToolRuntime, PolicyEngine, and AgentOrchestrator.

    The subagent *runner* is scripted (interleaving two live loops against one
    scripted caller would be nondeterministic); the scoped-loop path itself is
    covered in the tests above.
    """
    from dataclasses import dataclass, field

    from rinari.application.provider_service import AddProviderInput
    from rinari.application.services import build_services
    from rinari.cli import agent_runtime
    from rinari.cli.agent_runtime import build_agent_session, run_turn
    from rinari.models.types import (
        ModelRequest,
        ModelResponse,
        ProviderCapabilities,
        StopReason,
        ToolCall,
    )

    user_home = git_repo.parent / "home"
    user_home.mkdir()
    s = build_services(app_ctx, user_home=user_home)
    s.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    s.models.add("fake", "fake-model-1", "fake-one")
    s.providers.use("fake")

    record = s.sessions.start(git_repo).session
    assert record.kind == "PROJECT"

    @dataclass
    class _MainModel:
        scripted: list[ModelResponse]
        requests: list[ModelRequest] = field(default_factory=list)

        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request: ModelRequest) -> ModelResponse:
            self.requests.append(request)
            return self.scripted.pop(0)

    main = _MainModel(
        scripted=[
            ModelResponse(
                content="Voy a ello.",
                stop_reason=StopReason.TOOL_CALLS,
                tool_calls=(
                    ToolCall(
                        id="t1",
                        name="agent.spawn",
                        arguments={"agent": "implementer", "objective": "add a util"},
                    ),
                ),
            ),
            ModelResponse(
                content="",
                stop_reason=StopReason.TOOL_CALLS,
                tool_calls=(
                    ToolCall(
                        id="t2",
                        name="agent.wait",
                        arguments={"agent_id": "agt_001", "timeout_s": 60},
                    ),
                ),
            ),
            ModelResponse(
                content="done with help",
                stop_reason=StopReason.END_TURN,
            ),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: main)

    subagent_specs: list[SubagentRunSpec] = []

    class _ScriptedSubRunner:
        def run(self, spec: SubagentRunSpec) -> AgentResult:
            subagent_specs.append(spec)
            return AgentResult(
                agent=spec.definition.name,
                objective=spec.objective,
                status="completed",
                summary="sub done",
                validation={"tests": "passed"},
            )

    import rinari.agents.runtime as agents_runtime

    monkeypatch.setattr(agents_runtime, "make_subagent_runner", lambda config: _ScriptedSubRunner())

    session = build_agent_session(s, record, interactive=False, user_home=user_home)
    try:
        assert session.orchestrator is not None
        # Its browser's profiles go in Rinari's home, not under the person's
        # folder: that is where deleting the conversation looks for them.
        assert session.context.tool_ctx.browser.profile_dir.is_relative_to(s.ctx.home)
        result = run_turn(session, "fix the util")
        assert result.kind == "answer"
        assert result.content == "done with help"
    finally:
        session.end()

    assert len(subagent_specs) == 1
    spec = subagent_specs[0]
    assert spec.agent_id == "agt_001"
    assert spec.definition.name == "implementer"
    # spec carries the parent session id; the runner scopes the subagent to
    # f"{spec.session_id}-{spec.agent_id}" in its own ToolContext.
    assert spec.session_id == record.id
    assert spec.token is not None

    events = [e.type for e in s.ctx.event_repo.list(record.id)]
    assert "SubagentStart" in events
    assert "SubagentStop" in events

    # The model saw the structured tool results (spawn + wait).
    last_messages = main.requests[-1].messages
    tool_texts = [m.content for m in last_messages if getattr(m, "role", "") == "tool"]
    assert any("agt_001" in t for t in tool_texts)
    assert any("sub done" in t for t in tool_texts)


class _CapturingModel:
    """Scripted caller that records the requests it receives."""

    def __init__(self) -> None:
        from rinari.models.types import ProviderCapabilities

        self.requests: list = []
        self._capabilities = ProviderCapabilities(
            streaming=False, tool_calls=True, structured_output=True
        )

    def capabilities(self):
        return self._capabilities

    def invoke(self, request):
        from rinari.models.types import ModelResponse, StopReason

        self.requests.append(request)
        return ModelResponse(content="done", stop_reason=StopReason.END_TURN)


def _run_effort_subagent(monkeypatch, git_repo, effort_for):
    from rinari.agents.orchestrator import SubagentRunSpec
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox
    from rinari.runtime.cancellation import CancellationToken
    from rinari.shared.clock import FakeClock

    clock = FakeClock(start=1_700_000_000.0, step=0.05)

    def sandbox_factory(profile, cwd, write_roots):
        return FilesystemSandbox(read_root=git_repo, write_roots=tuple(write_roots))

    model = _CapturingModel()
    config = SubagentRuntimeConfig(
        caller=model,
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=sandbox_factory,
        parent_session_ctx=_ParentCtx(git_repo, clock),
        worktrees=None,
        effort_for=effort_for,
    )
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="agt_effort",
        definition=BUILTIN_AGENTS["explore"],
        objective="map the repo",
        project_root=git_repo,
        session_id="parent",
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    result = runner.run(spec)
    assert result is not None
    assert model.requests, "subagent made no model calls"
    return model


def test_subagent_effort_reaches_model_request(monkeypatch, git_repo):
    """docs/desktop 03-A: stored effort changes the invocation (observable)."""
    seen: list = []

    def effort_for(name):
        seen.append(name)
        return "high"

    model = _run_effort_subagent(monkeypatch, git_repo, effort_for=effort_for)
    assert seen == ["explore"]
    assert [r.reasoning_effort for r in model.requests] == ["high"] * len(model.requests)


def test_subagent_unset_effort_inherits(monkeypatch, git_repo):
    model = _run_effort_subagent(monkeypatch, git_repo, effort_for=None)
    assert [r.reasoning_effort for r in model.requests] == [None] * len(model.requests)


@pytest.mark.parametrize(
    "parent_profile,restriction,expected",
    [
        ("full-access", "inherit", "full-access"),
        ("workspace", "inherit", "workspace"),
        ("read-only", "workspace", "read-only"),
        ("full-access", "read-only", "read-only"),
    ],
)
def test_child_inherits_permission_ceiling(tmp_path, parent_profile, restriction, expected):
    from dataclasses import replace

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PermissionProfile, PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox

    parent = replace(
        _ParentCtx(tmp_path, FakeClock()),
        profile=PermissionProfile(parent_profile),
        sandbox=FilesystemSandbox(
            tmp_path, (tmp_path,), unrestricted=parent_profile == "full-access"
        ),
    )
    config = SubagentRuntimeConfig(None, None, CancellationToken(), PolicyEngine(), None, parent)
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("custom", "", "", profile=restriction),
        objective="inspect",
        project_root=tmp_path,
        session_id="parent",
    )
    ctx = runner._build_tool_ctx(spec)
    assert ctx.profile.value == expected
    assert ctx.sandbox.unrestricted == (expected == "full-access")
    assert ctx.network is parent.network
    assert ctx.processes is not parent.processes
    if expected == "read-only":
        assert ctx.sandbox.write_roots == ()
    ctx.browser.close()


def test_narrower_child_of_full_access_can_write_in_the_project(tmp_path):
    # A full-access parent names no write roots; a workspace child used to
    # inherit that empty tuple and could not write even inside the project.
    from dataclasses import replace

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PermissionProfile, PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox, SandboxViolationError

    project = tmp_path / "proj"
    project.mkdir()
    parent = replace(
        _ParentCtx(project, FakeClock()),
        user_home=tmp_path,
        profile=PermissionProfile.FULL_ACCESS,
        sandbox=FilesystemSandbox(read_root=None, unrestricted=True),
    )
    config = SubagentRuntimeConfig(None, None, CancellationToken(), PolicyEngine(), None, parent)
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("custom", "", "", profile="workspace"),
        objective="edit",
        project_root=project,
        session_id="parent",
    )
    ctx = runner._build_tool_ctx(spec)
    assert ctx.profile is PermissionProfile.WORKSPACE
    assert ctx.sandbox.unrestricted is False
    assert ctx.sandbox.write_roots == (project.resolve(),)
    ctx.sandbox.assert_writable((project / "src" / "a.py").resolve())
    with pytest.raises(SandboxViolationError):
        ctx.sandbox.assert_writable((tmp_path / "outside.txt").resolve())
    ctx.browser.close()


def test_child_uses_parent_ssh_catalog_and_session_grants(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.application.ssh_targets import TargetStore
    from rinari.policy.approvals import ApprovalEngine, ApprovalRequest
    from rinari.policy.engine import PolicyEngine
    from rinari.tools.native.finish import finish_tools
    from rinari.tools.native.ssh import ssh_tools
    from rinari.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register_all(ssh_tools(TargetStore(tmp_path)))
    registry.register_all(finish_tools())
    prompts = []
    approvals = ApprovalEngine(prompt=lambda request: prompts.append(request) or "s")
    runtime = SimpleNamespace(registry=registry, approvals=approvals)
    config = SubagentRuntimeConfig(
        None,
        None,
        CancellationToken(),
        PolicyEngine(),
        None,
        _ParentCtx(tmp_path, FakeClock()),
        parent_runtime=lambda: runtime,
    )
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("custom", "", ""),
        objective="inspect",
        project_root=tmp_path,
        session_id="parent",
    )
    child_registry = runner._build_registry(spec)
    assert "ssh.inspect" in child_registry.names()
    assert "capability.search" in child_registry.names()
    restricted = replace(spec, definition=replace(spec.definition, tool_allowlist=("ssh.status",)))
    assert "ssh.inspect" not in runner._build_registry(restricted).names()
    # Handing the answer in is not a capability an allowlist withholds (0.4.6).
    assert "turn.finish" in child_registry.names()
    assert "turn.finish" in runner._build_registry(restricted).names()
    request = ApprovalRequest("network", "SSH inspect", target="homebox", session_id="child")
    assert runner._approvals(spec).check(request).granted
    assert runner._approvals(spec).check(request).granted
    assert len(prompts) == 1
    assert prompts[0].session_id == "parent"
    assert "custom" in prompts[0].description
    spec.token.cancel()
    assert prompts[0].cancellation.cancelled


def test_a_child_asking_for_what_it_was_not_given_hears_why(tmp_path):
    """2026-12 tool review, A6: «unknown tool» for a tool the parent has."""
    from dataclasses import replace
    from types import SimpleNamespace

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.models.types import ToolCall
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.tools.door import unwrap
    from rinari.tools.native import all_native_tools
    from rinari.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    runtime = SimpleNamespace(registry=registry, approvals=ApprovalEngine(prompt=None))
    config = SubagentRuntimeConfig(
        None,
        None,
        CancellationToken(),
        PolicyEngine(),
        None,
        _ParentCtx(tmp_path, FakeClock()),
        parent_runtime=lambda: runtime,
    )
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("reader", "", "", tool_allowlist=("fs.read",)),
        objective="read",
        project_root=tmp_path,
        session_id="parent",
    )
    child = make_subagent_runner(config)._build_registry(spec)
    assert "fs.write" not in child.names()
    _real, error = unwrap(ToolCall("1", "tool.call", {"name": "fs.write", "arguments": {}}), child)
    assert error is not None and "Unknown tool" not in error.error.message
    assert "This agent (reader) was not given it" in error.error.message
    _real, error = unwrap(
        ToolCall("2", "tool.call", {"name": "checklist.update", "arguments": {}}), child
    )
    assert "A sub-agent does not get it" in error.error.message
    unrestricted = replace(spec, definition=AgentDefinition("all", "", ""))
    assert "fs.write" in make_subagent_runner(config)._build_registry(unrestricted).names()


def test_child_activity_contains_output_without_parent_model_collision(git_repo, monkeypatch):
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine

    emitted = []
    config = SubagentRuntimeConfig(
        _AnswerModel("fs.read", {"path": str(git_repo / "app.py")}, "child result"),
        None,
        CancellationToken(),
        PolicyEngine(),
        None,
        _ParentCtx(git_repo, FakeClock()),
        activity_sink=lambda name, payload: emitted.append((name, payload)),
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("custom", "", ""),
        objective="inspect",
        project_root=git_repo,
        session_id="parent",
    )
    result = make_subagent_runner(config).run(spec)
    assert result.status == "completed"
    assert emitted and all(name == "agent.activity" for name, _ in emitted)
    assert all(payload["agent_id"] == "a" for _, payload in emitted)
    assert any(payload["child_event"] == "tool.completed" for _, payload in emitted)
    assert any(payload.get("content") == "child result" for _, payload in emitted)


class _WriteThenLoopModel(_AnswerModel):
    """Writes one file, then keeps working until something stops it."""

    def __init__(self, root: Path):
        super().__init__(None, {}, "")
        self._root = root

    def invoke(self, request):
        ModelResponse, _c, StopReason, ToolCall, _u = self._types
        self.calls += 1
        if self.calls == 1:
            call = ToolCall(
                id="w1",
                name="fs.write",
                arguments={"path": str(self._root / "generate.ps1"), "content": "param()"},
            )
            return ModelResponse(
                content="Writing the helper.", stop_reason=StopReason.TOOL_CALLS, tool_calls=(call,)
            )
        # A different range each time: repeating one call would be a loop.
        call = ToolCall(
            id=f"r{self.calls}",
            name="fs.read_lines",
            arguments={"path": str(self._root / "app.py"), "start": 1, "end": self.calls},
        )
        return ModelResponse(content="", stop_reason=StopReason.TOOL_CALLS, tool_calls=(call,))


def test_builtin_subagent_inherits_the_parent_ceiling_for_its_own_calls(monkeypatch, git_repo):
    """No ceiling of its own: the child gets the parent's, counted on its own calls.

    A user's turn stopped at "model-call limit reached" while its subagents
    worked: their calls used up the coordinator's emergency ceiling.
    """
    from rinari.agents.definition import BUILTIN_AGENTS
    from rinari.agents.orchestrator import SubagentRunSpec
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox
    from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits

    assert BUILTIN_AGENTS["implementer"].budget.max_model_calls is None
    clock = FakeClock(start=1_700_000_000.0, step=0.05)
    model = _WriteThenLoopModel(git_repo)
    config = SubagentRuntimeConfig(
        caller=model,
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=lambda p, c, w: FilesystemSandbox(read_root=git_repo, write_roots=tuple(w)),
        parent_session_ctx=_ParentCtx(git_repo, clock),
        worktrees=None,
    )
    parent = BudgetMeter(TurnBudgetLimits(max_model_calls=20), clock)
    parent.model_calls = 5  # spend reported by earlier work
    spec = SubagentRunSpec(
        agent_id="agt_shared",
        definition=BUILTIN_AGENTS["explore"],
        objective="look around",
        project_root=git_repo,
        session_id="parent",
        parent_budget=parent,
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    result = make_subagent_runner(config).run(spec)
    assert result.status == "budget"
    assert model.calls == 20  # its own 20, not what the coordinator left
    assert parent.model_calls == 25  # the ledger still shows the total
    assert parent.own_model_calls == 0
    assert parent.first_exhausted() is None  # the coordinator can go on


def test_stopped_subagent_reports_how_far_it_got(monkeypatch, git_repo):
    """ses_01M3GPXSP…: the coordinator got an empty result after real work."""
    from dataclasses import replace

    from rinari.agents.definition import BUILTIN_AGENTS

    explore = replace(BUILTIN_AGENTS["explore"], budget=AgentBudget(max_model_calls=3))
    result = _run_subagent(monkeypatch, git_repo, explore, _WriteThenLoopModel(git_repo))
    assert result.status == "budget"
    assert "Stopped: turn budget exhausted" in result.summary
    assert "Stopped before finishing (budget); 2 tool calls ran." in result.summary
    assert "Last progress: Writing the helper." in result.summary


def test_child_progress_collects_files_it_wrote():
    import json

    from rinari.agents.runtime import _ChildProgress

    progress = _ChildProgress()
    written = {"ok": True, "tool": "fs.write", "data": {"path": "C:/w/scripts/generate.ps1"}}
    patched = {"ok": True, "tool": "fs.patch", "data": {"files": [{"path": "C:/w/a.py"}]}}
    refused = {"ok": False, "tool": "fs.write", "error": {"code": "DENIED"}}
    for tool, observation in (("fs.write", written), ("fs.patch", patched), ("fs.write", refused)):
        progress.note(
            "tool.completed", {"tool": tool, "ok": True, "observation": json.dumps(observation)}
        )
    progress.note("tool.failed", {"tool": "fs.write", "ok": False, "observation": "{}"})
    assert progress.files == ["C:/w/scripts/generate.ps1", "C:/w/a.py"]
    assert "Files written: C:/w/scripts/generate.ps1, C:/w/a.py" in progress.summary("cancelled")


def test_subagent_measurements_carry_the_model_they_called(monkeypatch, git_repo):
    from rinari.agents.definition import BUILTIN_AGENTS

    class _MeasuredModel(_AnswerModel):
        model_id = "mdl_child"

        def invoke(self, request):
            ModelResponse, _c, StopReason, _t, Usage = self._types
            self.calls += 1
            return ModelResponse(
                content="done",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=5493, output_tokens=30),
            )

    model = _MeasuredModel(None, {}, "done")
    invoked = []

    def sink(session_id, event, payload):
        if event == "ModelInvoked":
            invoked.append((session_id, payload))

    _run_subagent(monkeypatch, git_repo, BUILTIN_AGENTS["explore"], model, event_sink=sink)
    assert invoked
    assert invoked[0][0] == "parent-agt_test"
    assert invoked[0][1]["context_anchor"]["model"] == "mdl_child"


# -- follow-ups to subagents (usage report 2026-10-08) ------------------------


def test_a_message_to_a_finished_agent_runs_it_again_on_the_follow_up():
    """A user saw "agent agt_012 is completed": the coordinator thought it still ran."""
    runner = FakeRunner()
    orch = _orchestrator(runner)
    agent_id = orch.spawn("explore", "map the auth module")
    first = orch.wait(agent_id)
    assert first.summary == "done: map the auth module"
    assert orch.deliver(agent_id, "now list its tests") == "resumed"
    second = orch.wait(agent_id)
    follow_up = runner.seen[-1].objective
    assert "map the auth module" in follow_up
    assert "done: map the auth module" in follow_up
    assert follow_up.endswith("now list its tests")
    assert second.summary.startswith("done: ")
    assert orch.result(agent_id) is second
    events = [event for event, _ in orch.events]
    assert events.count("SubagentStart") == 2 and events.count("SubagentStop") == 2


def test_a_slow_hook_delays_its_run_and_nobody_else():
    told: list[tuple[str, str]] = []
    release = {"SubagentStart": threading.Event(), "SubagentStop": threading.Event()}

    def hook(event, payload):
        told.append((event, "begins"))
        assert release[event].wait(10)
        told.append((event, "ends"))

    runner = FakeRunner()
    orch = _orchestrator(runner, hook_sink=hook)
    # Whoever starts it goes on, and the run waits for its hook.
    agent_id = orch.spawn("explore", "map the auth module")
    time.sleep(0.2)
    assert runner.seen == []
    release["SubagentStart"].set()
    # Its result is there while the hook for its end runs.
    assert orch.wait(agent_id, timeout_s=10).summary == "done: map the auth module"
    assert orch.synthesize([agent_id])["all_ok"] is True
    assert ("SubagentStop", "ends") not in told
    # The hooks of an agent that goes on come in the order of its runs.
    assert orch.deliver(agent_id, "now list its tests") == "resumed"
    time.sleep(0.2)
    release["SubagentStop"].set()
    orch.wait(agent_id, timeout_s=10)
    orch.let_hooks_end()
    one_run = [
        (event, moment)
        for event in ("SubagentStart", "SubagentStop")
        for moment in ("begins", "ends")
    ]
    assert told == one_run * 2


def test_a_hook_that_fails_does_not_touch_the_run():
    def hook(event, payload):
        raise RuntimeError("a hook of the owner")

    orch = _orchestrator(hook_sink=hook)
    assert orch.wait(orch.spawn("explore", "map it"), timeout_s=10).ok


def test_a_message_to_a_running_agent_is_queued_for_its_next_step():
    started, release = threading.Event(), threading.Event()

    class SlowRunner(FakeRunner):
        def run(self, spec):
            started.set()
            release.wait(5)
            return super().run(spec)

    orch = _orchestrator(SlowRunner())
    agent_id = orch.spawn("explore", "task")
    assert started.wait(5)
    assert orch.deliver(agent_id, "also check README") == "queued"
    assert orch.message(agent_id, "and the docs") is True
    release.set()
    orch.wait(agent_id)


def test_an_instruction_left_unread_when_the_run_ends_starts_a_follow_up():
    runner = FakeRunner()
    gate = threading.Event()

    class EndingRunner(FakeRunner):
        def run(self, spec):
            result = runner.run(spec)
            gate.wait(5)  # the agent already answered; the message lands now
            return result

    orch = _orchestrator(EndingRunner())
    agent_id = orch.spawn("explore", "task")
    time.sleep(0.05)
    assert orch.deliver(agent_id, "one more thing") == "queued"
    gate.set()
    deadline = time.monotonic() + 5
    while len(runner.seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(runner.seen) == 2
    assert runner.seen[-1].objective.endswith("one more thing")
    orch.wait(agent_id)


def test_the_coordinator_hears_once_when_an_agent_finishes():
    orch = _orchestrator()
    first = orch.spawn("explore", "a")
    second = orch.spawn("explore", "b")
    orch.wait(first)
    orch.wait(second)
    orch.note_result_delivered(second)
    notices = orch.completion_notices()
    assert len(notices) == 1 and first in notices[0] and "completed" in notices[0]
    assert orch.completion_notices() == []
    orch.deliver(first, "again")
    orch.wait(first)
    assert len(orch.completion_notices()) == 1


def test_coordinator_messages_reach_a_running_subagent_loop():
    from rinari.agents.runtime import _coordinator_messages

    spec = SubagentRunSpec(
        agent_id="agt_001",
        definition=BUILTIN_AGENTS["explore"],
        objective="task",
    )
    spec.messages.put("check the tests too")
    messages = _coordinator_messages(spec)
    assert [m.role for m in messages] == ["user"]
    assert messages[0].content.endswith("check the tests too")
    assert messages[0].display_content == "check the tests too"
    assert _coordinator_messages(spec) == []


# -- instructions to subagents keep their own id (plan 0.4.0 #25) ---------------


def test_each_instruction_to_a_running_agent_has_its_own_steer_id():
    import queue as _q

    from rinari.agents.orchestrator import CoordinatorMessage
    from rinari.agents.runtime import _coordinator_messages

    started, release = threading.Event(), threading.Event()
    seen: list = []

    class SlowRunner(FakeRunner):
        def run(self, spec):
            started.set()
            release.wait(5)
            seen.extend(_coordinator_messages(spec))
            return super().run(spec)

    orch = _orchestrator(SlowRunner())
    agent_id = orch.spawn("explore", "task")
    assert started.wait(5)
    orch.deliver(agent_id, "uno", steer_id="call_1")
    orch.deliver(agent_id, "dos")
    orch.deliver(agent_id, "tres")
    release.set()
    orch.wait(agent_id)
    ids = [message.origin["steer_id"] for message in seen]
    assert ids[0] == "call_1"
    assert len(set(ids)) == 3
    assert all(message.origin["source"] == "coordinator" for message in seen)
    assert [message.display_content for message in seen] == ["uno", "dos", "tres"]
    assert isinstance(CoordinatorMessage("x", "y"), CoordinatorMessage)
    assert _q  # imported for symmetry with the runner tests


def test_a_follow_up_to_a_finished_agent_is_shown_as_an_instruction_first():
    orch = _orchestrator(FakeRunner())
    agent_id = orch.spawn("explore", "map the auth module")
    orch.wait(agent_id)
    orch.deliver(agent_id, "now list its tests", steer_id="call_9")
    orch.wait(agent_id)
    names = [event for event, _ in orch.events]
    activity = next(payload for event, payload in orch.events if event == "agent.activity")
    assert names.index("agent.activity") < len(names) - 1 - names[::-1].index("SubagentStart")
    assert activity.pop("nickname")  # every agent has one (#73)
    assert activity == {
        "agent_id": agent_id,
        "agent": "explore",
        "child_event": "steer.applied",
        "steer_id": "call_9",
        "content": "now list its tests",
        "source": "coordinator",
        "follow_up": True,
    }


# -- nicknames (plan 0.4.0 #73) -----------------------------------------------------


def test_subagents_get_distinct_star_nicknames_that_survive_a_follow_up():
    from rinari.agents.nicknames import STAR_NAMES

    orch = _orchestrator(FakeRunner())
    orch.bind_session("ses_a")
    first = orch.spawn("explore", "a")
    second = orch.spawn("explore", "b")
    names = {item["id"]: item["nickname"] for item in orch.list()}
    assert names[first] != names[second]
    assert {names[first], names[second]} <= set(STAR_NAMES)
    orch.wait(first)
    orch.deliver(first, "again")
    orch.wait(first)
    assert {item["id"]: item["nickname"] for item in orch.list()}[first] == names[first]
    started = [payload for event, payload in orch.events if event == "SubagentStart"]
    assert started[0]["nickname"] == names[first]


def test_the_same_conversation_shuffles_the_same_way_and_never_repeats():
    from rinari.agents.nicknames import STAR_NAMES, next_nickname

    assert next_nickname("ses_x", set()) == next_nickname("ses_x", set())
    used: set[str] = set()
    for _ in range(len(STAR_NAMES) + 3):
        used.add(next_nickname("ses_x", used))
    assert len(used) == len(STAR_NAMES) + 3
    assert any(name.endswith(" II") for name in used)


def test_nicknames_of_earlier_turns_stay_taken():
    from rinari.agents.nicknames import next_nickname

    taken = next_nickname("ses_b", set())
    orch = _orchestrator(FakeRunner())
    orch.bind_session("ses_b")
    orch.seed_nicknames([taken, None, ""])
    agent_id = orch.spawn("explore", "a")
    assert {item["id"]: item["nickname"] for item in orch.list()}[agent_id] != taken


def test_a_subagent_works_with_the_parents_environment_instructions_and_compaction(
    git_repo,
):
    """Audit 2026-11, D2: a child had no shell, date, cwd or RINARI.md, and no
    compaction, so it used the wrong syntax on Windows, ignored the project's
    conventions and died when its context filled up."""
    from pathlib import Path as _Path

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.cli.agent_runtime import subagent_constitution
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox
    from rinari.prompts.assembler import AssemblerContext, ProjectInstruction

    seen = []

    class Recording(_AnswerModel):
        def invoke(self, request):
            seen.append(request.messages[0].content)
            return super().invoke(request)

    prepared = []

    def prepare_context(ctx, request, *_rest):
        prepared.append(ctx.session_id)
        return request

    parent = AssemblerContext(
        environment={
            "cwd": "/somewhere/else",
            "today": "2026-12-17 (Thursday)",
            "shell": "shell.exec `command` runs in cmd.exe",
            "os": "Windows 11",
            "owner_chat": "deliver to the owner's chat",
            "scheduling": "schedule.propose",
        },
        project_instructions=(ProjectInstruction("RINARI.md", "Commit messages in English."),),
    )
    clock = FakeClock(start=1_700_000_000.0, step=0.05)
    constitution = subagent_constitution(
        _Path(__file__)
        .resolve()
        .parents[2]
        .joinpath("src/rinari/assets/constitution.md")
        .read_text(encoding="utf-8")
    )
    config = SubagentRuntimeConfig(
        caller=Recording(None, {}, "Found it."),
        base_registry=None,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=lambda profile, cwd, roots: FilesystemSandbox(
            read_root=git_repo, write_roots=tuple(roots)
        ),
        parent_session_ctx=_ParentCtx(git_repo, clock),
        worktrees=None,
        constitution=constitution,
        prepare_context=prepare_context,
        parent_base=lambda: parent,
    )
    definition = AgentDefinition("explore", "", "Map the repository")
    result = make_subagent_runner(config).run(
        SubagentRunSpec(
            agent_id="agt_env",
            definition=definition,
            objective=definition.objective,
            project_root=git_repo,
            session_id="parent",
        )
    )
    assert result.summary == "Found it."
    system = seen[0]
    assert "cmd.exe" in system and "2026-12-17" in system and "Windows 11" in system
    assert str(git_repo) in system and "/somewhere/else" not in system
    assert "Commit messages in English." in system
    assert "owner's chat" not in system and "schedule.propose" not in system
    assert "## Tool Discipline" in system and "## Yourself" not in system
    assert "User-visible progress" not in system
    assert "Your report goes to the agent that delegated this task" in system
    assert prepared == ["parent-agt_env"]


def test_a_subagent_hears_which_tools_its_guidelines_name_that_it_lacks(tmp_path):
    """The constitution told every subagent to keep follow-ups with
    followup.suggest, which no subagent gets (2026-12 review)."""
    from dataclasses import replace
    from pathlib import Path as _Path

    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.cli.agent_runtime import subagent_constitution
    from rinari.policy.engine import PolicyEngine

    constitution = subagent_constitution(
        _Path(__file__)
        .resolve()
        .parents[2]
        .joinpath("src/rinari/assets/constitution.md")
        .read_text(encoding="utf-8")
    )
    assert "`followup.suggest`" in constitution and "`memory.propose`" in constitution
    config = SubagentRuntimeConfig(
        None,
        None,
        CancellationToken(),
        PolicyEngine(),
        None,
        _ParentCtx(tmp_path, FakeClock()),
        constitution=constitution,
    )
    runner = make_subagent_runner(config)
    spec = SubagentRunSpec(
        agent_id="a",
        definition=AgentDefinition("custom", "", ""),
        objective="inspect",
        project_root=tmp_path,
        session_id="parent",
    )

    def policy(run_spec):
        registry = runner._build_registry(run_spec)
        return runner._assembler_base(run_spec, run_spec.definition, tmp_path, registry)

    wide = policy(spec).runtime_policy
    assert "(followup.suggest)" in wide and "put what they would keep in your report" in wide
    narrow = replace(spec, definition=replace(spec.definition, tool_allowlist=("fs.read",)))
    named = policy(narrow).runtime_policy
    for name in ("followup.suggest", "memory.propose", "capability.search"):
        assert name in named
    assert "fs.read," not in named and "turn.finish" not in named


def test_a_session_that_ends_waits_for_the_end_hooks_of_cancelled_runs(monkeypatch):
    from rinari.agents import orchestrator

    started, release = threading.Event(), threading.Event()
    told: list[str] = []

    class SlowToStop(FakeRunner):
        def run(self, spec):
            started.set()
            release.wait(10)
            return super().run(spec)

    orch = _orchestrator(SlowToStop(), hook_sink=lambda event, _payload: told.append(event))
    agent_id = orch.spawn("explore", "task")
    assert started.wait(5)
    orch.cancel(agent_id, reason="session-end")

    # One that does not stop holds the end only for so long.
    monkeypatch.setattr(orchestrator, "CANCEL_GRACE_S", 0.1, raising=False)
    orch.let_hooks_end()
    assert "SubagentStop" not in told
    monkeypatch.setattr(orchestrator, "CANCEL_GRACE_S", 10.0, raising=False)
    threading.Timer(0.3, release.set).start()
    orch.let_hooks_end()

    assert told == ["SubagentStart", "SubagentStop"]
