# ruff: noqa: F811 - the fixtures are imported by name
"""What a connector's list of tools is, said instead of taken for whole (`mcp_catalog_state_v1`).

Deterministic: in-memory servers, a temporary RINARI_HOME (app_ctx), no network.
"""

from __future__ import annotations

import json

import pytest

from rinari.engine_protocol.mcp_tools import McpToolMethods
from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.mcp.client import MAX_LIST_PAGES, McpClient
from rinari.mcp.transport import InProcessTransport
from rinari.tools.index import connected_index
from rinari.tools.registry import ToolRegistry

from .test_mcp_background import FakeServer, services  # noqa: F401 - fixture


class PagedServer(FakeServer):
    """Gives its lists one item a page. `next_cursor(page)` is what each page ends with."""

    def __init__(self, next_cursor) -> None:
        super().__init__(resources=[])
        self.next_cursor = next_cursor
        self.asked: list[str | None] = []

    def handle(self, frame: str) -> str | None:
        message = json.loads(frame)
        kind, _, verb = str(message.get("method")).partition("/")
        if verb != "list":
            answer = super().handle(frame)
            if kind == "initialize":
                answer = answer.replace('"resources": {}', '"resources": {}, "prompts": {}')
            return answer
        cursor = (message.get("params") or {}).get("cursor")
        self.asked.append(cursor)
        page = int(cursor.removeprefix("p")) if cursor else 1
        item = {"uri" if kind == "resources" else "name": f"{kind}_{page}"}
        result = {kind: [item], "nextCursor": self.next_cursor(page)}
        return json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})


def _in_circles(page: int) -> str:
    """After the third page, the second again."""
    return f"p{page + 1}" if page < 3 else "p2"


CASES = pytest.mark.parametrize(
    ("next_cursor", "partial"),
    [
        (lambda page: f"p{page + 1}" if page < 3 else None, None),
        (_in_circles, "repeated_cursor"),
        (lambda page: f"p{page + 1}", "page_limit"),
    ],
    ids=["whole", "circles", "endless"],
)


@CASES
def test_a_list_that_goes_in_circles_or_has_no_end_says_it_is_not_whole(
    next_cursor, partial
) -> None:
    """Fifty pages were read, over and over the same ones, and passed for the whole list."""
    server = PagedServer(next_cursor)
    client = McpClient(InProcessTransport(server.handle))
    client.connect()
    pages = MAX_LIST_PAGES if partial == "page_limit" else 3
    for listing in (client.list_tools, client.list_resources, client.list_prompts):
        server.asked.clear()
        items = listing()
        assert server.asked == [None, *(f"p{n}" for n in range(2, pages + 1))]
        assert len(items) == pages
        assert getattr(items, "partial", "taken for whole") == partial


@CASES
def test_a_connector_whose_list_is_not_whole_is_shown_so(services, next_cursor, partial) -> None:
    from types import SimpleNamespace

    from rinari.mcp.resources import RESOURCES_LIST

    assert CAPABILITIES["mcp_catalog_state_v1"] is True
    mcp = services.mcp
    server = PagedServer(next_cursor)
    mcp.add("tracker", ["fake"])
    mcp._transport_for = server.transport
    mcp._transport_from_draft = lambda draft, server_id=None: server.transport()
    row = mcp.show("tracker")
    assert mcp.status(row)["connection"]["catalog"] is None  # nothing read yet
    registry = ToolRegistry()
    mcp.follow(registry)
    mcp.connect("tracker")

    assert mcp.status(row)["connection"]["catalog"]["partial"] == partial
    listed = McpToolMethods(services).list({"name": "tracker"})["server"]
    assert listed["catalog"]["partial"] == partial
    tested = mcp.test("tracker")
    assert tested["partial"] == (
        {} if partial is None else dict.fromkeys(("tools", "resources", "prompts"), partial)
    )
    said = "Some of its tools may be missing here"
    assert (said in connected_index(registry, mcp)) is (partial is not None)
    assert any(said in entry["message"] for entry in mcp.logs()) is (partial is not None)
    resources = registry.get(RESOURCES_LIST).handler({}, SimpleNamespace(mcp=mcp, session_id=None))
    assert ("incomplete" in resources.data["servers"][0]) is (partial is not None)
    # Turned off, there is no list to speak of.
    mcp.disable("tracker")
    assert mcp.status(mcp.show("tracker"))["connection"]["catalog"] is None


def test_a_tool_on_a_repeated_page_is_one_tool(services) -> None:
    server = FakeServer()
    server.tools = [*server.tools, {**server.tools[0], "description": "Read it"}]
    services.mcp.add("tracker", ["fake"])
    services.mcp._transport_for = server.transport
    services.mcp.connect("tracker")
    assert services.mcp.status(services.mcp.show("tracker"))["connection"]["tools"] == 1
    assert [t.description for t in services.mcp.known_tools("tracker")] == ["Read it"]


def test_the_terminal_says_a_list_is_not_whole(services, monkeypatch) -> None:
    import contextlib

    from typer.testing import CliRunner

    from rinari.cli.commands import mcp as command

    server = PagedServer(_in_circles)
    services.mcp.add("tracker", ["fake"])
    services.mcp._transport_for = server.transport
    services.mcp._transport_from_draft = lambda draft, server_id=None: server.transport()

    @contextlib.contextmanager
    def container(_ctx):
        yield services

    monkeypatch.setattr(command, "services", container)
    monkeypatch.setattr(command, "is_json", lambda _ctx: False)
    for what in ("tools", "resources", "prompts"):
        shown = CliRunner().invoke(command.app, [what, "tracker"], catch_exceptions=False)
        assert f"Some of its {what} may be missing here" in shown.output
    assert "may be missing" in CliRunner().invoke(command.app, ["test", "tracker"]).output
