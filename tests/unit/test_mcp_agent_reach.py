"""Whose connectors' resources a conversation reads (Rinari Agency, connectors C8).

Deterministic: in-memory servers, a temporary RINARI_HOME (app_ctx), no network.
"""

# ruff: noqa: F811
from __future__ import annotations

import dataclasses

import pytest

from rinari.agents.orchestrator import agent_session
from rinari.mcp.resources import resource_tools

from .test_agency import _call, _ok, server, services  # noqa: F401
from .test_mcp_background import FakeServer
from .test_mcp_runtime import make_ctx

NOT_ITS_OWN = "is not one of this conversation's connectors"


@pytest.fixture
def chats(server, services) -> dict[str, str]:
    """`notes` is a connector of Ana's, `mail` an account of Otto's, `vault` nobody's."""
    fakes = {
        name: FakeServer(resources=[{"uri": f"{name}://1", "name": name}])
        for name in ("notes", "vault", "mail")
    }
    services.mcp._transport_for = lambda row: fakes[row["name"]].transport()
    for name in fakes:
        services.mcp.add(name, ["fake"])

    def agent(name: str, *connectors: str) -> dict:
        card = {"name": name, "connectors": list(connectors)}
        return _ok(_call(server, "agency.agent.create", {"agent": card}))["agent"]

    ana, otto = agent("Ana", "notes"), agent("Otto")
    services.ctx.mcp_server_repo.set_owner("mail", "global", f"agent:{otto['id']}")
    for name in fakes:
        services.mcp.connect(name)
    owner = _ok(_call(server, "session.create", {"chat": True}))["session"]
    return {"ana": ana["session_id"], "otto": otto["session_id"], "owner": owner["id"]}


class Reader:
    """The two resource tools, called from a conversation or a sub-agent of it."""

    def __init__(self, services, tmp_path) -> None:
        self._listing, self._reading = resource_tools()
        self._ctx = make_ctx(tmp_path, services.mcp)

    def _ask(self, tool, session_id: str, **arguments):
        return tool.handler(arguments, dataclasses.replace(self._ctx, session_id=session_id))

    def listed(self, session_id: str) -> list[str]:
        """The connectors whose resources it is shown."""
        return [row["server"] for row in self._ask(self._listing, session_id).data["servers"]]

    def refused(self, session_id: str, name: str) -> str | None:
        """Why it cannot list or read the resources of one it names, or None."""
        lists = self._ask(self._listing, session_id, server=name)
        reads = self._ask(self._reading, session_id, server=name, uri=f"{name}://1")
        assert lists.ok is reads.ok
        if reads.ok:
            return None
        assert lists.error.message == reads.error.message
        return reads.error.message


@pytest.fixture
def reader(services, tmp_path) -> Reader:
    return Reader(services, tmp_path)


def test_a_sub_agent_reads_what_its_conversation_does_and_no_more(chats, reader) -> None:
    """Its id is no saved conversation's, so it was taken for one of the owner's, and
    any conversation read an agent's own account by naming it."""
    for who, mine in (("ana", ["notes"]), ("otto", ["mail"]), ("owner", ["notes", "vault"])):
        helper = agent_session(chats[who], "agt_001")
        for session_id in (chats[who], helper, agent_session(helper, "agt_002")):
            assert reader.listed(session_id) == mine
            for name in ("mail", "notes", "vault"):
                why = reader.refused(session_id, name)
                assert why is None if name in mine else NOT_ITS_OWN in why


def test_one_of_its_connectors_that_is_off_is_said_to_be_off(services, chats, reader) -> None:
    """An agent was told that it was not one of its connectors."""
    services.mcp.disable("notes")
    for session_id in (chats["ana"], agent_session(chats["ana"], "agt_001")):
        why = reader.refused(session_id, "notes")
        assert "turned off" in why and NOT_ITS_OWN not in why
