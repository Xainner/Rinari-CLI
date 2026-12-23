# ruff: noqa: F811 - the turn fixtures are imported by name
"""What the owner had forgotten is in nothing that reads the conversation later.

Real turns of both kinds: the app's, whose events carry a turn id next to the
runtime's own, which do not, and the terminal's, which only writes the latter.
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from rinari.application import diary
from rinari.application.introspection import Introspection
from rinari.cli import agent_runtime
from rinari.cli.session_export import export_session, import_session
from rinari.engine_protocol.review_export import review_files
from rinari.memory.forgotten import readable
from rinari.models.types import ModelResponse, StopReason, ToolCall
from tests.unit.test_engine_turns import (  # noqa: F401 - fixtures
    FakeModel,
    _collect_until,
    _req,
    server,
    services,
)

FORGOTTEN = "Prefiero que nadie sepa lo del diagnóstico"
WORD = "diagnóstico"
KEPT = "entrega el informe"


def _replies(text: str) -> list[ModelResponse]:
    call = ToolCall("c1", "search.grep", {"pattern": text.split()[-1], "path": "."})
    return [
        ModelResponse(content=f"Busco: {text}", tool_calls=(call,)),
        ModelResponse(content=f"Anotado: {text}", stop_reason=StopReason.END_TURN),
    ]


@pytest.fixture
def terminal(app_ctx, tmp_path):
    """A terminal conversation of three turns; the second is the one to forget."""
    from tests.unit.test_tool_list_session import _session

    services, record = _session(app_ctx, tmp_path)
    name = services.sessions.name_from_first_message
    # The runtime's own provisional title: no model names it.
    services.sessions.name_from_first_message = lambda ref, message, **kw: name(
        ref, message, had_messages=kw.get("had_messages")
    )
    return services, record


def _say(services, record, *messages: str) -> None:
    session = agent_runtime.build_agent_session(services, record, interactive=False)
    for message in messages:
        session.loop._provider = FakeModel(scripted=_replies(message))
        agent_runtime.run_turn(session, message)
    session.end()


def _forget(services, session_id: str, text: str) -> None:
    row = next(m for m in services.ctx.message_repo.list(session_id) if text in (m.content or ""))
    assert row.role == "user"
    services.memory.repo.source_suppression_insert(session_id, row.id, services.memory._now())


def _everything(services, session_id: str) -> dict[str, str]:
    whole = review_files(services, {"session_id": session_id})
    quiet = review_files(services, {"session_id": session_id, "include_messages": False})
    return {
        "document": json.dumps(export_session(services, session_id), ensure_ascii=False),
        **whole,
        **{f"{name} (no text)": text for name, text in quiet.items()},
    }


def test_a_terminal_turn_leaves_whole(terminal) -> None:
    services, record = terminal
    _say(services, record, "hola", FORGOTTEN, KEPT)
    events = services.ctx.event_repo.list(record.id)
    assert all(event.turn_id is None for event in events)
    assert WORD in json.dumps([event.payload for event in events], ensure_ascii=False)

    _forget(services, record.id, FORGOTTEN)
    for name, text in _everything(services, record.id).items():
        assert WORD not in text, name
    document = export_session(services, record.id)
    said = [m["content"] for m in document["messages"] if m["role"] == "user" and not m["origin"]]
    assert said == ["hola", KEPT]
    # The other two turns keep every event they had.
    started = [
        e["payload"]["preview"] for e in document["events"] if e["type"] == "AgentTurnStarted"
    ]
    assert started == ["hola", KEPT]
    of = [e.type for e in events]
    kinds = [e["type"] for e in document["events"]]
    for kind in ("ModelInvoked", "ToolRequested", "AgentTurnCompleted"):
        assert kinds.count(kind) == of.count(kind) * 2 // 3, kind


def test_the_same_words_twice_are_told_by_their_time(terminal) -> None:
    """«Dale» forgotten once is not the other «dale»."""
    services, record = terminal
    _say(services, record, "hola", "dale", KEPT, "dale")
    _forget(services, record.id, "dale")
    document = export_session(services, record.id)
    started = [
        e["payload"]["preview"] for e in document["events"] if e["type"] == "AgentTurnStarted"
    ]
    assert started == ["hola", KEPT, "dale"]
    [last] = [e for e in document["events"] if e["payload"].get("preview") == "dale"]
    stored = [
        e.seq for e in services.ctx.event_repo.list(record.id) if e.type == "AgentTurnStarted"
    ]
    assert last["seq"] == stored[-1]


def test_an_automatic_title_made_from_it_leaves_too(terminal) -> None:
    services, record = terminal
    _say(services, record, FORGOTTEN, KEPT)
    title = services.sessions.show(record.id).title
    assert WORD in title
    _forget(services, record.id, FORGOTTEN)
    for name, text in _everything(services, record.id).items():
        assert WORD not in text, name
    assert export_session(services, record.id)["session"]["title"] is None

    # The owner's own title is not the runtime's to hide.
    services.sessions.rename(record.id, "Papeles")
    assert export_session(services, record.id)["session"]["title"] == "Papeles"


def test_a_title_given_before_it_stays(terminal) -> None:
    services, record = terminal
    _say(services, record, KEPT)
    title = services.sessions.show(record.id).title
    _say(services, record, "hola", FORGOTTEN)
    _forget(services, record.id, FORGOTTEN)
    assert export_session(services, record.id)["session"]["title"] == title


def test_logs_export_leaves_it_out(terminal, tmp_path, monkeypatch) -> None:
    from rinari.cli.commands import logs

    services, record = terminal
    _say(services, record, "hola", FORGOTTEN)
    _forget(services, record.id, FORGOTTEN)

    class _Open:
        def __enter__(self):
            return services

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(logs, "services", lambda ctx: _Open())
    monkeypatch.setattr(logs, "is_json", lambda ctx: False)
    out = tmp_path / "events.jsonl"
    done = CliRunner().invoke(logs.app, ["export", record.id, "--out", str(out)])
    assert done.exit_code == 0, done.output
    text = out.read_text(encoding="utf-8")
    assert "hola" in text and "nadie sepa" not in text


# -- the app -------------------------------------------------------------------------


def _chat(server, title: str) -> str:
    created = server.handle_line(
        _req(f"c-{title}", "session.create", {"chat": True, "title": title})
    )
    assert created is not None and created["ok"], created
    return created["result"]["session"]["id"]


def _turn(server, session_id: str, message: str, monkeypatch) -> None:
    fake = FakeModel(scripted=_replies(message))
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    started = server.handle_line(
        _req(f"t-{message}", "session.turn.start", {"session_id": session_id, "message": message})
    )
    assert started is not None and started["ok"], started
    _collect_until(server, session_id)


def _three_turns(kind: str, request, monkeypatch):
    """The same conversation, held in the terminal or in the app."""
    if kind == "terminal":
        services, record = request.getfixturevalue("terminal")
        _say(services, record, "hola", FORGOTTEN, KEPT)
        return services, None, record.id
    server = request.getfixturevalue("server")
    chat = _chat(server, "Papeles")
    for message in ("hola", FORGOTTEN, KEPT):
        _turn(server, chat, message, monkeypatch)
    return request.getfixturevalue("services"), server, chat


def test_the_apps_events_without_a_turn_id_leave_with_their_turn(
    server, services, monkeypatch
) -> None:
    chat = _chat(server, "Papeles")
    for message in ("hola", FORGOTTEN, KEPT):
        _turn(server, chat, message, monkeypatch)
    loose = [e for e in services.ctx.event_repo.list(chat) if e.turn_id is None]
    assert WORD in json.dumps([e.payload for e in loose], ensure_ascii=False)

    _forget(services, chat, FORGOTTEN)
    for name, text in _everything(services, chat).items():
        assert WORD not in text, name
    document = export_session(services, chat)
    assert document["session"]["title"] == "Papeles"
    started = [
        e["payload"]["preview"] for e in document["events"] if e["type"] == "AgentTurnStarted"
    ]
    assert started == ["hola", KEPT]


def test_what_a_subagent_records_goes_or_stays_with_the_turn_that_sent_it() -> None:
    def at(second: int, **fields) -> SimpleNamespace:
        return SimpleNamespace(created_at=f"2026-01-01T00:00:0{second}Z", **fields)

    def said(second: int, text: str, turn: str) -> SimpleNamespace:
        return at(second, id=text, role="user", content=text, turn_id=turn, origin=None)

    def recorded(second: int, text: str, turn: str) -> list[SimpleNamespace]:
        sent = {"preview": f"TASK: {text}", "agent_session": "ses-agt_001"}
        return [
            at(second, type="turn.started", payload={}, turn_id=turn),
            at(second, type="AgentTurnStarted", payload={"preview": text}, turn_id=None),
            at(second + 1, type="AgentTurnStarted", payload=sent, turn_id=None),
            at(second + 2, type="AgentTurnCompleted", payload={}, turn_id=None),
        ]

    records = [said(1, FORGOTTEN, "t1"), said(5, KEPT, "t2")]
    kept = recorded(5, KEPT, "t2")
    view = readable(records, [*recorded(1, FORGOTTEN, "t1"), *kept], {FORGOTTEN})
    assert view.events == kept


def test_without_text_no_phrase_of_the_conversation_is_left(server, services, monkeypatch) -> None:
    chat = _chat(server, "Papeles del médico")
    _turn(server, chat, FORGOTTEN, monkeypatch)
    services.checklist.begin_turn(chat, "t-list")
    services.checklist.replace(
        chat, [{"id": "a", "content": f"Anotar {WORD}", "status": "pending"}]
    )
    quiet = review_files(services, {"session_id": chat, "include_messages": False})
    assert "checklist.json" in quiet
    for name, text in quiet.items():
        assert WORD not in text and "médico" not in text, name
    # What tells how it went is still there.
    assert (
        '"search.grep"' in quiet["events.jsonl"] and '"AgentTurnStarted"' in quiet["events.jsonl"]
    )


def test_the_steps_of_a_forgotten_turn_are_not_exported(server, services, monkeypatch) -> None:
    chat = _chat(server, "Papeles")
    _turn(server, chat, FORGOTTEN, monkeypatch)
    turn = next(m.turn_id for m in services.ctx.message_repo.list(chat) if m.turn_id)
    services.checklist.begin_turn(chat, turn)
    services.checklist.replace(
        chat, [{"id": "a", "content": f"Anotar {WORD}", "status": "pending"}]
    )
    assert WORD in review_files(services, {"session_id": chat})["checklist.json"]
    _forget(services, chat, FORGOTTEN)
    assert "checklist.json" not in review_files(services, {"session_id": chat})


@pytest.mark.parametrize("kind", ["terminal", "app"])
def test_the_next_requests_and_a_page_of_the_history_do_not_carry_it(
    kind, request, monkeypatch
) -> None:
    services, server, chat = _three_turns(kind, request, monkeypatch)
    _forget(services, chat, FORGOTTEN)
    rows = services.ctx.message_repo.list(chat)
    kept, left_out = services.memory.redact_history(rows)
    assert not any(WORD in (row.content or "") for row in kept)
    assert left_out >= 4  # the message, its call, the call's result and the answer
    assert any(row.content == "Anotado: hola" for row in kept)
    assert any(f"Anotado: {KEPT}" == row.content for row in kept)

    if kind == "app":  # the desktop reads it by pages, and one may start mid-turn
        answer = next(r for r in rows if r.content == f"Anotado: {FORGOTTEN}")
        last = rows[-1].seq
        page = server.handle_line(
            _req("h", "session.history", {"ref": chat, "limit": last - answer.seq + 1})
        )
        assert WORD not in json.dumps(page["result"]["messages"], ensure_ascii=False)


def test_a_page_that_starts_inside_a_forgotten_turn_of_an_imported_chat(server, services) -> None:
    from rinari.storage.records import SessionMessageRecord

    chat = _chat(server, "Papeles")
    rows = [("a", "user", FORGOTTEN), ("b", "assistant", WORD), ("c", "user", KEPT)]
    services.ctx.message_repo.append_many(
        chat,
        [
            SessionMessageRecord(id=i, session_id=chat, seq=0, role=role, content=text)
            for i, role, text in rows
        ],
    )
    _forget(services, chat, FORGOTTEN)
    page = server.handle_line(_req("h", "session.history", {"ref": chat, "limit": 2}))
    assert [m["content"] for m in page["result"]["messages"]] == [KEPT]


# -- what Rinari reads of other conversations ----------------------------------------


@pytest.mark.parametrize("kind", ["terminal", "app"])
def test_another_chat_does_not_read_it(kind, request, monkeypatch) -> None:
    services, _, chat = _three_turns(kind, request, monkeypatch)
    views = Introspection(services)
    before = views.session(chat)
    assert WORD in json.dumps(before, ensure_ascii=False)
    assert [s["id"] for s in views.sessions(query=WORD)["sessions"]] == [chat]
    [hidden] = [t["id"] for t in before["turns"] if WORD in t["message"]]

    _forget(services, chat, FORGOTTEN)
    after = views.session(chat)
    assert WORD not in json.dumps(after, ensure_ascii=False)
    assert [t["message"] for t in after["turns"]] == ["hola", KEPT]
    assert [t["answer"] for t in after["turns"]] == ["Anotado: hola", f"Anotado: {KEPT}"]
    with pytest.raises(LookupError):
        views.turn(hidden, session_id=chat)
    assert views.sessions(query=WORD)["sessions"] == []


def test_the_diary_forgets_it_in_the_days_already_kept(server, services, monkeypatch) -> None:
    noon = datetime(2026, 12, 15, 12, 0).astimezone().timestamp()
    services.ctx.clock.advance(noon - services.ctx.clock.current)
    chat, other = _chat(server, "Papeles"), _chat(server, "Otro")
    _turn(server, chat, "Prefiero respuestas breves", monkeypatch)
    _turn(server, chat, KEPT, monkeypatch)
    _turn(server, other, "haz la compra", monkeypatch)
    [fact] = services.memory.list_user()  # learned from the first message
    assert "breves" in json.dumps(diary.read(services.ctx, day="today"), ensure_ascii=False)
    services.ctx.clock.advance(24 * 3600)
    assert "breves" in json.dumps(diary.read(services.ctx, day="yesterday"), ensure_ascii=False)

    # Forgetting the fact, as the memory panel does: its message goes with it.
    services.sessions.delete(other)
    assert services.memory.forget_user(fact["id"])
    kept = services.ctx.db.query_one("SELECT entry_json FROM presence_diary", [])["entry_json"]
    assert "breves" not in kept
    [day] = diary.read(services.ctx, day="yesterday")["days"]
    told = {c["title"]: [m["asked"] for m in c["moments"]] for c in day["chats"]}
    assert told == {"Papeles": [KEPT], "Otro": ["haz la compra"]}


# -- a document and the conversation it came from -------------------------------------


def _contents(services, session_id: str) -> list[str]:
    rows = services.ctx.message_repo.list(session_id)
    return [m.content for m in rows if m.role == "user" and not m.origin]


@pytest.mark.parametrize("named", [True, False])
def test_an_imported_conversation_forgets_a_turn_too(terminal, named) -> None:
    """In one of an older document its messages name no turn: it lasts until the next
    one sent."""
    services, record = terminal
    _say(services, record, "hola", FORGOTTEN, KEPT)
    document = export_session(services, record.id)
    for message in document["messages"] if not named else ():
        del message["turn_id"]
    copy = import_session(services, json.dumps(document, ensure_ascii=False))
    turns = {m.turn_id for m in services.ctx.message_repo.list(copy.id)}
    assert len(turns) == 3 and None not in turns if named else turns == {None}
    _forget(services, copy.id, FORGOTTEN)
    kept, _ = services.memory.redact_history(services.ctx.message_repo.list(copy.id))
    assert [m.content for m in kept if m.role != "tool" and not m.origin] == [
        "hola",
        "Busco: hola",
        "Anotado: hola",
        KEPT,
        f"Busco: {KEPT}",
        f"Anotado: {KEPT}",
    ]


def test_a_deleted_conversation_comes_back_from_its_document(terminal) -> None:
    from rinari.cli.session_export import import_document

    services, record = terminal
    _say(services, record, "hola", FORGOTTEN, KEPT)
    document = json.dumps(export_session(services, record.id), ensure_ascii=False)
    said = _contents(services, record.id)
    _forget(services, record.id, FORGOTTEN)
    services.memory.delete_conversation(record.id)
    services.sessions.delete(record.id)

    back = import_document(services, document)
    assert _contents(services, back.record.id) == [t for t in said if t != FORGOTTEN]
    assert back.forgotten >= 4
    assert WORD not in json.dumps(
        [m.content for m in services.ctx.message_repo.list(back.record.id)], ensure_ascii=False
    )


def test_a_title_forgotten_since_the_export_does_not_come_back(terminal) -> None:
    services, record = terminal
    _say(services, record, FORGOTTEN, KEPT)
    document = json.dumps(export_session(services, record.id), ensure_ascii=False)
    assert WORD in json.loads(document)["session"]["title"]
    _forget(services, record.id, FORGOTTEN)
    assert import_session(services, document).title == "imported session"


def test_another_home_tells_a_deletion_from_what_was_forgotten(terminal, tmp_path) -> None:
    from rinari.application.context import build_app_context
    from rinari.application.services import build_services
    from rinari.shared.clock import FakeClock

    services, record = terminal
    _say(services, record, "hola", FORGOTTEN)
    ids = {m.content: m.id for m in services.ctx.message_repo.list(record.id) if m.role == "user"}
    _forget(services, record.id, FORGOTTEN)
    services.memory.delete_conversation(record.id)
    ledger = services.memory.export_privacy_ledger()

    home = tmp_path / "other"
    other = build_services(
        build_app_context(home=str(home), clock=FakeClock(start=1_800_000_000.0, step=1.0))
    )
    other.memory.import_privacy_ledger(ledger)
    assert ids["hola"] in other.memory.repo.suppressed_message_ids(record.id)
    assert other.memory.repo.forgotten_before_deletion(record.id) == {ids[FORGOTTEN]}


def test_forgetting_does_not_undo_what_the_owner_changes_meanwhile(terminal, monkeypatch) -> None:
    """The summary is dropped on its own: with the whole record, the permissions
    changed between reading and writing it came back."""
    services, record = terminal
    repo = services.ctx.session_repo
    repo.update_fields(record.id, compact_state={"constraints": ["x"]})
    read = repo.get

    def read_and_change(session_id):
        found = read(session_id)
        monkeypatch.setattr(repo, "get", read)
        services.sessions.set_permission(session_id, "read-only")
        return found

    monkeypatch.setattr(repo, "get", read_and_change)
    services.memory.invalidate_compact_state(record.id)
    after = repo.get(record.id)
    assert after.compact_state is None
    assert after.permission_profile == "read-only"
