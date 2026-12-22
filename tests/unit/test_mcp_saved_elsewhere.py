"""A connector edited or removed while the Engine runs stops being the old one."""

from __future__ import annotations

from rinari.tools.registry import ToolRegistry
from tests.unit.test_mcp_background import (  # noqa: F401
    _status,
    engine_services,
    server,
    services,
    wait_for,
)
from tests.unit.test_mcp_server_scope import CountingServer, _ask, project  # noqa: F401


def _connected(services, fake):  # noqa: F811
    services.mcp.add("notes", ["fake"])
    services.mcp._transport_for = fake.transport
    services.mcp.start(None)
    assert wait_for(lambda: _status(services, "notes") == "connected")
    registry = ToolRegistry()
    services.mcp.follow(registry)
    assert registry.names()
    return registry


def test_removed_by_another_process(services) -> None:  # noqa: F811
    registry = _connected(services, CountingServer())
    client = services.mcp._clients["notes"]
    services.ctx.mcp_server_repo.delete("notes", "global")

    services.mcp.start(None)

    assert not client.connected and not registry.names()
    assert services.mcp.standing("notes") is None


def test_edited_by_another_process(services) -> None:  # noqa: F811
    _connected(services, CountingServer())
    old = services.mcp._clients["notes"]
    services.mcp.start(None)
    assert services.mcp._clients["notes"] is old  # nothing changed, nothing restarts

    row = services.mcp.show("notes")
    services.ctx.mcp_server_repo._db.execute(
        "UPDATE mcp_servers SET command = 'other' WHERE id = ?", (row["id"],)
    )
    services.mcp.start(None)

    assert not old.connected
    assert wait_for(lambda: _status(services, "notes") == "connected")
    assert services.mcp._clients["notes"] is not old


def test_an_edited_projects_server_connects_again(server, engine_services, project) -> None:  # noqa: F811
    mcp = engine_services.mcp
    mcp.add("notes", ["fake"], scope="project", project_root=project)
    mcp._transport_for = CountingServer().transport
    mcp.start_background()
    mcp.start(project)
    assert wait_for(lambda: _status(engine_services, "notes") == "connected")

    _ask(server, "mcp.update", name="notes", scope="project", command=["other"])

    assert wait_for(lambda: _status(engine_services, "notes") == "connected")
