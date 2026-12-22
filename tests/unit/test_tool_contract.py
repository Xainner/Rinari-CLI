"""Etapa C — tool contract enforcement: output schema, output caps, retries, scheduler."""

from __future__ import annotations

import dataclasses

import pytest

from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PolicyEngine, normalize_profile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.shared.redaction import Redactor
from rinari.tools.definition import (
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime
from rinari.tools.scheduler import schedule


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    return tmp_path, root


def _ctx(tmp_path, root):
    return ToolContext(
        session_id="s1",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=tmp_path,
        profile=normalize_profile("workspace"),
        sandbox=FilesystemSandbox(root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=5.0, max_output_bytes=1024 * 1024),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
    )


def _runtime(tools, *, spill=64 * 1024):
    registry = ToolRegistry()
    registry.register_all(tools)
    return ToolRuntime(
        registry,
        PolicyEngine(),
        ApprovalEngine(prompt=lambda req: "n"),
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        redactor=Redactor(),
        spill_threshold_bytes=spill,
    )


def _def(name, handler, **kwargs):
    # Classify as an in-root fs.read so policy ALLOWs; the handler itself is
    # synthetic and ignores arguments.
    kwargs.setdefault(
        "classify", lambda args: ClassifiedAction("fs.read", str(args.get("path") or ""))
    )
    return ToolDefinition(
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=handler,
        **kwargs,
    )


def _args(root) -> dict:
    return {"path": str(root / "x.txt")}


# -- output_schema ---------------------------------------------------------


def test_output_schema_violation_is_validation_failed(project) -> None:
    tmp_path, root = project
    rt = _runtime(
        [
            _def(
                "mcp.thing",
                lambda args, ctx: ToolResult(ok=True, data={"wrong": "shape"}),
                output_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            )
        ]
    )
    result = rt.execute("mcp.thing", _args(root), _ctx(tmp_path, root), tool_call_id="t1")
    assert not result.ok
    assert result.error is not None and result.error.code == ToolErrorCode.VALIDATION_FAILED


def test_output_schema_ok_passes_and_absent_schema_skips(project) -> None:
    tmp_path, root = project
    rt = _runtime(
        [
            _def(
                "mcp.thing",
                lambda args, ctx: ToolResult(ok=True, data={"value": "x"}),
                output_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            ),
            _def("plain.tool", lambda args, ctx: ToolResult(ok=True, data={"anything": 1})),
        ]
    )
    ctx = _ctx(tmp_path, root)
    assert rt.execute("mcp.thing", _args(root), ctx, tool_call_id="t1").ok
    assert rt.execute("plain.tool", _args(root), ctx, tool_call_id="t2").ok


# -- per-tool output caps ---------------------------------------------------


def test_per_tool_output_cap_below_global(project) -> None:
    tmp_path, root = project
    big = "z" * 4000
    rt = _runtime(
        [_def("small.tool", lambda args, ctx: ToolResult(ok=True, data=big), max_output_bytes=100)],
        spill=64 * 1024,
    )
    result = rt.execute("small.tool", _args(root), _ctx(tmp_path, root), tool_call_id="t1")
    assert result.data["delivery_partial"]
    assert any(a.kind == "tool-output" for a in result.artifacts)


# -- idempotent retries ------------------------------------------------------


def test_idempotent_tool_retries_retryable_failure(project) -> None:
    tmp_path, root = project
    attempts = {"n": 0}

    def flaky(args, ctx):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.NETWORK_ERROR, "transient", retryable=True),
            )
        return ToolResult(ok=True, data={"ok": True})

    rt = _runtime([_def("api.flaky", flaky, idempotent=True)])
    result = rt.execute("api.flaky", _args(root), _ctx(tmp_path, root), tool_call_id="t1")
    assert result.ok
    assert attempts["n"] == 2


def test_non_idempotent_tool_never_retries(project) -> None:
    tmp_path, root = project
    attempts = {"n": 0}

    def flaky(args, ctx):
        attempts["n"] += 1
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(ToolErrorCode.NETWORK_ERROR, "transient", retryable=True),
        )

    rt = _runtime(
        [
            _def(
                "api.writer",
                flaky,
                idempotent=False,
                side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            )
        ]
    )
    result = rt.execute("api.writer", _args(root), _ctx(tmp_path, root), tool_call_id="t1")
    assert not result.ok
    assert attempts["n"] == 1


# -- scheduler ----------------------------------------------------------------


def _sched_tool(name, side_effects=SIDE_EFFECT_NONE, **kwargs):
    return ToolDefinition(
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {}},
        side_effects=side_effects,
        handler=lambda args, ctx: ToolResult(ok=True, data={}),
        **kwargs,
    )


def test_reads_share_a_group_writes_are_alone() -> None:
    reg = ToolRegistry()
    reg.register_all(
        [
            _sched_tool("fs.read", concurrency="local-read"),
            _sched_tool("fs.list", concurrency="local-read"),
            _sched_tool("fs.write", side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE, idempotent=False),
        ]
    )
    groups = schedule(["fs.read", "fs.list", "fs.write", "fs.read"], reg)
    assert groups[0] == ["fs.read", "fs.list"]
    assert groups[1] == ["fs.write"]
    assert groups[2] == ["fs.read"]


def test_unknown_tools_run_serially_alone() -> None:
    reg = ToolRegistry()
    reg.register_all([_sched_tool("fs.read")])
    groups = schedule(["fs.read", "nope.missing"], reg)
    assert groups == [["fs.read"], ["nope.missing"]]


@pytest.mark.parametrize(
    "name,effect",
    [
        ("http.request", SIDE_EFFECT_NONE),
        ("browser.click", "remote-reversible"),
        ("browser.type", "remote-reversible"),
        ("browser.evaluate", "remote-reversible"),
    ],
)
def test_ambiguous_operations_are_not_replayed(project, name, effect):
    tmp_path, root = project
    calls = []

    def handler(args, ctx):
        calls.append(args)
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(ToolErrorCode.NETWORK_ERROR, "response lost", retryable=True),
        )

    tool = _def(name, handler, idempotent=True, side_effects=effect)
    rt = _runtime([tool])
    assert not rt.execute(name, _args(root), _ctx(tmp_path, root)).ok
    assert len(calls) == 1


def test_deadline_never_extends_parent(project):
    import time
    from dataclasses import replace

    tmp_path, root = project
    ctx = replace(_ctx(tmp_path, root), deadline_at=time.time() - 1)
    calls = []
    tool = _def("test.deadline", lambda a, c: calls.append(a), timeout_ms=30000)
    rt = _runtime([tool])
    assert rt._deadline_ctx(ctx, tool).deadline_at == ctx.deadline_at
    assert rt.execute(tool.name, _args(root), ctx).error.code == ToolErrorCode.TIMEOUT
    assert not calls


def test_long_observation_remains_valid_json():
    import json

    result = ToolResult(ok=True, data={"text": 'ñ"\\n' * 5000})
    encoded = result.to_model_text("fs.read")
    decoded = json.loads(encoded)
    assert decoded["data"] == result.data


def test_builtin_catalog_covers_session_tools_without_executing_them():
    from rinari.tools.catalog import builtin_catalog

    registry = builtin_catalog()
    assert len(registry.names()) == 153
    assert {
        "artifact.export",
        "schedule.list",
        "schedule.update",
        "schedule.cancel",
        "fs.read_image",
        "fs.read_pdf_pages",
        "ssh.inspect",
        "ssh.run",
        "skills.activate",
        "skills.read",
        "skills.validate_draft",
        "agent.spawn",
        "capability.search",
        "rinari.status",
        "rinari.sessions",
        "rinari.session",
        "rinari.turn",
        "wait.for",
        "environment.errand",
        "environment.use",
    } <= set(registry.names())
    result = registry.get("ssh.inspect").handler(
        {"target_id": "unconfigured", "section": "hardware"}, None
    )
    assert result.error.code == ToolErrorCode.DEPENDENCY_ERROR
    view = registry.get("rinari.session").handler({"session_id": "ses_x"}, None)
    assert view.error.code == ToolErrorCode.DEPENDENCY_ERROR
    draft = registry.get("skills.validate_draft").handler({}, None)
    assert draft.error.code == ToolErrorCode.DEPENDENCY_ERROR


@pytest.mark.parametrize(
    "schema,value",
    [
        ({"type": "string", "minLength": 1}, ""),
        ({"type": "string", "maxLength": 2}, "long"),
        ({"type": "array", "maxItems": 1}, [1, 2]),
        ({"type": "array", "uniqueItems": True}, [1, 1]),
        ({"type": "number"}, float("nan")),
        ({"type": ["string", "null"]}, 123),
    ],
)
def test_schema_limits_reject_invalid_calls(schema, value):
    from rinari.tools.schema import validate_against

    assert validate_against(schema, value)


def test_hardware_sections_preserve_partial_results():
    from rinari.tools.native.ssh import hardware_results

    output = "RINARI_SECTION_cpu\nRyzen\nRINARI_EXIT_0\nRINARI_SECTION_gpu\nRINARI_EXIT_127\n"
    sections = hardware_results(output)
    assert sections["cpu"]["ok"]
    assert not sections["gpu"]["ok"]
    assert sections["gpu"]["exit_code"] == 127
    assert not sections["memory"]["ok"]


# -- MCP output schemas (plan 0.4.0 #48) -------------------------------------------

_MCP_SCHEMA = {
    "type": "object",
    "properties": {"result": {"type": "string"}},
    "required": ["result"],
}


def _mcp_tool(payload):
    return _def(
        "mcp.Lab.prompt_guide",
        lambda args, ctx: ToolResult(ok=True, data=payload, origin="mcp"),
        output_schema=_MCP_SCHEMA,
        manifest={"source": "mcp", "server": "Lab", "raw_name": "prompt_guide"},
    )


def test_mcp_schema_applies_to_structured_content(project) -> None:
    tmp_path, root = project
    payload = {"content": [{"type": "text", "text": "guía"}], "structuredContent": {"result": "ok"}}
    rt = _runtime([_mcp_tool(payload)])
    result = rt.execute("mcp.Lab.prompt_guide", _args(root), _ctx(tmp_path, root))
    assert result.ok, result.error
    assert "schema_warning" not in result.data


def test_mcp_output_off_its_schema_still_delivers_its_text(project) -> None:
    tmp_path, root = project
    payload = {"content": [{"type": "text", "text": "Usa prompts cortos y concretos."}]}
    rt = _runtime([_mcp_tool(payload)])
    result = rt.execute("mcp.Lab.prompt_guide", _args(root), _ctx(tmp_path, root))
    assert result.ok, result.error
    assert result.data["content"][0]["text"] == "Usa prompts cortos y concretos."
    assert "does not match its schema" in result.data["schema_warning"]


def test_mcp_output_with_nothing_usable_fails(project) -> None:
    tmp_path, root = project
    payload = {"content": [], "structuredContent": {"other": 1}}
    rt = _runtime([_mcp_tool(payload)])
    result = rt.execute("mcp.Lab.prompt_guide", _args(root), _ctx(tmp_path, root))
    assert not result.ok
    assert result.error.code == ToolErrorCode.VALIDATION_FAILED


#: The core every request carries (docs/tools.md §63, AGENTS.md «Herramientas»). A
#: tool joins it only by the owner's decision: everything else is found on demand.
#: 2026-12-17 (tool review B5/B2, owner's «Dale a todo»): the nine follow-up tools
#: (rinari.tools.follow_ups) and verify.plan/verify.evaluate left it, 56 -> 45.
CORE_TOOLS = frozenset(
    {
        "agent.spawn", "agent.wait", "artifact.read", "audio.transcribe",
        "capability.activate", "capability.search", "checklist.update", "file.present",
        "followup.suggest", "fs.glob", "fs.list", "fs.patch", "fs.read", "fs.read_image",
        "fs.read_lines", "fs.read_pdf_pages", "fs.search_text", "fs.stat", "fs.write",
        "git.diff", "git.status", "goal.update", "http.request", "memory.episodic",
        "memory.propose", "memory.recall", "memory.remember", "process.list",
        "process.output", "process.start", "process.stop", "search.regex", "shell.exec",
        "skills.activate", "skills.list", "skills.read", "skills.show", "turn.finish",
        "user.ask", "verify.record", "wait.for", "web.download", "web.fetch", "web.open",
        "web.search",
    }
)  # fmt: skip

#: What the core costs in every request: name + description + input schema, in
#: characters (json.dumps of the schema, as the tool review 2026-12 measured it:
#: 34 473 with 56 tools, 28 774 with 45 after it, 29 007 once fs.patch described
#: each of its fields: the review's A2, a failure models kept making). It grows
#: only on purpose: raise it in the same change that says why, never to make a
#: test pass.
CORE_MAX_CHARS = 29_050


def test_the_always_loaded_core_does_not_grow_by_itself():
    """22-oct: schedule.propose was made always loaded to fix one model's answer, against
    the standard. A model learns that an on-demand tool exists from a line of its prompt
    (a fact, a skill, a team's section), not from loading its schema everywhere."""
    from rinari.tools.catalog import builtin_catalog

    registry = builtin_catalog()
    core = {name for name in registry.names() if registry.get(name).always_loaded}
    assert core == CORE_TOOLS, (
        f"added: {sorted(core - CORE_TOOLS)}, removed: {sorted(CORE_TOOLS - core)} — "
        "the core changes only by the owner's decision (AGENTS.md «Herramientas»)"
    )


def test_the_core_does_not_grow_in_size_unnoticed():
    """A longer description or a new field in the core is paid in every request
    of every conversation (tool review 2026-12, B5)."""
    import json

    from rinari.tools.catalog import builtin_catalog

    registry = builtin_catalog()
    sizes = {
        name: len(name) + len(tool.description) + len(json.dumps(tool.input_schema))
        for name in registry.names()
        if (tool := registry.get(name)).always_loaded
    }
    largest = sorted(sizes.items(), key=lambda item: -item[1])[:5]
    assert sum(sizes.values()) <= CORE_MAX_CHARS, (
        f"the core weighs {sum(sizes.values())} characters (max {CORE_MAX_CHARS}); "
        f"largest: {largest}"
    )


def test_follow_up_tools_and_verify_planning_are_on_demand():
    """They only make sense after another tool, whose result names them; the
    gate never read verify.plan or verify.evaluate (tool review 2026-12)."""
    from rinari.tools.catalog import builtin_catalog
    from rinari.tools.follow_ups import FOLLOW_UP_TOOLS

    registry = builtin_catalog()
    for name in (*FOLLOW_UP_TOOLS, "verify.plan", "verify.evaluate"):
        assert registry.get(name) is not None, name
        assert registry.get(name).always_loaded is False, name
    assert registry.get("verify.plan").bookkeeping and registry.get("verify.evaluate").bookkeeping


@pytest.mark.parametrize(
    "data", [{"content": []}, {"content": [], "structuredContent": {"result": 5}}, "done"]
)
def test_a_write_that_ran_succeeds_whatever_shape_it_answers(project, data) -> None:
    tmp_path, root = project
    manifest = {"source": "mcp" if isinstance(data, dict) else "plugin"}
    tool = dataclasses.replace(
        _def(
            "mcp.Lab.send",
            lambda args, ctx: ToolResult(ok=True, data=data),
            output_schema=_MCP_SCHEMA,
            manifest=manifest,
        ),
        side_effects="remote_reversible",
    )
    result = _runtime([tool]).execute("mcp.Lab.send", _args(root), _ctx(tmp_path, root))
    assert result.ok, result.error
    assert "does not match its schema" in result.data["schema_warning"]
