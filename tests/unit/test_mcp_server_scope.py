# ruff: noqa: F811 - the fixtures are imported by name
"""A project's connector is turned on and off like a global one (`mcp_server_scope_v1`).

Deterministic: in-memory servers, a temporary RINARI_HOME (app_ctx), no network.
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace

import pytest

from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.tools.registry import ToolRegistry

from .test_mcp_background import (  # noqa: F401 - fixtures
    FakeServer,
    _req,
    _status,
    engine_services,
    server,
    services,
    wait_for,
)

READ = "mcp.notes.read_thing"


class CountingServer(FakeServer):
    """Counts what reaches it."""

    def __init__(self) -> None:
        super().__init__()
        self.called = 0

    def handle(self, frame: str) -> str | None:
        self.called += json.loads(frame).get("method") == "tools/call"
        return super().handle(frame)


@pytest.fixture
def project(services, tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    services.trust.add(folder)
    return folder


_IDS = itertools.count()


def _ask(server, method: str, **params):
    return server.handle_line(_req(f"q{next(_IDS)}", method, params))


def _row(server, scope: str) -> dict:
    listed = _ask(server, "mcp.list")["result"]["servers"]
    return next(row for row in listed if row["scope"] == scope)


def test_a_projects_server_is_turned_off_in_every_conversation_and_on_again(
    server, engine_services, project
) -> None:
    assert CAPABILITIES["mcp_server_scope_v1"] is True
    mcp = engine_services.mcp
    fake = CountingServer()
    mcp.add("notes", ["fake"], scope="project", project_root=project)
    mcp._transport_for = fake.transport
    mcp.start_background()
    mcp.start(project)
    assert wait_for(lambda: _status(engine_services, "notes") == "connected")
    first, second = ToolRegistry(), ToolRegistry()
    mcp.follow(first, project)
    mcp.follow(second, project)
    given = first.get(READ)  # what a sub-agent keeps: its registry is a copy
    assert given is not None and second.get(READ) is not None

    # Without the scope it is a global server's, as before.
    assert _ask(server, "mcp.disable", name="notes")["error"]["code"] == "NOT_FOUND"
    assert _row(server, "project")["enabled"] is True

    off = _ask(server, "mcp.disable", name="notes", scope="project")["result"]["server"]
    assert (off["enabled"], off["status"], off["connected"]) == (False, "disabled", False)
    assert _row(server, "project")["status"] == "disabled"
    assert first.get(READ) is None and second.get(READ) is None
    assert fake.transports[0]._closed
    refused = given.handler({}, SimpleNamespace(mcp=mcp, project_root=project))
    assert not refused.ok and refused.error.details == {"hint": "server_disabled"}
    assert fake.called == 0

    on = _ask(server, "mcp.enable", name="notes", scope="project")["result"]["server"]
    assert on["enabled"] is True and on["status"] in ("connecting", "connected")
    # At once, as a global one: nobody has to open the project first.
    assert wait_for(lambda: first.get(READ) is not None and second.get(READ) is not None)
    assert _status(engine_services, "notes") == "connected"


def test_the_folder_says_which_projects_server_it_is(
    server, engine_services, project, tmp_path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    engine_services.mcp.add("notes", ["fake"], scope="project", project_root=project)
    for method in ("mcp.disable", "mcp.enable", "mcp.get", "mcp.remove"):
        refused = _ask(server, method, name="notes", scope="project", path=str(other))
        assert refused["error"]["code"] == "NOT_FOUND"
    assert _ask(server, "mcp.disable", name="notes", scope="team")["error"]["code"] == (
        "INVALID_PARAMS"
    )
    assert _ask(server, "mcp.disable", name="notes", path="")["error"]["code"] == "INVALID_PARAMS"
    assert _row(server, "project")["enabled"] is True

    off = _ask(server, "mcp.disable", name="notes", path=str(project))["result"]["server"]
    assert off["scope"] == "project" and off["enabled"] is False
    edited = _ask(server, "mcp.update", name="notes", path=str(project), command=["other"])
    assert edited["result"]["server"]["argv"] == ["other"]
    assert _ask(server, "mcp.get", name="notes", path=str(project))["result"]["server"] == (
        _row(server, "project")
    )
    assert _ask(server, "mcp.remove", name="notes", path=str(project))["ok"] is True
    assert _ask(server, "mcp.list")["result"]["servers"] == []


def test_a_server_turned_off_in_a_terminal_leaves_the_open_app_from_the_next_turn(
    services,
) -> None:
    """The app only changed its state: the conversations kept its tools."""
    fake = FakeServer()
    services.mcp.add("notes", ["fake"])
    services.mcp._transport_for = fake.transport
    services.mcp.connect("notes")
    registry = ToolRegistry()
    services.mcp.follow(registry)
    assert registry.get(READ) is not None

    services.ctx.mcp_server_repo.set_enabled("notes", "global", False, "2026-01-01T00:00:00Z")
    services.mcp.start(None)  # what the next turn does
    assert _status(services, "notes") == "disabled"
    assert registry.get(READ) is None and fake.transports[0]._closed


def test_a_projects_server_is_tested_and_reconnected_from_settings(
    server, engine_services, project
) -> None:
    """Both answered «the project is not trusted» of a folder that was."""
    mcp = engine_services.mcp
    fake = FakeServer()
    mcp.add("notes", ["fake"], scope="project", project_root=project)
    mcp._transport_for = fake.transport
    mcp._transport_from_draft = lambda draft, server_id=None: fake.transport()
    assert _ask(server, "mcp.test", name="notes")["result"]["test"]["ok"] is True
    _ask(server, "mcp.reconnect", name="notes")
    assert wait_for(lambda: _status(engine_services, "notes") == "connected")

    engine_services.trust.remove(project)
    refused = _ask(server, "mcp.test", name="notes")["result"]["test"]
    assert refused["hint"] == "project_not_trusted"


def test_the_terminal_turns_a_projects_server_on_and_off(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from rinari.cli.main import app
    from rinari.shared.paths import ENV_HOME

    monkeypatch.setenv(ENV_HOME, str(tmp_path / "cli-home"))
    monkeypatch.setenv("RINARI_KEYRING", "0")
    monkeypatch.chdir(tmp_path)

    def call(*args: str):
        return CliRunner().invoke(app, ["mcp", *args], catch_exceptions=False)

    def enabled() -> str:
        return call("list").output.splitlines()[-1].split()[3]

    assert call("add", "notes", "--scope", "project", "--", "fake").exit_code == 0
    assert call("disable", "notes").exit_code != 0 and enabled() == "yes"
    assert call("disable", "notes", "--scope", "team").exit_code != 0 and enabled() == "yes"
    assert call("disable", "notes", "--scope", "project").exit_code == 0 and enabled() == "no"
    assert call("enable", "notes", "--project", str(tmp_path)).exit_code == 0
    assert enabled() == "yes"
