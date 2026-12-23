"""Whose conversations another one reads (`rinari.sessions|session|turn|diary`).

The owner's are read by any; a Rinari Agency agent's, or team's, only by them.
These views used to show every conversation to every other one.
"""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import json
import types

import pytest

from rinari.agents.orchestrator import agent_session
from rinari.application import diary
from rinari.application.introspection import Introspection
from rinari.engine_protocol.owner_context import context_note
from rinari.shared.clock import now_iso
from rinari.storage.records import SessionEventRecord
from rinari.tools.native.context import context_pin
from rinari.tools.native.rinari_state import RinariStateHost, rinari_state_tools
from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _ok,
    _post,
    _team,
    server,
    services,
)


def _turn(services, session_id: str, asked: str) -> str:
    """One finished turn that asked for `asked`; its id."""
    turn_id = f"turn_{asked}"
    for kind, payload in (
        ("turn.started", {"message": f"do the {asked}"}),
        ("turn.completed", {"content": f"the {asked} is done"}),
    ):
        services.ctx.event_repo.insert(
            SessionEventRecord(
                id=f"evt_{asked}_{kind}",
                session_id=session_id,
                seq=0,
                type=kind,
                payload={"turn_id": turn_id, **payload},
                created_at=now_iso(services.ctx.clock),
                turn_id=turn_id,
            )
        )
    return turn_id


def _reads(services, reader: str, tool: str, **asked):
    """What the model gets from `tool` when it asks from the `reader` conversation."""
    tools = {t.name: t for t in rinari_state_tools(RinariStateHost(services))}
    return tools[f"rinari.{tool}"].handler(asked, types.SimpleNamespace(session_id=reader))


@pytest.fixture
def house(server, services):
    """Two chats of the owner, two agents and the post of each in a team of its own."""
    writer, editor, chef = (_agent(server, name) for name in ("Writer", "Editor", "Chef"))
    studio = _team(server, "Studio", [writer, editor])
    kitchen = _team(server, "Kitchen", [chef])

    def chat(title):
        made = _call(server, "session.create", {"chat": True, "title": title})
        return _ok(made)["session"]["id"]

    ids = types.SimpleNamespace(
        boat=chat("The boat"),
        chat=chat("Anything"),
        writer=writer["session_id"],
        chef=chef["session_id"],
        studio=_post(studio, writer),
        editors=_post(studio, editor),
        kitchen=_post(kitchen, chef),
    )
    ids.turns = {name: _turn(services, sid, name) for name, sid in vars(ids).items()}
    return ids


def _listed(services, house, reader: str, **asked) -> set[str]:
    names = {sid: name for name, sid in vars(house).items() if name != "turns"}
    result = _reads(services, reader, "sessions", limit=50, **asked)
    assert result.ok, result.error
    assert result.data["total"] == len(result.data["sessions"])
    return {names[row["id"]] for row in result.data["sessions"]}


def test_a_chat_finds_the_owners_conversations_and_no_agents(services, house) -> None:
    assert _listed(services, house, house.chat) == {"boat", "chat"}
    result = _reads(services, house.chat, "sessions")
    assert result.notes == ("searched the owner's conversations",)
    # Nor looked for by name.
    assert _listed(services, house, house.chat, query=house.writer) == set()


def test_an_agent_finds_the_owners_and_its_own(services, house) -> None:
    assert _listed(services, house, house.writer) == {"boat", "chat", "writer"}
    result = _reads(services, house.writer, "sessions")
    assert result.notes == ("searched the owner's and this agent's conversations",)


def test_in_its_post_an_agent_also_finds_its_teams(services, house) -> None:
    found = _listed(services, house, house.studio)
    assert found == {"boat", "chat", "writer", "studio", "editors"}


def test_presencia_finds_all_the_owners_and_no_agents(server, services, house) -> None:
    presence = _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]
    house.presence = presence
    assert _listed(services, house, presence) == {"boat", "chat", "presence"}
    assert not _reads(services, presence, "session", session_id=house.writer).ok


@pytest.mark.parametrize("reader", ["chat", "chef", "kitchen"])
def test_what_an_agent_did_is_read_by_no_other(services, house, reader) -> None:
    for asked in (
        _reads(services, getattr(house, reader), "session", session_id=house.writer),
        _reads(services, getattr(house, reader), "turn", turn_id=house.turns["writer"]),
        _reads(
            services,
            getattr(house, reader),
            "turn",
            turn_id=house.turns["writer"],
            session_id=house.writer,
        ),
        _reads(services, getattr(house, reader), "session", session_id=house.studio),
    ):
        assert not asked.ok
        assert asked.error.code.value == "PERMISSION_DENIED"
        assert "only they read it" in asked.error.message
        assert "Writer" not in asked.error.message


def test_an_agent_and_its_team_read_their_own(services, house) -> None:
    own = _reads(services, house.writer, "session", session_id="current")
    assert own.data["session"]["id"] == house.writer
    assert own.data["turns"][0]["answer"] == "the writer is done"
    teammates = _reads(services, house.studio, "turn", turn_id=house.turns["editors"])
    assert teammates.data["answer"] == "the editors is done"
    assert _reads(services, house.writer, "session", session_id=house.boat).ok


def test_a_subagent_reads_as_the_conversation_it_works_for(services, house) -> None:
    """It works by an id of its own, which is no conversation's."""
    subagent = agent_session(house.writer, "agt_001")
    own = _reads(services, subagent, "session", session_id="current")
    assert own.ok, own.error
    assert own.data["session"]["id"] == house.writer
    assert _listed(services, house, subagent) == {"boat", "chat", "writer"}
    of_the_chat = agent_session(house.chat, "agt_001")
    assert not _reads(services, of_the_chat, "session", session_id=house.writer).ok


def test_the_owner_reads_them_all(services, house) -> None:
    view = Introspection(services)
    listed = {row["id"] for row in view.sessions(limit=50)["sessions"]}
    everyone = {sid for name, sid in vars(house).items() if name != "turns"}
    assert everyone <= listed
    for session_id in everyone:
        assert view.session(session_id)["session"]["id"] == session_id


def test_the_diary_tells_what_the_owners_chats_did_and_no_agents(services, house) -> None:
    def told(**asked):
        result = _reads(services, house.chat, "diary", **asked)
        assert result.ok, result.error
        return {chat["session_id"] for day in result.data["days"] for chat in day["chats"]}

    assert told(day="today") == {house.boat, house.chat}
    assert _reads(services, house.chat, "diary", query="writer").data["days"] == []
    # A day kept before this told them too.
    day = diary.parse_day("yesterday", services.ctx).isoformat()
    chats = [
        {"session_id": sid, "title": None, "turns": 1, "moments": []}
        for sid in (house.boat, house.writer)
    ]
    services.ctx.db.execute(
        "INSERT INTO presence_diary(day, entry_json, created_at) VALUES (?, ?, ?)",
        [
            day,
            json.dumps({"day": day, "weekday": "", "chats": chats, "alone": []}),
            now_iso(services.ctx.clock),
        ],
    )
    assert told(day="yesterday") == {house.boat}


def test_the_open_chat_of_an_agent_is_not_offered_to_read(server, services, house) -> None:
    """The owner has it in front of them; the model could not open it."""
    presence = _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]
    note = context_note(services, server._turns, presence, {"session_id": house.writer})
    assert house.writer in note and "rinari.session" not in note
    assert "ask the owner" in note
    of_the_owner = context_note(services, server._turns, presence, {"session_id": house.boat})
    assert "read it with rinari.session" in of_the_owner


def test_a_conversation_pins_only_its_artifacts_and_its_mothers(server, services) -> None:
    chat = lambda: _ok(_call(server, "session.create", {"chat": True}))["session"]["id"]  # noqa: E731
    mother, other, child = chat(), chat(), chat()
    services.ctx.session_repo.set_lineage(child, mother, "child", None)
    branch = services.sessions.fork(mother).session.id
    helper = agent_session(mother, "agt_001")

    def pins(who: str, whose: str) -> str:
        ctx = types.SimpleNamespace(context_retrieval=services.retrieval, session_id=who)
        result = context_pin({"source": "artifact", "ref": f"artifact://{whose}/notes/plan"}, ctx)
        return "pinned" if result.ok else result.error.code.value

    for who, whose in ((mother, mother), (mother, helper), (helper, mother), (child, mother)):
        assert pins(who, whose) == "pinned", (who, whose)
    for who, whose in ((other, mother), (mother, child), (branch, mother), (other, helper)):
        assert pins(who, whose) == "PERMISSION_DENIED", (who, whose)
    assert services.retrieval.list_pins(other) == []
