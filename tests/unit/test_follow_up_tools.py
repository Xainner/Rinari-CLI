"""Follow-up tools leave the core; the result of their first tool says how to call them.

Tool review 2026-12 (B5): agent.status, agent.result, agent.message, agent.cancel
and agent.synthesize follow agent.spawn; process.logs, process.wait and
process.signal follow process.start; skills.deactivate follows skills.activate.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

from rinari.agents.tools import AgentToolHost, agent_tools
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.tools.catalog import builtin_catalog
from rinari.tools.definition import ToolContext
from rinari.tools.door import door_tool, how_to_call
from rinari.tools.exposure import ToolExposure
from rinari.tools.follow_ups import (
    AFTER_AGENT_SPAWN,
    AFTER_PROCESS_START,
    AFTER_SKILLS_ACTIVATE,
    follow_ups,
)
from rinari.tools.output_contracts import output_schema
from rinari.tools.schema import validate_against


def _registry():
    registry = builtin_catalog()
    registry.register(door_tool())
    return registry


def _decided(registry, activated=()) -> ToolExposure:
    """A conversation's list, decided as at its first request."""
    exposure = ToolExposure()
    if activated:
        exposure.activate(list(activated))
    exposure.for_model(registry)
    return exposure


class _Orchestrator:
    max_concurrent = 3
    max_depth = 1
    max_total = 8

    def __init__(self) -> None:
        self.count = 0

    def spawn(self, agent, objective, **_kwargs):
        self.count += 1
        return f"agt_{self.count:03d}"

    def status(self, agent_id):
        return {"state": "running", "profile": "workspace", "worktree": None}


def _spawn(ctx, orchestrator):
    (spawn,) = [t for t in agent_tools(AgentToolHost(orchestrator)) if t.name == "agent.spawn"]
    return spawn.handler({"agent": "explore", "objective": "map the parser"}, ctx)


def test_the_follow_up_tools_are_outside_a_new_conversations_list():
    registry = _registry()
    exposure = _decided(registry)
    for name in (*AFTER_AGENT_SPAWN, *AFTER_PROCESS_START, *AFTER_SKILLS_ACTIVATE):
        assert not exposure.in_list(name, registry), name
    for name in ("agent.spawn", "agent.wait", "process.start", "process.output", "process.list"):
        assert exposure.in_list(name, registry), name


def test_a_spawned_agent_names_its_follow_ups_with_the_call_capability_search_gives():
    registry = _registry()
    ctx = SimpleNamespace(exposure=_decided(registry))
    result = _spawn(ctx, _Orchestrator())
    assert result.ok
    block = result.data["follow_up_tools"]
    assert [row["name"] for row in block["tools"]] == list(AFTER_AGENT_SPAWN)
    assert "tool.call" in block["note"]
    # The call is already here: no activation round trip first.
    assert "capability.activate is not needed" in block["note"]
    # The very text a search gives for the same tool, so the model can run it as is.
    search = registry.get("capability.search").handler({"query": "agent.message"}, ctx)
    given = next(row for row in search.data["results"] if row["name"] == "agent.message")
    by_name = {row["name"]: row for row in block["tools"]}
    assert by_name["agent.message"] == given["how_to_call"]
    assert by_name["agent.status"] == how_to_call(registry.get("agent.status"))
    assert by_name["agent.status"]["call"] == {
        "tool": "tool.call",
        "arguments": {"name": "agent.status", "arguments": {}},
    }


def test_a_second_spawn_names_them_without_repeating_the_calls():
    registry = _registry()
    ctx = SimpleNamespace(exposure=_decided(registry))
    orchestrator = _Orchestrator()
    _spawn(ctx, orchestrator)
    again = _spawn(ctx, orchestrator).data["follow_up_tools"]
    assert "tools" not in again
    assert all(name in again["note"] for name in AFTER_AGENT_SPAWN)


def test_tools_already_in_the_list_need_no_call():
    registry = _registry()
    ctx = SimpleNamespace(exposure=_decided(registry, activated=AFTER_AGENT_SPAWN))
    assert "follow_up_tools" not in _spawn(ctx, _Orchestrator()).data
    # Without a fixed list every tool is sent to the model: nothing to say either.
    assert follow_ups(SimpleNamespace(exposure=None), AFTER_AGENT_SPAWN) is None


def test_a_new_list_after_a_compaction_gets_the_calls_again():
    registry = _registry()
    exposure = _decided(registry)
    exposure.key = {"model": "m", "compaction": 0}
    ctx = SimpleNamespace(exposure=exposure)
    assert "tools" in follow_ups(ctx, AFTER_PROCESS_START)
    assert "tools" not in follow_ups(ctx, AFTER_PROCESS_START)
    assert exposure.follow({"model": "m", "compaction": 1})
    exposure.for_model(registry)
    assert [row["name"] for row in follow_ups(ctx, AFTER_PROCESS_START)["tools"]] == list(
        AFTER_PROCESS_START
    )


def _process_ctx(tmp_path: Path, exposure) -> ToolContext:
    from rinari.tools.native.process import ProcessRegistry

    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    return ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=tmp_path,
        profile="workspace",
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=30, max_output_bytes=65536),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.01),
        processes=ProcessRegistry(),
        exposure=exposure,
    )


def test_a_started_process_names_logs_wait_and_signal(tmp_path):
    from rinari.tools.native.process import process_start
    from rinari.tools.native.shell import shell_exec

    registry = _registry()
    ctx = _process_ctx(tmp_path, _decided(registry))
    argv = [sys.executable, "-c", "print('ready')"]
    started = process_start({"argv": argv}, ctx)
    try:
        assert started.ok
        names = [row["name"] for row in started.data["follow_up_tools"]["tools"]]
        assert names == list(AFTER_PROCESS_START)
        # shell.exec with background=true is the same start; the calls were given once.
        background = shell_exec({"argv": [*argv, "x"], "background": True}, ctx)
        assert background.ok and "tools" not in background.data["follow_up_tools"]
        assert "process.logs" in background.data["follow_up_tools"]["note"]
        # It must also pass shell.exec's output contract, or the runtime turns
        # the start into a failure and the follow-ups never reach the model
        # (seen in the two-model battery: exit_code is null while it runs).
        assert validate_against(output_schema("shell.exec"), background.data) == []
    finally:
        ctx.processes.stop_all(include_persistent=True)


def test_an_activated_skill_names_deactivate(tmp_path):
    from rinari.skills.tools import SkillToolHost, skill_tools

    manifest = SimpleNamespace(name="release-notes", version="1.0.0", required_tools=())
    service = SimpleNamespace(
        activate=lambda name, sid, project: manifest,
        load=lambda name, project: "1. Read the changelog.",
    )
    (activate,) = [
        t for t in skill_tools(SkillToolHost(service=service)) if t.name == "skills.activate"
    ]
    registry = _registry()
    ctx = SimpleNamespace(session_id="s1", exposure=_decided(registry))
    result = activate.handler({"name": "release-notes"}, ctx)
    assert result.ok
    (row,) = result.data["follow_up_tools"]["tools"]
    assert row == how_to_call(registry.get("skills.deactivate"))


def test_the_moved_tools_still_run_through_the_door():
    """The door resolves any registered tool, in the list or not."""
    from rinari.models.types import ToolCall
    from rinari.tools.door import unwrap

    registry = _registry()
    for name in (*AFTER_AGENT_SPAWN, *AFTER_PROCESS_START, *AFTER_SKILLS_ACTIVATE):
        call = ToolCall("c1", "tool.call", {"name": name, "arguments": {}})
        real, error = unwrap(call, registry)
        assert error is None and real.name == name


def test_a_compacted_list_keeps_no_stale_introductions():
    exposure = ToolExposure(key={"model": "m", "compaction": 0})
    exposure.introduce(["agent.status"])
    exposure.follow({"model": "m", "compaction": 1})
    assert exposure.introduce(["agent.status"]) == ["agent.status"]
