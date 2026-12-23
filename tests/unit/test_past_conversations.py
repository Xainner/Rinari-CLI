"""What a conversation finds of the past ones (memory.recall scope=episodic).

Its project's or, without one, only those without one: a chat without a project
used to search every project's, and Rinari Agency's too. The owner's Presencia
reaches all of the owner's.
"""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import types
from pathlib import Path

import pytest

from rinari.agents.orchestrator import agent_session
from rinari.tools.native.memory import memory_episodic, memory_recall
from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _ok,
    _post,
    _team,
    server,
    services,
)


def _in(server, session_id: str, project: Path | None = None):
    return types.SimpleNamespace(
        memory=server._services.memory,
        session_id=session_id,
        kind="PROJECT" if project else "CHAT",
        project_root=project,
    )


def _noted(server, session_id: str, summary: str, project: Path | None = None) -> None:
    assert memory_episodic({"summary": summary}, _in(server, session_id, project)).ok


def _found(server, session_id: str, project: Path | None = None, **asked):
    result = memory_recall({"scope": "episodic", **asked}, _in(server, session_id, project))
    assert result.ok, result.error
    return {row["summary"] for row in result.data["records"]}, "; ".join(result.notes)


def _chat(server) -> str:
    return _ok(_call(server, "session.create", {"chat": True}))["session"]["id"]


@pytest.fixture
def owners(server, tmp_path):
    """Two chats of the owner, without a project, and one in each of two projects."""
    shop, blog = tmp_path / "shop", tmp_path / "blog"
    shop.mkdir()
    blog.mkdir()
    _noted(server, _chat(server), "Chose a name for the boat")
    _noted(server, _chat(server), "Fixed the checkout", shop)
    _noted(server, _chat(server), "Moved the posts", blog)
    return types.SimpleNamespace(chat=_chat(server), shop=shop, blog=blog)


def test_a_chat_without_a_project_finds_only_those_without_one(server, owners) -> None:
    found, note = _found(server, owners.chat)
    assert found == {"Chose a name for the boat"}
    assert note == (
        "searched the owner's past conversations without a project only; "
        "a project's are found from inside it"
    )
    # Asked by name, another project's still does not come out.
    assert _found(server, owners.chat, query="checkout")[0] == set()


def test_in_a_project_only_its_own_are_found(server, owners) -> None:
    found, note = _found(server, owners.chat, owners.shop)
    assert found == {"Fixed the checkout"}
    assert note == "searched the owner's past conversations of this project only"


def test_presencia_reaches_every_one_of_the_owners(server, owners) -> None:
    _noted(server, _agent(server, "Writer")["session_id"], "Wrote a story")
    presence = _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]
    found, note = _found(server, presence)
    assert found == {"Chose a name for the boat", "Fixed the checkout", "Moved the posts"}
    assert note == "searched the owner's past conversations with or without a project"
    # A subagent of hers looks for her.
    assert _found(server, agent_session(presence, "agt_001"))[0] == found


def test_an_agents_and_a_teams_are_only_theirs(server) -> None:
    writer, editor, chef = (_agent(server, name) for name in ("Writer", "Editor", "Chef"))
    studio = _team(server, "Studio", [writer, editor])
    kitchen = _team(server, "Kitchen", [chef, writer])
    chat = _chat(server)
    _noted(server, chat, "Of the owner")
    _noted(server, writer["session_id"], "Of the writer")
    _noted(server, chef["session_id"], "Of the chef")
    _noted(server, _post(studio, writer), "Of the studio")
    _noted(server, _post(kitchen, chef), "Of the kitchen")

    assert _found(server, chat)[0] == {"Of the owner"}
    assert _found(server, writer["session_id"]) == (
        {"Of the owner", "Of the writer"},
        "searched the owner's and this agent's past conversations without a project only; "
        "a project's are found from inside it",
    )
    found, note = _found(server, _post(studio, editor))
    assert found == {"Of the owner", "Of the studio"}
    assert note.startswith("searched the owner's, this agent's and this team's past conversations")
    # The same agent in another team: that team's and its own, not the first one's.
    kitchens = _found(server, _post(kitchen, writer))[0]
    assert kitchens == {"Of the owner", "Of the writer", "Of the kitchen"}


def test_what_a_subagent_noted_is_of_the_conversation_it_works_for(server) -> None:
    """It works by an id of its own, which is no conversation's."""
    chat, writer = _chat(server), _agent(server, "Writer")["session_id"]
    _noted(server, agent_session(chat, "agt_001"), "Of the owner")
    _noted(server, agent_session(writer, "agt_001"), "Of the writer")
    assert _found(server, chat)[0] == {"Of the owner"}
    assert _found(server, agent_session(writer, "agt_002"))[0] == {"Of the owner", "Of the writer"}


def test_what_a_deleted_conversation_left_is_not_found(server) -> None:
    """Whose it was can no longer be told: it may have been an agent's."""
    _noted(server, "ses_gone", "Left behind")
    chat = _chat(server)
    _noted(server, chat, "Still here")
    assert _found(server, chat)[0] == {"Still here"}


def test_as_many_as_asked_for_come_back_whatever_was_left_out(server) -> None:
    chat, writer = _chat(server), _agent(server, "Writer")["session_id"]
    for index in range(4):
        _noted(server, chat, f"Recipe {index}")
        _noted(server, writer, f"Story {index}")
    assert _found(server, chat, limit=3)[0] == {"Recipe 3", "Recipe 2", "Recipe 1"}


def test_a_conversation_takes_its_past_turns_with_it_when_it_moves(server, owners) -> None:
    sessions, moved, other = server._services.sessions, _chat(server), _chat(server)
    _noted(server, moved, "Closed the tax plan")
    _noted(server, agent_session(moved, "agt_001"), "Read the tax forms")
    taxes = {"Closed the tax plan", "Read the tax forms"}

    for root in (owners.shop, owners.blog, None):
        project = sessions._projects.upsert(root).id if root else None
        sessions.move(moved, project)

        assert _found(server, moved, root, query="tax")[0] == taxes
        if root is not None:
            assert _found(server, other, query="tax")[0] == set()
    assert _found(server, other, query="tax")[0] == taxes


def test_a_promoted_chat_takes_its_past_turns_to_its_project(server, owners, tmp_path) -> None:
    moved, other, root = _chat(server), _chat(server), tmp_path / "taxes"
    root.mkdir()
    _noted(server, moved, "Closed the tax plan")

    server._services.sessions.promote(moved, root)

    assert _found(server, moved, root.resolve(), query="tax")[0] == {"Closed the tax plan"}
    assert _found(server, other, query="tax")[0] == set()
