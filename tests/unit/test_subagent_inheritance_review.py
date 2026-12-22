"""Adversarial checks for effective subagent permission inheritance."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from rinari.agents.definition import AgentDefinition
from rinari.agents.orchestrator import SubagentRunSpec
from rinari.agents.runtime import SubagentRuntimeConfig, _LinkedToken, make_subagent_runner
from rinari.cli import agent_runtime
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools import definition
from rinari.tools.definition import ToolContext, ToolDefinition, TurnState, work_path
from rinari.tools.native.process import ProcessRegistry
from rinari.tools.registry import ToolRegistry

from . import test_approval_pause as delegates
from .test_engine_turns import _work_chat

services = delegates.services
server = delegates.server


def _tool(name: str) -> ToolDefinition:
    return ToolDefinition(name, name, {"type": "object"})


def _parent_ctx(root, clock) -> ToolContext:
    return ToolContext(
        session_id="parent",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=root,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(root, (root,)),
        limits=ProcessLimits(),
        artifact_root=root / "artifacts",
        clock=clock,
        cancellation=CancellationToken(),
        processes=ProcessRegistry(),
    )


def test_inherited_child_keeps_ceiling_but_loses_owner_channel_context(tmp_path) -> None:
    parent_registry = ToolRegistry()
    for name in (
        "fs.read",
        "memory.remember",
        "channel.send",
        "artifact.import",
        "capability.search",
    ):
        parent_registry.register(_tool(name))
    parent_runtime = SimpleNamespace(registry=parent_registry)
    parent_ctx = replace(
        _parent_ctx(tmp_path, FakeClock()),
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(tmp_path, (tmp_path,)),
        channel_host=object(),
        memory_source={"session_id": "owner", "message_id": "owner-message"},
    )
    runner = make_subagent_runner(
        SubagentRuntimeConfig(
            None,
            None,
            CancellationToken(),
            PolicyEngine(),
            None,
            parent_ctx,
            parent_runtime=lambda: parent_runtime,
        )
    )
    spec = SubagentRunSpec(
        agent_id="child",
        definition=AgentDefinition("custom", "", "", profile="inherit"),
        objective="inspect",
        project_root=tmp_path,
        session_id="parent",
    )

    ctx = runner._build_tool_ctx(spec)
    registry = runner._build_registry(spec)
    assert ctx.profile is PermissionProfile.WORKSPACE
    assert ctx.sandbox.read_root == parent_ctx.sandbox.read_root
    assert ctx.sandbox.write_roots == parent_ctx.sandbox.write_roots
    assert ctx.channel_host is None
    assert ctx.memory_source is None
    assert "fs.read" in registry.names()
    assert "memory.remember" in registry.names()
    assert "channel.send" not in registry.names()
    assert "artifact.import" not in registry.names()
    # Discovery is rebuilt over the restricted child catalog.
    assert "capability.search" in registry.names()
    ctx.browser.close()


def test_explicit_child_read_only_narrows_inherited_workspace(tmp_path) -> None:
    parent_ctx = replace(
        _parent_ctx(tmp_path, FakeClock()),
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(tmp_path, (tmp_path,)),
    )
    runner = make_subagent_runner(
        SubagentRuntimeConfig(
            None,
            ToolRegistry(),
            CancellationToken(),
            PolicyEngine(),
            None,
            parent_ctx,
        )
    )
    spec = SubagentRunSpec(
        agent_id="child",
        definition=AgentDefinition("custom", "", "", profile="read-only"),
        objective="inspect",
        project_root=tmp_path,
        session_id="parent",
    )

    ctx = runner._build_tool_ctx(spec)
    assert ctx.profile is PermissionProfile.READ_ONLY
    assert ctx.sandbox.read_root == parent_ctx.sandbox.read_root
    assert ctx.sandbox.write_roots == ()
    assert ctx.sandbox.unrestricted is False
    ctx.browser.close()


def test_a_child_follows_the_sessions_permissions_but_never_above_its_own(tmp_path) -> None:
    """The owner changes the session's permissions while subagents run (046)."""
    session = {"profile": PermissionProfile.WORKSPACE}

    def current(ctx):
        now = session["profile"]
        if now is ctx.profile:
            return ctx
        sandbox = (
            FilesystemSandbox(None, unrestricted=True)
            if now is PermissionProfile.FULL_ACCESS
            else FilesystemSandbox(
                tmp_path, () if now is PermissionProfile.READ_ONLY else (tmp_path,)
            )
        )
        return replace(ctx, profile=now, sandbox=sandbox)

    parent_ctx = replace(_parent_ctx(tmp_path, FakeClock()), current_permissions=current)
    runner = make_subagent_runner(
        SubagentRuntimeConfig(
            None, ToolRegistry(), CancellationToken(), PolicyEngine(), None, parent_ctx
        )
    )

    def child(profile: str):
        spec = SubagentRunSpec(
            agent_id=f"child-{profile}",
            definition=AgentDefinition("custom", "", "", profile=profile),
            objective="inspect",
            project_root=tmp_path,
            session_id="parent",
        )
        ctx = runner._build_tool_ctx(spec)
        ctx.browser.close()
        return ctx

    inherit, writer, reader = child("inherit"), child("workspace"), child("read-only")
    session["profile"] = PermissionProfile.FULL_ACCESS
    assert inherit.current_permissions(inherit).profile is PermissionProfile.FULL_ACCESS
    assert writer.current_permissions(writer).profile is PermissionProfile.WORKSPACE
    raised_reader = reader.current_permissions(reader)
    assert raised_reader.profile is PermissionProfile.READ_ONLY
    assert raised_reader.sandbox.write_roots == () and not raised_reader.sandbox.unrestricted
    session["profile"] = PermissionProfile.READ_ONLY
    for ctx in (inherit, writer, reader):
        lowered = ctx.current_permissions(ctx)
        assert lowered.profile is PermissionProfile.READ_ONLY
        assert lowered.sandbox.write_roots == ()


def test_a_subagent_counts_for_the_turn_that_really_started_it(
    server, services, tmp_path, monkeypatch
) -> None:
    """The context a session is built with has no turn: a subagent made from it alone
    worked with none, so what it wrote, or read from outside, was nobody's."""
    turns: list[TurnState] = []

    class Kept(TurnState):
        def __init__(self) -> None:
            super().__init__()
            turns.append(self)

    monkeypatch.setattr(definition, "TurnState", Kept)
    sid, work = _work_chat(server, tmp_path, "facts")
    model = delegates._MotherAndChild(
        [
            delegates._delegate(),
            delegates._wait_for_it(),
            delegates._answer(),
            delegates._answer(),
        ],
        [delegates._calls(delegates._write("c1", "of_the_child.txt")), delegates._answer()],
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    delegates._start(server, sid, "delega la nota", "facts-1")
    delegates._until_end(server, sid)
    [turn] = turns
    assert work_path(str(work / "of_the_child.txt"), None) in turn.written


def test_a_subagent_notes_while_the_turn_is_asked(monkeypatch) -> None:
    """They share the turn's state, each from its own thread."""
    from rinari.verify import gate

    turn = TurnState()
    child = turn.for_agent()
    broader = gate.broader_command

    def meanwhile(*args):
        child.note_run(f"ls {len(turn._runs)}", "")
        return broader(*args)

    monkeypatch.setattr(gate, "broader_command", meanwhile)
    turn.note_run("npm test", "")
    turn.note_run("pytest -q", "")
    assert turn.ran_since_last_write("pytest -q")

    class Path(str):
        def __add__(self, other):
            child.note_look("file", f"other {len(turn._looks)}")
            return str(self) + other

    turn.note_look("file", Path("elsewhere"))
    turn.note_look("file", Path("project"))
    assert turn.looked_since_last_write("project")


def test_what_only_the_conversation_waits_for_stays_out_of_its_subagents() -> None:
    turn = TurnState()
    turn.owner_session = "ses"
    turn.owner_wrote.set()
    turn.unanswered = {"tool": "fs.write"}
    agent = turn.for_agent()
    assert agent.unanswered is None  # the turn pauses there; its subagent goes on
    agent.owner_wrote.clear()  # it read an instruction of its own
    assert turn.owner_is_waiting("ses")
    agent.mark_external("a page", "web:example.com")
    assert turn.external_content and turn.origins == {"web:example.com"}


def test_a_cut_says_why_and_the_first_reason_stays() -> None:
    parent, own = CancellationToken(), CancellationToken()
    agent = _LinkedToken(own, parent)
    assert not agent.cancelled and agent.reason == ""
    own.cancel("timeout")
    own.cancel("coordinator")
    assert agent.cancelled and agent.reason == "timeout"
    parent.cancel()  # the owner stopped the turn: that is why now
    assert agent.reason == ""
    own.reset()
    assert own.reason == ""
