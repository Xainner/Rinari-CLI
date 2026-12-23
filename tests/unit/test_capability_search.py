"""Unified capability search tests (phase 5).

Deterministic: ToolRegistry with synthetic definitions spanning sources,
ranking checks (reliability x risk), absent capabilities, and the
`capability.search` tool executed through the ToolRuntime policy path.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from rinari.capability_search import (
    SOURCE_BROWSER,
    SOURCE_MCP,
    SOURCE_NATIVE,
    SOURCE_OPENAPI,
    SOURCE_PLUGIN,
    capability_search_tool,
    classify_source,
    search_capabilities,
)
from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext, ToolDefinition
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime


def _tool(
    name: str,
    description: str = "",
    *,
    source: str | None = None,
    risk: str = "low",
    manifest: dict | None = None,
) -> ToolDefinition:
    m = dict(manifest or {})
    if source is not None and "source" not in m:
        m["source"] = source
    return ToolDefinition(
        name=name,
        description=description,
        input_schema={"type": "object"},
        risk=risk,
        manifest=m,
    )


def _registry() -> ToolRegistry:
    r = ToolRegistry()
    r.register_all(
        [
            _tool("fs.read", "read files from the local filesystem"),
            _tool("web.fetch", "fetch a url", source="web"),
            _tool("browser.open", "open a url in the managed browser", risk="high"),
            _tool("mcp.git.get_log", "git log via MCP", source="mcp"),
            _tool("api.pets.listPets", "list pets via typed API", source="openapi"),
            _tool("myplug.search", "search via plugin", source="plugin"),
        ]
    )
    return r


def test_classify_source_by_prefix_and_manifest():
    r = _registry()
    tools = {name: r.get(name) for name in r.names()}  # type: ignore[misc]
    assert classify_source(tools["fs.read"]) == SOURCE_NATIVE
    assert classify_source(tools["web.fetch"]) == "web"
    assert classify_source(tools["browser.open"]) == SOURCE_BROWSER
    assert classify_source(tools["mcp.git.get_log"]) == SOURCE_MCP
    assert classify_source(tools["api.pets.listPets"]) == SOURCE_OPENAPI
    assert classify_source(tools["myplug.search"]) == SOURCE_PLUGIN


def test_native_beats_mcp_for_same_text():
    r = _registry()
    results = search_capabilities(r, "git log")
    names = [x["name"] for x in results]
    assert names[0] == "mcp.git.get_log"


def test_risk_demotion_prefers_safe_routes():
    r = _registry()
    results = search_capabilities(r, "fetch url")
    by = {x["name"]: x["score"] for x in results}
    # web.* (risk low) should outrank browser.* (risk high) on equal text match
    assert by["web.fetch"] > by["browser.open"]


def test_no_match_does_not_invent_browser_capability():
    r = _registry()
    results = search_capabilities(r, "completely-unknown-service")
    assert results == []


def test_limit_respected():
    r = _registry()
    results = search_capabilities(r, "a", limit=2)
    assert len(results) == 2
    assert all(x["score"] > 0 for x in results)


# ---------------------------------------------------------------------------
# Tool through the runtime (state.read = ALLOW)
# ---------------------------------------------------------------------------


def _ctx(tmp_path) -> ToolContext:
    root = tmp_path / "work"
    root.mkdir(parents=True, exist_ok=True)
    return ToolContext(
        session_id="s-cap",
        kind="CHAT",
        cwd=root,
        project_root=None,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=30, max_output_bytes=65536),
        artifact_root=tmp_path / "art",
        clock=FakeClock(),
        cancellation=CancellationToken(),
    )


def test_capability_search_tool_executes(tmp_path):
    r = _registry()
    r.register(capability_search_tool(r))
    runtime = ToolRuntime(
        r, PolicyEngine(), ApprovalEngine(prompt=lambda req: "n"), clock=FakeClock()
    )
    result = runtime.execute("capability.search", {"query": "read files"}, _ctx(tmp_path))
    assert result.ok is True
    names = [x["name"] for x in result.data["results"]]
    assert "fs.read" in names


def test_capability_search_requires_query(tmp_path):
    r = _registry()
    r.register(capability_search_tool(r))
    runtime = ToolRuntime(
        r, PolicyEngine(), ApprovalEngine(prompt=lambda req: "n"), clock=FakeClock()
    )
    result = runtime.execute("capability.search", {}, _ctx(tmp_path))
    assert result.ok is False
    assert result.error.code.value == "INVALID_ARGUMENT"


def test_search_gives_the_call_of_what_is_outside_the_list(tmp_path):
    from rinari.tools.exposure import ToolExposure

    registry = _registry()
    registry.register(
        _tool("mcp.git.get_diff", "git diff via MCP", manifest={"source": "mcp", "server": "git"})
    )
    ctx = replace(_ctx(tmp_path), exposure=ToolExposure())
    listed = ctx.exposure.for_model(registry)
    tool = capability_search_tool(registry)
    result = tool.handler({"query": "git", "load": True}, ctx)
    rows = {row["name"]: row for row in result.data["results"]}
    assert rows["mcp.git.get_diff"]["server"] == "git"
    assert rows["mcp.git.get_diff"]["in_list"] is False
    assert rows["mcp.git.get_diff"]["how_to_call"]["call"] == {
        "tool": "tool.call",
        "arguments": {"name": "mcp.git.get_diff", "arguments": {}},
    }
    assert "loaded" not in result.data
    assert ctx.exposure.for_model(registry) == listed
    native = tool.handler({"query": "read files"}, ctx)
    row = next(r for r in native.data["results"] if r["name"] == "fs.read")
    assert row["in_list"] is True and "how_to_call" not in row


def test_activation_never_changes_the_list(tmp_path):
    from rinari.capability_search import capability_activation_tools
    from rinari.tools.exposure import ToolExposure

    registry = _registry()
    ctx = replace(_ctx(tmp_path), exposure=ToolExposure(), browser=object())
    listed = ctx.exposure.for_model(registry)
    activate = capability_activation_tools(registry)[0].handler
    result = activate({"names": ["browser.open", "fs.read"]}, ctx)
    assert result.ok and result.data["in_list"] == ["fs.read"]
    assert [row["name"] for row in result.data["outside_list"]] == ["browser.open"]
    assert ctx.exposure.for_model(registry) == listed


def test_activation_offers_no_call_of_a_tool_that_cannot_run_here(tmp_path):
    """The search said it could not run and the activation handed out its call."""
    from rinari.capability_search import capability_activation_tools
    from rinari.tools.exposure import ToolExposure

    registry = _registry()
    ctx = replace(_ctx(tmp_path), exposure=ToolExposure())  # no browser here
    activate = capability_activation_tools(registry)[0].handler
    data = activate({"names": ["browser.open", "fs.read"]}, ctx).data
    assert data["in_list"] == ["fs.read"] and data["outside_list"] == []
    assert data["unavailable"] == {"browser.open": "This session has no browser service."}


@pytest.mark.parametrize("system", ["nt", "posix"])
def test_without_a_pseudo_terminal_it_says_what_to_use(tmp_path, monkeypatch, system) -> None:
    """A subagent has none on any system, and only on Windows was it told what to use:
    elsewhere it took one more search."""
    from types import SimpleNamespace

    from rinari.tools.availability import availability

    monkeypatch.setattr("rinari.tools.availability.os", SimpleNamespace(name=system))
    found = availability("pty.start", _ctx(tmp_path))
    assert found["available"] is False and "use process.start" in found["reason"]


def test_a_search_answers_one_line_per_match_and_the_schema_only_for_the_best() -> None:
    """Audit 2026-11 B8: six searches added up to 118 000 characters, from long
    MCP descriptions repeated in full on every match."""
    import json
    from types import SimpleNamespace

    from rinari.capability_search import BRIEF_CHARS, capability_search_tool
    from rinari.tools.definition import ToolDefinition
    from rinari.tools.registry import ToolRegistry

    registry = ToolRegistry()
    long_text = "Send a message to a channel. " + "It supports many options. " * 300
    for i in range(12):
        registry.register(
            ToolDefinition(
                name=f"mcp__chat__send_{i:02d}",
                description=long_text,
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
                handler=lambda arguments, ctx: None,
                manifest={"server": "chat"},
            )
        )
    tool = capability_search_tool(registry)
    result = tool.handler({"query": "send message"}, SimpleNamespace(exposure=None))
    rows = result.data["results"]
    assert len(rows) == 10
    assert all(len(row["description"]) <= BRIEF_CHARS for row in rows)
    assert rows[0]["description"] == "Send a message to a channel."
    assert "diagnostics" not in result.data
    assert len(json.dumps(result.data)) < 5_000


# ---------------------------------------------------------------------------
# Review 2026-12, A5: whole words, no words under three letters, and the +5 of
# a chosen service only when it fits. In 4 of 31 real searches the first
# result had nothing to do with the query; those four run below against a
# neutral catalog shaped like the one they ran on.
# ---------------------------------------------------------------------------


def _chosen_image_service() -> list[ToolDefinition]:
    from types import SimpleNamespace

    from rinari.tools.native.image_create import image_create_tools

    service = SimpleNamespace(default_label=lambda: "Pixel Service")
    host = SimpleNamespace(service=service, run=None, classify=None, precheck=None)
    return image_create_tools(host)


def _mcp(server: str, name: str, description: str) -> ToolDefinition:
    return _tool(
        f"mcp.{server.replace(' ', '_')}.{name}",
        description,
        manifest={"source": "mcp", "server": server},
    )


def _neutral_catalog(*extra: ToolDefinition) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(_chosen_image_service())
    registry.register_all(
        [
            _tool(
                "schedule.propose",
                "Schedule a task when the owner asks for something to happen later or "
                "repeatedly: a reminder, a prompt that runs at that time, or a shell command "
                "that runs without the model (kind command). Once, at an interval, daily, "
                "weekly or by cron.",
            ),
            _tool("schedule.list", "List the scheduled tasks of this conversation."),
            _tool("schedule.cancel", "Cancel a scheduled task."),
            _tool(
                "shell.exec",
                "Run a shell command in the project folder and return its output.",
                risk="high",
            ),
            _tool(
                "process.start",
                "Start a long-running command in the background (a dev server or a "
                "watcher) and return a handle to follow it.",
                risk="high",
            ),
            _tool("agent.message", "Send a message to a subagent that is still running."),
            _tool("fs.read", "Read a text file of the project."),
            _tool("web.fetch", "Fetch a web page and return its text.", source="web"),
            _tool("memory.remember", "Remember a fact about the owner for later conversations."),
            _tool("lsp.references", "Find the references to a symbol in the code."),
            _mcp("Media Studio", "account_preferences", "Show the account preferences."),
            _mcp(
                "Media Studio",
                "generate_video",
                "Generate a video from a prompt, optionally starting from a reference image.",
            ),
            _mcp("Media Studio", "generate_image", "Generate an image from a prompt."),
            _mcp("Media Studio", "edit_image", "Edit an image with a text instruction."),
            _mcp("Media Studio", "upscale_image", "Make an image larger."),
            _mcp("Media Studio", "list_jobs", "List the jobs of the studio."),
            _mcp("Media Studio", "get_job", "Get one job with its result."),
            _mcp("Media Studio", "delete_media", "Delete a media item."),
            _mcp("Media Studio", "studio_status", "Status of the studio and its providers."),
            _mcp(
                "Desktop",
                "run_shell_command",
                "Run a shell command on this computer and return its output.",
            ),
            _mcp("Desktop", "run_task", "Run a saved task now."),
            _mcp("Desktop", "list_windows", "List the open windows."),
            *extra,
        ]
    )
    return registry


def _names(registry: ToolRegistry, query: str, limit: int = 10) -> list[str]:
    return [row["name"] for row in search_capabilities(registry, query, limit=limit)]


def test_a_chat_query_finds_no_image_tool_from_a_stray_word():
    """«to» matched inside nearly every description and gave the chosen image
    service its +5: the first four answers were image.*."""
    query = "whatsapp bot send message to group"
    names = _names(_neutral_catalog(), query)
    assert names and not [name for name in names if name.startswith("image.")], names
    chat = _mcp("Chat Bridge", "send_message", "Send a text message to a chat or a group.")
    assert _names(_neutral_catalog(chat), query)[0] == "mcp.Chat_Bridge.send_message"


def test_a_video_query_is_not_taken_by_the_chosen_image_service():
    """The image tools match «generate» and «image» too, but a video tool names
    «video» and they do not: their +5 no longer outranks it."""
    query = "NovaClip H3 generate video with reference image"
    assert _names(_neutral_catalog(), query)[0] == "mcp.Media_Studio.generate_video"


def test_a_query_that_names_a_server_and_writes_in_spanish_finds_its_tool():
    """«editar imagen … Media Studio»: every tool of the server tied on the
    server's name, so the alphabet chose (account_preferences)."""
    query = "editar imagen existente img2img inpaint Media Studio"
    assert _names(_neutral_catalog(), query)[0] == "mcp.Media_Studio.edit_image"


def test_a_scheduled_command_query_finds_the_scheduler():
    """«run shell command» in a name answered half of the query; the scheduler,
    which runs commands on a schedule, was outside the top four."""
    query = "scheduled task run shell command periodically"
    assert _names(_neutral_catalog(), query)[0] == "schedule.propose"


def test_words_match_whole_never_inside_another_word():
    registry = ToolRegistry()
    registry.register_all(
        [
            _tool("demo.tool", "A tool that does both things for a robot."),
            _tool("demo.scheduler", "Shows the images that were scheduled."),
        ]
    )
    assert _names(registry, "to") == []
    assert _names(registry, "bot") == []
    assert _names(registry, "schedule image") == ["demo.scheduler"]


def test_words_under_three_letters_are_ignored_unless_they_are_all_there_is():
    registry = ToolRegistry()
    registry.register_all(
        [
            _tool("demo.send", "Send a note to a contact."),
            _tool("demo.ui", "Open the ui."),
        ]
    )
    # «to» and «a» would match the first tool; only «open» counts.
    assert _names(registry, "open to a") == ["demo.ui"]
    assert _names(registry, "ui") == ["demo.ui"]


def test_a_chosen_service_needs_two_words_of_the_query_for_its_boost(tmp_path):
    registry = _neutral_catalog()
    # «the» is filler: «background» alone is one word of the query.
    one = search_capabilities(registry, "describe the background music")
    assert one[0]["name"] == "image.remove_background"
    assert not [row["name"] for row in one if row.get("_owner_choice")]
    tool = capability_search_tool(registry)
    stray = tool.handler({"query": "describe the background music"}, _ctx(tmp_path))
    assert "The owner chose a service" not in stray.data["guidance"]
    fits = tool.handler({"query": "remove the background of this image"}, _ctx(tmp_path))
    assert fits.data["results"][0]["name"] == "image.remove_background"
    assert fits.data["guidance"].startswith("The owner chose a service for this: use ")
    assert all("_owner_choice" not in row for row in fits.data["results"])


def test_a_tool_name_in_the_query_counts_whole():
    """Split into words, «tool_7» would only say «tool» and tie with every tool."""
    registry = ToolRegistry()
    registry.register_all(
        [_tool(f"plugin.tool_{i}", f"Widget tool number {i}.", source="plugin") for i in range(80)]
    )
    assert _names(registry, "tool_7")[0] == "plugin.tool_7"
    assert _names(registry, "plugin.tool_70")[0] == "plugin.tool_70"
    assert _names(_registry(), "fs.read")[0] == "fs.read"
