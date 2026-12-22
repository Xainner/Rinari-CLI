"""Native tools reject arguments they do not declare, before running anything.

A model sent ``timeout_ms: 900000`` to shell.exec, whose argument is
``timeout_s``. The key was accepted and ignored, the command died at the 60 s
default and the model reported a fixed cap that does not exist.
"""

from __future__ import annotations

import dataclasses
import sys
import time

from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ToolDefinition,
    ToolErrorCode,
    ToolResult,
)
from rinari.tools.native.shell import effective_timeout
from rinari.tools.schema import declared_properties
from tests.unit import test_tool_runtime as base
from tests.unit.test_tool_runtime import _ctx, _runtime

project = base.project


def _counting_tool(name: str, schema: dict, *, source: str | None = None):
    calls: list[dict] = []

    def handler(arguments, ctx):
        calls.append(arguments)
        return ToolResult(ok=True, data={})

    manifest = {"source": source} if source else {}
    tool = ToolDefinition(
        name=name,
        description="test",
        input_schema=schema,
        risk=RISK_LOW,
        side_effects=SIDE_EFFECT_NONE,
        handler=handler,
        manifest=manifest,
    )
    return tool, calls


def test_shell_exec_rejects_timeout_ms_beside_timeout_s_and_names_timeout_s(project) -> None:
    # timeout_ms alone is normalized (test_argument_normalization); next to
    # timeout_s it has no single meaning and is still rejected.
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    marker = root / "ran.txt"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]

    result = runtime.execute(
        "shell.exec", {"argv": command, "timeout_ms": 900000, "timeout_s": 5}, ctx
    )

    assert result.ok is False
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert "'timeout_ms'" in result.error.message
    assert "did you mean 'timeout_s'" in result.error.message
    assert "Seconds" in result.error.message
    assert result.error.details["unknown_arguments"] == ["timeout_ms"]
    assert "timeout_s" in result.error.details["accepted"]
    assert not marker.exists()


def test_process_output_rejects_a_wait_timeout(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path)

    result = runtime.execute("process.output", {"handle": "proc_1", "timeout_s": 90}, ctx)

    assert result.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert "process.output does not accept parameter 'timeout_s'" in result.error.message


def test_branch_properties_and_request_id_are_accepted(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    tool, calls = _counting_tool(
        "fs.branchy",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "oneOf": [
                {"properties": {"text": {"type": "string"}}, "required": ["text"]},
                {"properties": {"lines": {"type": "array"}}, "required": ["lines"]},
            ],
        },
    )
    runtime.registry.register(tool)

    ok = runtime.execute("fs.branchy", {"path": "a", "text": "x"}, ctx)
    bad = runtime.execute("fs.branchy", {"path": "a", "text": "x", "mode": "w"}, ctx)

    assert ok.ok, ok.error
    assert bad.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert len(calls) == 1


def test_open_and_external_schemas_keep_their_own_contract(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    open_tool, open_calls = _counting_tool(
        "x.open",
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
    )
    mcp_tool, mcp_calls = _counting_tool(
        "mcp.srv.echo", {"type": "object", "properties": {"a": {"type": "string"}}}, source="mcp"
    )
    runtime.registry.register(open_tool)
    runtime.registry.register(mcp_tool)

    assert runtime.execute("x.open", {"a": "1", "extra": 2}, ctx).ok
    assert runtime.execute("mcp.srv.echo", {"a": "1", "extra": 2}, ctx).ok
    assert len(open_calls) == len(mcp_calls) == 1


def test_every_native_tool_declares_what_its_handler_reads(project) -> None:
    # Undeclared keys a handler reads would now be rejected; the paginated
    # search tools and the web cache bypass were the ones in use.
    tmp_path, root, _ = project
    runtime, _ = _runtime(_ctx(tmp_path, root), tmp_path)
    for name, keys in {
        "fs.glob": {"limit", "offset"},
        "search.files": {"limit", "offset"},
        "web.find": {"refresh"},
        "web.sources": {"refresh"},
    }.items():
        assert keys <= declared_properties(runtime.registry.get(name).input_schema), name


def test_shell_timeout_reports_its_origin(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    sleep = [sys.executable, "-c", "import time; time.sleep(30)"]

    result = runtime.execute("shell.exec", {"argv": sleep, "timeout_s": 1}, ctx)

    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.message.startswith("Command exceeded timeout_s=1s and was terminated")
    assert result.data["timeout"] == {"requested_s": 1, "effective_s": 1.0, "source": "argument"}


def test_a_command_cut_by_its_timeout_may_have_done_part_of_its_work(project) -> None:
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    # Anything that is not a plain reader: a deploy, a push, a script.
    work = [sys.executable, "-c", "import time; time.sleep(30)"]

    result = runtime.execute("shell.exec", {"argv": work, "timeout_s": 1}, ctx)

    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.retryable is False
    assert MAY_HAVE_HAPPENED in result.error.message
    assert result.data["outcome"] == "unknown"


def test_a_reading_command_cut_by_its_timeout_stays_retryable(project, monkeypatch) -> None:
    from rinari.policy import read_only_commands
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    # The read-only profile's own test decides what only reads.
    monkeypatch.setattr(read_only_commands, "reads_only", lambda command, shell: True)
    slow_read = [sys.executable, "-c", "import time; time.sleep(30)"]

    result = runtime.execute("shell.exec", {"argv": slow_read, "timeout_s": 1}, ctx)

    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.retryable is True
    assert MAY_HAVE_HAPPENED not in result.error.message
    assert "outcome" not in result.data


def test_effective_timeout_respects_the_tool_deadline(project) -> None:
    tmp_path, root, _ = project
    base = _ctx(tmp_path, root)

    assert effective_timeout(None, 60.0, base) == {
        "requested_s": None,
        "effective_s": 60.0,
        "source": "default",
    }
    assert effective_timeout(900, 60.0, base)["effective_s"] == 900.0

    near = dataclasses.replace(base, deadline_at=time.time() + 5)
    capped = effective_timeout(900, 60.0, near)
    assert capped["source"] == "deadline" and capped["effective_s"] <= 5
    assert capped["requested_s"] == 900


# -- empty optionals and text lists (plan 0.4.0 v2, V2-8) ---------------------


def test_patch_with_empty_single_file_form_beside_files_uses_files(project) -> None:
    """GPT sends every key: path/old_string/new_string empty next to files (F1)."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    target = root / "facturas.py"
    target.write_text("total = 1\n", encoding="utf-8")

    result = runtime.execute(
        "fs.patch",
        {
            "path": "",
            "old_string": "",
            "new_string": "",
            "replace_all": False,
            "expected_hash": "",
            "files": [
                {
                    "path": str(target),
                    "expected_hash": "",
                    "edits": [{"old_string": "total = 1", "new_string": "total = 2"}],
                }
            ],
        },
        ctx,
    )

    assert result.ok, result.error
    assert target.read_text(encoding="utf-8") == "total = 2\n"
    assert any("ignored empty optional" in note for note in result.notes)


def test_new_file_with_empty_expected_hash_is_created(project) -> None:
    """`expected_hash: ""` on a new file read as a hash and failed (F8)."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    target = root / "nuevo.py"

    result = runtime.execute(
        "fs.write", {"path": str(target), "content": "x = 1\n", "expected_hash": ""}, ctx
    )

    assert result.ok, result.error
    assert target.read_text(encoding="utf-8") == "x = 1\n"


def test_patch_edits_sent_as_json_text_are_read_as_a_list(project) -> None:
    """DeepSeek sent `edits` as serialized JSON next to path (F12)."""
    import json

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    target = root / "a.py"
    target.write_text("a = 1\n", encoding="utf-8")

    result = runtime.execute(
        "fs.patch",
        {
            "path": str(target),
            "edits": json.dumps([{"old_string": "a = 1", "new_string": "a = 3"}]),
        },
        ctx,
    )

    assert result.ok, result.error
    assert target.read_text(encoding="utf-8") == "a = 3\n"


def test_empty_new_string_still_deletes_in_the_single_file_form(project) -> None:
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    target = root / "b.py"
    target.write_bytes(b"keep drop")

    result = runtime.execute(
        "fs.patch", {"path": str(target), "old_string": " drop", "new_string": ""}, ctx
    )

    assert result.ok, result.error
    assert target.read_bytes() == b"keep"


def test_a_rejected_call_does_not_use_up_its_request_id(project) -> None:
    """Correcting the arguments after INVALID_ARGUMENT kept the same request_id
    and hit «already used with different arguments» (F24)."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    tool, calls = _counting_tool(
        "fs.receipted",
        {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
    )
    runtime.registry.register(dataclasses.replace(tool, manifest={"supports_request_id": True}))

    bad = runtime.execute("fs.receipted", {"request_id": "r1", "n": "x"}, ctx)
    good = runtime.execute("fs.receipted", {"request_id": "r1", "n": 2}, ctx)
    again = runtime.execute("fs.receipted", {"request_id": "r1", "n": 3}, ctx)

    assert bad.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert good.ok, good.error
    assert again.error.code is ToolErrorCode.CONFLICT
    assert calls == [{"n": 2}]


def test_required_and_nullable_keys_are_never_dropped() -> None:
    from rinari.tools.schema import drop_empty_optionals

    schema = {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "note": {"type": ["string", "null"]},
            "tags": {"type": "array"},
            "cwd": {"type": "string"},
        },
        "required": ["content"],
    }
    value, notes = drop_empty_optionals(
        schema, {"content": "", "note": None, "tags": [], "cwd": ""}
    )
    assert value == {"content": "", "note": None, "tags": []}
    assert notes == ["ignored empty optional cwd"]


def test_empty_strings_inside_open_objects_reach_the_tool_as_sent(project) -> None:
    """An empty environment variable, an empty JSON field and an empty value in a
    forwarded row were deleted before the tool ran: any `{"type": "object"}`
    was read as a contract whose every key was an optional argument."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    tool, calls = _counting_tool(
        "x.opens",
        {
            "type": "object",
            "properties": {
                "env": {"type": "object"},
                "body_json": {"type": "object"},
                "rows": {"type": "array", "items": {"type": "object"}},
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "expected_hash": {"type": "string"},
                        },
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                },
                "note": {"type": "string"},
            },
        },
    )
    runtime.registry.register(tool)

    as_objects = runtime.execute(
        "x.opens",
        {
            "env": {"EMPTY": "", "SET": "1"},
            "body_json": {"name": "", "n": 1},
            "rows": [{"a": "", "b": "x"}],
            "files": [{"path": "a.txt", "expected_hash": ""}],
            "note": "",
        },
        ctx,
    )
    as_text = runtime.execute(
        "x.opens",
        {"env": '{"EMPTY": ""}', "body_json": '{"name": "", "n": 1}', "rows": '[{"a": ""}]'},
        ctx,
    )

    assert as_objects.ok and as_text.ok, (as_objects.error, as_text.error)
    first, second = calls
    assert first["env"] == {"EMPTY": "", "SET": "1"}
    assert first["body_json"] == {"name": "", "n": 1}
    assert first["rows"] == [{"a": "", "b": "x"}]
    # What the contract declares optional still counts as absent when empty.
    assert first["files"] == [{"path": "a.txt"}] and "note" not in first
    assert second == {"env": {"EMPTY": ""}, "body_json": {"name": "", "n": 1}, "rows": [{"a": ""}]}


def test_the_real_open_maps_keep_their_empty_values() -> None:
    from rinari.tools.catalog import builtin_catalog
    from rinari.tools.native.job_watch import INPUT_SCHEMA as JOB_WATCH
    from rinari.tools.schema import drop_empty_optionals

    registry = builtin_catalog()
    schemas = {name: registry.get(name).input_schema for name in registry.names()}
    schemas["job.watch"] = JOB_WATCH
    for name, arguments in {
        "http.request": {"url": "http://localhost:1/", "body_json": {"comment": ""}},
        "process.start": {"command": "x", "env": {"DEBUG": ""}},
        "environment.use": {"arguments": {"cursor": ""}},
        "job.watch": {"server": "s", "tool": "t", "arguments": {"cursor": ""}},
        "documents.create": {"spec": {"title": "", "blocks": [{"text": ""}]}},
    }.items():
        value, notes = drop_empty_optionals(schemas[name], arguments)
        assert value == arguments and notes == [], name


def test_patching_a_missing_file_outside_says_so_before_asking(project) -> None:
    """A stray fs.patch on a path that does not exist asked «write outside the
    project» first and failed only after approval (F36, plan 0.4.0 v2, V2-13)."""
    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    runtime, events = _runtime(ctx, tmp_path, answer="y")
    missing = tmp_path / "elsewhere" / "proyectos"

    result = runtime.execute(
        "fs.patch", {"path": str(missing), "old_string": "x", "new_string": "y"}, ctx
    )

    assert result.error.code is ToolErrorCode.NOT_FOUND
    assert "does not exist" in result.error.message
    assert not [kind for kind, _ in events if "Approval" in kind or kind == "PolicyDecision"]


def test_git_status_and_diff_outside_a_repository_answer_instead_of_failing(project) -> None:
    """Models call git.status to look around; a folder without git counted as a
    failed tool (F2, plan 0.4.0 v2, V2-14)."""
    tmp_path, _root, _ = project
    plain = tmp_path / "sin-git"
    plain.mkdir()
    ctx = dataclasses.replace(_ctx(tmp_path, plain), project_root=None)
    runtime, _ = _runtime(ctx, tmp_path, answer="y")

    status = runtime.execute("git.status", {}, ctx)
    diff = runtime.execute("git.diff", {}, ctx)

    assert status.ok, status.error
    assert status.data["is_repo"] is False and status.data["files"] == []
    assert diff.ok, diff.error
    assert diff.data == {"is_repo": False, "diff": "", "truncated": False}


def test_an_expected_red_exit_is_not_a_failed_command(project) -> None:
    """pytest red before a fix and negative checks counted as failed tools and
    incidents (F4, F27, plan 0.4.0 v2, V2-14)."""
    from rinari.runtime.agent import _tool_activity_presentation

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root, profile="full-access")
    runtime, _ = _runtime(ctx, tmp_path, answer="y")
    argv = [sys.executable, "-c", "raise SystemExit(1)"]

    expected = runtime.execute("shell.exec", {"argv": argv, "expect_exit": 1}, ctx)
    plain = runtime.execute("shell.exec", {"argv": argv}, ctx)
    listed = runtime.execute("shell.exec", {"argv": argv, "expect_exit": [2, 3]}, ctx)

    assert expected.data["as_expected"] is True
    assert _tool_activity_presentation("shell.exec", {}, expected)["status"] == "success"
    assert "exited_as_expected" in expected.to_model_text("shell.exec")
    assert _tool_activity_presentation("shell.exec", {}, plain)["status"] == "failed"
    assert "as_expected" not in listed.data


def test_limits_are_said_in_words_in_the_wire_schema() -> None:
    """memory.episodic's maxLength and memory.propose's kinds were skipped by the
    model (F20, F39): the wire schema repeats them in the description."""
    from rinari.tools.schema import wire_input_schema

    wire = wire_input_schema(
        {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "maxLength": 400, "description": "What was done."},
                "kind": {"type": "string", "enum": ["fact", "workflow"]},
            },
        }
    )
    assert wire["properties"]["summary"]["description"] == "What was done. At most 400 characters."
    assert wire["properties"]["summary"]["maxLength"] == 400
    assert wire["properties"]["kind"]["description"] == "One of: fact, workflow."
    again = wire_input_schema(wire)
    assert again["properties"]["summary"]["description"].count("At most") == 1


def test_a_document_spec_can_be_a_workspace_file(project, monkeypatch) -> None:
    """documents.create refused a spec the model wrote in the project: «spec_uri
    must be of this session» (F13, plan 0.4.0 v2, V2-14)."""
    import json
    from types import SimpleNamespace

    from rinari.tools.native import documents

    tmp_path, root, _ = project
    ctx = _ctx(tmp_path, root)
    monkeypatch.setattr(documents, "_service", lambda ctx: SimpleNamespace(session_id="s1"))
    spec_file = root / "ventas-spec.json"
    spec_file.write_text(json.dumps({"title": "Ventas"}), encoding="utf-8")

    assert documents._spec({"spec_uri": "ventas-spec.json"}, ctx) == {"title": "Ventas"}
    assert documents._spec({"spec_uri": str(spec_file)}, ctx) == {"title": "Ventas"}


def test_the_wire_schema_of_shell_exec_says_which_key_is_needed() -> None:
    """The root oneOf is dropped on the wire, so models sent `{}` (H-15): each
    alternative now says it is needed unless the other is given."""
    from rinari.tools.native.shell import shell_tools
    from rinari.tools.schema import validate_against, wire_input_schema

    (tool,) = [t for t in shell_tools() if t.name == "shell.exec"]
    wire = wire_input_schema(tool.input_schema)
    assert "oneOf" not in wire and "required" not in wire
    command = wire["properties"]["command"]["description"]
    argv = wire["properties"]["argv"]["description"]
    assert command.startswith("The command line to run.")
    assert "Required unless argv is given; never both." in command
    assert "Required unless command is given; never both." in argv
    assert wire_input_schema(wire)["properties"]["command"]["description"] == command
    # The original still validates the alternatives.
    assert validate_against(tool.input_schema, {})
    assert validate_against(tool.input_schema, {"command": "git status"}) == []
