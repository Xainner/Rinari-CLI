"""Saved names that come out as one group: only the tools that collide are renamed."""

from __future__ import annotations

import pytest

from rinari.tools.index import connected_index
from rinari.tools.registry import ToolRegistry
from tests.unit.test_mcp_background import FakeServer, services  # noqa: F401


def _tool(name: str) -> dict:
    return {"name": name, "inputSchema": {"type": "object"}}


@pytest.mark.parametrize("first", ["my server", "my_server"])
def test_only_the_colliding_tools_are_marked(services, first) -> None:  # noqa: F811
    fakes = {
        "my server": FakeServer([_tool("search"), _tool("beta")]),
        "my_server": FakeServer([_tool("search"), _tool("gamma")]),
    }
    for name in fakes:  # "my server" is the older one
        services.mcp.add(name, ["x"])
    services.mcp._transport_for = lambda row: fakes[row["name"]].transport()
    registry = ToolRegistry()
    services.mcp.follow(registry)
    services.mcp.connect(first)
    services.mcp.connect(next(name for name in fakes if name != first))

    owners = {
        name: registry.get(name).manifest["server"]
        for name in registry.names()
        if name.startswith("mcp.")
    }
    assert owners.pop("mcp.my_server.search") == "my server"
    assert owners.pop("mcp.my_server.beta") == "my server"
    assert owners.pop("mcp.my_server.gamma") == "my_server"
    ((marked, server),) = owners.items()
    assert marked.startswith("mcp.my_server.search_") and server == "my_server"

    index = connected_index(registry, services.mcp)
    assert "beta" in index and "gamma" in index
