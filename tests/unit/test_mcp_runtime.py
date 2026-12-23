"""MCP client/runtime tests (phase 5).

Deterministic: InProcessTransport (no subprocess), no network, FakeClock.
Covers protocol framing, client handshake/methods/errors, ToolDefinition
normalization (namespacing, read-only hints), and McpService registry +
trust gate + invocation path.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from rinari.application.services import build_services
from rinari.mcp.adapter import mcp_tool_definitions, tool_name
from rinari.mcp.client import McpClient, McpError, McpToolInfo
from rinari.mcp.protocol import McpMessage, notification, parse_message, request
from rinari.mcp.service import McpService
from rinari.mcp.transport import InProcessTransport
from rinari.tools.definition import ToolContext, ToolErrorCode

# ---------------------------------------------------------------------------
# Fixtures / fakes
# ---------------------------------------------------------------------------


class FakeMcpServer:
    """Scripted in-memory MCP server (tools/list, tools/call)."""

    def __init__(
        self,
        tools: list[dict] | None = None,
        calls: dict[str, str] | None = None,
        error_names: set[str] | None = None,
    ):
        self.tools = tools or []
        self.calls = calls or {}
        self.error_names = error_names or set()
        self.initialized = False

    def handle(self, frame: str) -> str | None:
        msg = json.loads(frame)
        method, rid = msg.get("method"), msg.get("id")
        if method == "initialize":
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "serverInfo": {"name": "fake", "version": "9.9"},
                        "capabilities": {"tools": {}},
                    },
                }
            )
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method == "tools/list":
            return json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"tools": self.tools}})
        if method == "tools/call":
            params = msg.get("params", {})
            name = params.get("name")
            if name in self.calls:
                return json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [{"type": "text", "text": self.calls[name]}],
                            "isError": name in self.error_names,
                        },
                    }
                )
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"content": [{"type": "text", "text": f"did-{name}"}]},
                }
            )
        return json.dumps(
            {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown method"}}
        )


RO_TOOL = {
    "name": "read_thing",
    "description": "Read a thing",
    "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
    "annotations": {"readOnlyHint": True},
}
WRITE_TOOL = {
    "name": "write_thing",
    "description": "Write a thing",
    "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
    "annotations": {"readOnlyHint": False},
}


def make_client(
    tools: list[dict] | None = None,
    calls: dict[str, str] | None = None,
    error_names: set[str] | None = None,
    **kwargs: Any,
) -> McpClient:
    server = FakeMcpServer(tools, calls, error_names)
    client = McpClient(InProcessTransport(server.handle), **kwargs)
    client.connect()
    return client


def make_ctx(tmp_path: Path, mcp: Any = None) -> ToolContext:
    root = tmp_path / "work"
    root.mkdir(parents=True, exist_ok=True)
    from rinari.policy.engine import PermissionProfile
    from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
    from rinari.runtime.cancellation import CancellationToken
    from rinari.shared.clock import FakeClock

    return ToolContext(
        session_id="ses-mcp",
        kind="CHAT",
        cwd=root,
        project_root=None,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
        limits=ProcessLimits(timeout_s=30, max_output_bytes=65536),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(),
        cancellation=CancellationToken(),
        mcp=mcp,
    )


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


def test_request_frame_is_single_json_line():
    frame = request("tools/list", {})
    msg = json.loads(frame)
    assert msg["jsonrpc"] == "2.0"
    assert msg["method"] == "tools/list"
    assert isinstance(msg["id"], int)


def test_notification_has_no_id():
    msg = json.loads(notification("notifications/initialized"))
    assert "id" not in msg


def test_parse_message_roundtrip():
    frame = request("tools/call", {"name": "x"})
    message: McpMessage = parse_message(frame)  # type: ignore[assignment]
    assert message.is_response is False
    assert message.method == "tools/call"
    assert message.params["name"] == "x"


def test_parse_message_ignores_noise():
    assert parse_message("") is None
    assert parse_message("not json") is None
    assert parse_message('"just a string"') is None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def test_connect_does_initialize_handshake():
    client = make_client(tools=[RO_TOOL])
    info = client.server_info
    assert info == {"name": "fake", "version": "9.9"}
    assert client.connected


def test_list_tools_normalizes():
    client = make_client(tools=[RO_TOOL, WRITE_TOOL])
    tools = client.list_tools()
    assert [t.name for t in tools] == ["read_thing", "write_thing"]
    assert tools[0].annotations["readOnlyHint"] is True


def test_call_tool_returns_content():
    client = make_client(calls={"greet": "hello rinari"})
    result = client.call_tool("greet", {})
    assert result["content"][0]["text"] == "hello rinari"


def test_call_tool_is_error_raises():
    client = make_client(calls={"boom": "kaboom"}, error_names={"boom"})
    with pytest.raises(McpError) as excinfo:
        client.call_tool("boom", {})
    assert excinfo.value.code == "MCP_TOOL_FAILED"
    assert "kaboom" in excinfo.value.message


def test_unknown_method_maps_to_not_found():
    client = make_client()
    with pytest.raises(McpError) as excinfo:
        client._call("bogus/method", None)
    assert excinfo.value.code == "MCP_NOT_FOUND"


def test_call_before_connect_raises():
    client = McpClient(InProcessTransport(FakeMcpServer().handle))
    with pytest.raises(McpError) as excinfo:
        client.list_tools()
    assert excinfo.value.code == "MCP_NOT_CONNECTED"


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def test_tool_name_namespacing_and_sanitization():
    assert tool_name("gith_b", "do-thing.v2") == "mcp.gith_b.do-thing.v2"
    assert tool_name("weird name!", "a/b") == "mcp.weird_name_.a_b"


def _names_of(*raws: str) -> dict[str, str]:
    tools = mcp_tool_definitions("srv", [McpToolInfo.from_raw({"name": raw}) for raw in raws])
    return {tool.manifest["raw_name"]: tool.name for tool in tools}


def test_tools_whose_names_come_out_the_same_are_all_kept():
    """The last one listed hid the others: a long name was cut without a mark,
    and two names in letters an identifier does not take were the same one."""
    stem = "query_the_records_of_the_warehouse_by_their_reference_and_the_"  # 62 characters
    long = [f"{stem}date_of_entry", f"{stem}date_of_exit"]
    names = _names_of(*long, "поиск", "почта", "plain", "a b", "a_b")
    assert len(set(names.values())) == len(names) == 7
    assert all(len(name) <= len("mcp.srv.") + 63 for name in names.values())
    assert _names_of("почта", "a_b", *reversed(long), "a b", "plain", "поиск") == names
    # Marked only the ones that would be mistaken: an identifier in use stays.
    assert names["plain"] == "mcp.srv.plain" and names["a_b"] == "mcp.srv.a_b"
    assert names["a b"].startswith("mcp.srv.a_b_")
    alone = _names_of(long[0], "поиск", "x/y")
    assert alone == {raw: tool_name("srv", raw) for raw in alone}
    assert _names_of("bad \ud800 name", "bad ? name").keys() == {"bad \ud800 name", "bad ? name"}


def test_two_servers_whose_names_come_out_the_same_are_both_there(mcp_service, tmp_path):
    from rinari.tools.index import connected_index
    from rinari.tools.registry import ToolRegistry

    mcp = mcp_service.mcp
    calls: list[str] = []

    def transport(row):
        fake = FakeMcpServer([RO_TOOL], {})
        return InProcessTransport(
            lambda frame: (
                calls.append(row["name"]) if json.loads(frame).get("method") == "tools/call" else 0,
                fake.handle(frame),
            )[1]
        )

    mcp._transport_for = transport
    for name in ("メモ", "予定"):  # both are "__" to an identifier
        mcp.add(name, ["fake"])
    registry = ToolRegistry()
    mcp.follow(registry)
    registry.context = make_ctx(tmp_path, mcp)
    mcp.connect("予定")
    mcp.connect("メモ")
    tools = {registry.get(name).manifest["server"]: name for name in registry.names()}
    raw = RO_TOOL["name"]
    # The oldest keeps the name it had, whichever connects first.
    assert tools["メモ"] == f"mcp.__.{raw}"
    assert tools["予定"].startswith(f"mcp.__.{raw}_")  # only the colliding tool is marked
    index = connected_index(registry, mcp)
    assert tools["メモ"] in index and tools["予定"] in index
    for server, name in tools.items():
        assert registry.get(name).handler({}, registry.context).ok
        assert calls[-1] == server


def test_adapter_classifies_read_only_hint():
    defs = mcp_tool_definitions("srv", [McpToolInfo.from_raw(t) for t in [RO_TOOL, WRITE_TOOL]])
    by_name = {d.name: d for d in defs}
    assert "mcp.read" in by_name["mcp.srv.read_thing"].capabilities
    assert "mcp.call" in by_name["mcp.srv.write_thing"].capabilities
    assert by_name["mcp.srv.read_thing"].idempotent is True
    assert by_name["mcp.srv.write_thing"].idempotent is False


class _FakeInvokeService:
    def __init__(self, payload):
        self.payload = payload

    def invoke(self, server, tool, arguments, project=None, *, cancellation=None, keep=None):
        self.cancellation = cancellation
        return self.payload


def test_adapter_handler_invokes_service(tmp_path):
    defs = mcp_tool_definitions("srv", [McpToolInfo.from_raw(RO_TOOL)])
    service = _FakeInvokeService({"content": []})
    ctx = make_ctx(tmp_path, service)
    result = defs[0].handler({"id": "1"}, ctx)
    assert result.ok is True
    assert result.data == {"content": []}
    # The turn's cancellation reaches the call, so cancelling stops it.
    assert service.cancellation is ctx.cancellation


def test_adapter_handler_without_service_reports_dependency(tmp_path):
    defs = mcp_tool_definitions("srv", [McpToolInfo.from_raw(RO_TOOL)])
    result = defs[0].handler({}, make_ctx(tmp_path, None))
    assert result.ok is False
    assert result.error.code is ToolErrorCode.DEPENDENCY_ERROR


# ---------------------------------------------------------------------------
# Service: registry + trust + invocation
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_service(app_ctx):
    return build_services(app_ctx)


def _install_fake_transport(
    service: McpService, tools: list[dict] | None = None, calls: dict[str, str] | None = None
):
    server = FakeMcpServer(tools or [RO_TOOL, WRITE_TOOL], calls or {})
    service._transport_for = lambda row: InProcessTransport(server.handle)


def test_add_rejects_plain_secret_values(mcp_service):
    with pytest.raises(ValueError, match="env://"):
        mcp_service.mcp.add("s1", ["echo"], env_refs={"API_KEY": "plain-secret-value"})


def test_add_roundtrip_and_list(mcp_service):
    row = mcp_service.mcp.add("srv1", ["my-mcp-server", "--stdio"], env_refs={"K": "env://K"})
    assert row["name"] == "srv1"
    assert "K" in json.loads(row["config_json"])["env"]
    names = [r["name"] for r in mcp_service.mcp.list()]
    assert "srv1" in names


def test_disable_hides_tools(mcp_service):
    mcp_service.mcp.add("srv1", ["e"])
    mcp_service.mcp.disable("srv1")
    _install_fake_transport(mcp_service.mcp)
    row = mcp_service.mcp.show("srv1")
    assert row["enabled"] in (0, False)


def test_connect_uses_trusted_path(mcp_service):
    mcp_service.mcp.add("srv1", ["e"])
    _install_fake_transport(mcp_service.mcp)
    data = mcp_service.mcp.connect("srv1")
    assert data["connected"] is True
    assert data["serverInfo"]["name"] == "fake"


def test_project_scope_requires_trust(app_ctx, tmp_path):
    services = build_services(app_ctx)
    project = tmp_path / "proj"
    project.mkdir()
    services.mcp.add("proj-srv", ["e"], scope="project", project_root=project)
    _install_fake_transport(services.mcp)
    with pytest.raises(McpError) as excinfo:
        services.mcp.connect("proj-srv", project)
    assert excinfo.value.code == "MCP_NOT_CONNECTED"
    # Grant trust -> connects.
    services.trust.add(project)
    data = services.mcp.connect("proj-srv", project)
    assert data["connected"] is True


def test_tool_definitions_via_service(mcp_service):
    mcp_service.mcp.add("srv1", ["e"])
    _install_fake_transport(mcp_service.mcp)
    defs = mcp_service.mcp.tools("srv1")
    names = [d.name for d in defs]
    assert "mcp.srv1.read_thing" in names
    assert "mcp.srv1.write_thing" in names


def test_invoke_returns_normalized_payload(mcp_service):
    mcp_service.mcp.add("srv1", ["e"])
    _install_fake_transport(mcp_service.mcp, calls={"read_thing": "payload-123"})
    payload = mcp_service.mcp.invoke("srv1", "read_thing", {})
    assert payload["content"][0]["text"] == "payload-123"


def test_remove_disconnects(mcp_service):
    mcp_service.mcp.add("srv1", ["e"])
    _install_fake_transport(mcp_service.mcp)
    mcp_service.mcp.connect("srv1")
    assert mcp_service.mcp.remove("srv1") is True
    assert mcp_service.mcp.show("srv1") is None


def test_the_log_gives_its_latest_entries(mcp_service, monkeypatch) -> None:
    """`rinari mcp logs` showed the oldest ones, and never what had just happened."""
    from typer.testing import CliRunner

    from rinari.cli.commands import mcp as command

    mcp = mcp_service.mcp
    for number in range(6):
        mcp._log_entry("srv1" if number % 2 else "other", "info", f"line {number}")
    assert [entry["message"] for entry in mcp.logs(limit=2)] == ["line 5", "line 4"]
    assert [entry["message"] for entry in mcp.logs("other", 2)] == ["line 4", "line 2"]
    assert len(mcp.logs()) == 6

    @contextlib.contextmanager
    def container(_ctx):
        yield mcp_service

    monkeypatch.setattr(command, "services", container)
    monkeypatch.setattr(command, "is_json", lambda _ctx: False)
    printed = CliRunner().invoke(command.app, ["logs", "--limit", "3"], catch_exceptions=False)
    # A log reads downwards: what happened last is the last line.
    assert [line[-6:] for line in printed.output.splitlines()] == ["line 3", "line 4", "line 5"]


def test_tool_calls_carry_a_progress_token() -> None:
    # Plan 0.4.0 #48: without a token, servers never send progress.
    from rinari.mcp.client import McpClient
    from rinari.mcp.transport import InProcessTransport

    seen: list[dict] = []

    def handler(frame: str) -> str | None:
        message = json.loads(frame)
        seen.append(message)
        if "id" not in message:
            return None
        if message["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {}}
        else:
            result = {"content": [{"type": "text", "text": "ok"}]}
        return json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})

    client = McpClient(InProcessTransport(handler))
    client.connect()
    client.call_tool("echo", {"x": 1})
    call = next(m for m in seen if m.get("method") == "tools/call")
    assert call["params"]["arguments"] == {"x": 1}
    assert str(call["params"]["_meta"]["progressToken"]).startswith("rinari-")


# ---------------------------------------------------------------------------
# 2026-12 review: a result's images, audio and files are not dropped
# ---------------------------------------------------------------------------


class _ContentServer(FakeMcpServer):
    """Answers every tools/call with the given content items."""

    def __init__(self, content: list[dict]):
        super().__init__([RO_TOOL])
        self.content = content

    def handle(self, frame: str) -> str | None:
        msg = json.loads(frame)
        if msg.get("method") != "tools/call":
            return super().handle(frame)
        result = {"content": self.content}
        return json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _png() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(out, "PNG")
    return out.getvalue()


def _mixed(png: bytes) -> list[dict]:
    return [
        {"type": "text", "text": "here it is"},
        {"type": "image", "data": _b64(png), "mimeType": "image/png"},
        {"type": "audio", "data": _b64(b"RIFF0000WAVEfmt "), "mimeType": "audio/wav"},
        {
            "type": "resource",
            "resource": {"uri": "file:///report.md", "mimeType": "text/markdown", "text": "# R"},
        },
        {
            "type": "resource",
            "resource": {
                "uri": "file:///data.bin",
                "mimeType": "application/octet-stream",
                "blob": _b64(b"\x00\x01\x02"),
            },
        },
        {
            "type": "resource_link",
            "uri": "file:///big.csv",
            "name": "big.csv",
            "mimeType": "text/csv",
        },
    ]


def _serve(mcp_service, content: list[dict]) -> None:
    mcp_service.mcp.add("srv1", ["e"])
    server = _ContentServer(content)
    mcp_service.mcp._transport_for = lambda row: InProcessTransport(server.handle)


def test_a_result_keeps_its_images_audio_and_files(mcp_service, tmp_path):
    png = _png()
    _serve(mcp_service, _mixed(png))
    tool = mcp_tool_definitions("srv1", [McpToolInfo.from_raw(RO_TOOL)])[0]
    result = tool.handler({}, make_ctx(tmp_path, mcp_service.mcp))
    assert result.ok, result.error
    items = result.data["content"]
    assert [item["type"] for item in items] == [
        "text",
        "image",
        "audio",
        "resource",
        "resource",
        "resource_link",
    ]
    image = items[1]
    assert image["mime_type"] == "image/png" and image["bytes"] == len(png)
    assert Path(image["artifact"].removeprefix("file://")).read_bytes() == png
    assert items[2]["artifact"] and items[2]["mime_type"] == "audio/wav"
    assert items[3] == {
        "type": "resource",
        "uri": "file:///report.md",
        "mime_type": "text/markdown",
        "text": "# R",
    }
    assert items[4]["uri"] == "file:///data.bin" and items[4]["bytes"] == 3
    assert Path(items[4]["artifact"].removeprefix("file://")).read_bytes() == b"\x00\x01\x02"
    assert items[5] == {
        "type": "resource_link",
        "uri": "file:///big.csv",
        "name": "big.csv",
        "mime_type": "text/csv",
    }
    # Kept as artifacts; the image also goes to the model, never as base64 text.
    assert [ref.kind for ref in result.artifacts] == ["image", "file", "file"]
    assert [ref.mime for ref in result.images] == ["image/png"]
    assert _b64(png) not in json.dumps(result.data)


def test_a_result_keeps_its_media_in_the_conversation_store(mcp_service, app_ctx, tmp_path):
    import dataclasses

    from rinari.artifacts.store import ArtifactStore

    png = _png()
    _serve(mcp_service, _mixed(png)[:2])
    tool = mcp_tool_definitions("srv1", [McpToolInfo.from_raw(RO_TOOL)])[0]
    ctx = dataclasses.replace(
        make_ctx(tmp_path, mcp_service.mcp), artifact_store=ArtifactStore(app_ctx)
    )
    result = tool.handler({}, ctx)
    assert result.ok, result.error
    uri = result.data["content"][1]["artifact"]
    assert uri.startswith("artifact://") and result.images[0].uri == uri
    assert result.images[0].path.read_bytes() == png


def test_a_caller_that_keeps_no_files_still_hears_what_came(mcp_service):
    png = _png()
    _serve(mcp_service, _mixed(png))
    payload = mcp_service.mcp.invoke("srv1", "read_thing", {})
    image = payload["content"][1]
    assert image["type"] == "image" and image["note"].startswith("not kept")
    assert image["bytes"] > 0 and "artifact" not in image
    assert payload["content"][3]["uri"] == "file:///report.md"


def test_a_result_with_too_many_files_names_the_rest(mcp_service, tmp_path):
    png = _png()
    _serve(mcp_service, [{"type": "image", "data": _b64(png), "mimeType": "image/png"}] * 10)
    tool = mcp_tool_definitions("srv1", [McpToolInfo.from_raw(RO_TOOL)])[0]
    result = tool.handler({}, make_ctx(tmp_path, mcp_service.mcp))
    items = result.data["content"]
    assert sum("artifact" in item for item in items) == 8
    assert all(item["note"].startswith("not kept") for item in items[8:])
    assert len(result.images) == 4
    # Kept but not looked at in this step: the result says so.
    assert "note" not in items[3]
    assert all(
        item["artifact"] and item["note"].startswith("kept as a file, not shown to you: past 4")
        for item in items[4:8]
    )


def _gif() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(out, "GIF")
    return out.getvalue()


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><rect/></svg>'


@pytest.mark.parametrize(
    ("mime", "make", "env", "why"),
    [
        ("image/gif", _gif, {}, "unsupported image format"),
        ("image/svg+xml", lambda: SVG, {}, "unsupported image format"),
        ("image/png", _png, {"RINARI_MEDIA_IMAGE_PIXELS": "10"}, "image exceeds pixel limit"),
        ("image/png", _png, {"RINARI_MEDIA_IMAGE_BYTES": "20"}, "image exceeds byte limit"),
    ],
    ids=["gif", "svg", "pixels", "bytes"],
)
def test_an_image_no_request_can_carry_stays_a_file_and_says_why(
    mcp_service, tmp_path, monkeypatch, mime, make, env, why
):
    """A connector's GIF, SVG or oversized image went to the model as it came:
    the next model call raised, and an oversized PNG, restored with the
    history, failed every later turn too (2026-12 review)."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    data = make()
    _serve(mcp_service, [{"type": "image", "data": _b64(data), "mimeType": mime}])
    tool = mcp_tool_definitions("srv1", [McpToolInfo.from_raw(RO_TOOL)])[0]
    result = tool.handler({}, make_ctx(tmp_path, mcp_service.mcp))
    assert result.ok, result.error
    item = result.data["content"][0]
    assert Path(item["artifact"].removeprefix("file://")).read_bytes() == data
    assert item["note"] == f"kept as a file, not shown to you: {why}"
    assert result.images == ()
    assert [ref.kind for ref in result.artifacts] == ["image"]
