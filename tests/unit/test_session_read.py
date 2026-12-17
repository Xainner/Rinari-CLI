"""Plan «Entornos», E5: «no leído» lives in the Engine and every window shares it."""

from __future__ import annotations

import itertools
import json
import time

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol.reading import is_result
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities, StopReason


class FakeModel:
    def __init__(self, scripted: list[ModelResponse]) -> None:
        self.scripted = scripted
        self.requests: list[ModelRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0)


def _answers(*texts: str) -> FakeModel:
    return FakeModel([ModelResponse(content=t, stop_reason=StopReason.END_TURN) for t in texts])


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = itertools.count()


def _call(server, method, params=None):
    line: dict = {"id": f"r-{method}-{next(_ids)}", "method": method}
    if params is not None:
        line["params"] = params
    return server.handle_line(json.dumps(line))


def _ok(server, method, params=None):
    response = _call(server, method, params)
    assert response is not None and response["ok"] is True, response
    return response["result"]


def _chat(server, tmp_path) -> str:
    return _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]


class Events:
    """What the Engine said, kept across waits."""

    def __init__(self, server) -> None:
        self.server = server
        self.seen: list[dict] = []

    def pull(self) -> None:
        self.seen.extend(self.server.drain_events())

    def until(self, predicate, timeout: float = 30.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pull()
            for evt in self.seen:
                if predicate(evt):
                    return evt
            time.sleep(0.02)
        raise AssertionError("timed out")

    def done(self, session_id: str) -> dict:
        return self.until(
            lambda e: (
                e.get("event") in {"turn.completed", "turn.failed"}
                and e["payload"].get("session_id") == session_id
            )
        )

    def unread(self) -> list[dict]:
        self.pull()
        return [e["payload"] for e in self.seen if e.get("event") == "session.unread.changed"]

    def clear(self) -> None:
        self.pull()
        self.seen.clear()


def _row(server, session_id) -> dict:
    rows = _ok(server, "session.list", {})["sessions"]
    return next(row for row in rows if row["id"] == session_id)


def test_a_turn_with_a_result_leaves_the_conversation_unread_for_every_window(
    server, tmp_path, monkeypatch
):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("hola"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    assert _row(server, sid)["unread"] is False
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    completed = events.done(sid)
    seq = completed["payload"]["seq"]
    changed = events.until(lambda e: e.get("event") == "session.unread.changed")
    # No session_id at the top: it is for every window, watching it or not.
    assert "session_id" not in changed["payload"]
    assert changed["payload"]["items"] == [
        {"session_id": sid, "read_seq": 0, "result_seq": seq, "unread": True}
    ]
    row = _row(server, sid)
    assert (row["read_seq"], row["result_seq"], row["unread"]) == (0, seq, True)
    assert _ok(server, "session.get", {"ref": sid})["session"]["unread"] is True


def test_reading_only_moves_forward_and_never_past_the_last_event(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("uno"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    seq = events.done(sid)["payload"]["seq"]
    events.until(lambda e: e.get("event") == "session.unread.changed")
    events.clear()

    # A seq beyond the conversation is cut to its last event.
    last = max(row["seq"] for row in _ok(server, "session.events", {"ref": sid})["events"])
    read = _ok(server, "session.read", {"items": [{"session_id": sid, "seq": last + 50}]})
    assert read["items"] == [
        {"session_id": sid, "read_seq": last, "result_seq": seq, "unread": False}
    ]
    assert [p["items"] for p in events.unread()] == [read["items"]]
    # Again, or behind: nothing moves and nobody is told.
    events.clear()
    assert _ok(server, "session.read", {"items": [{"session_id": sid, "seq": 1}]}) == read
    assert events.unread() == []
    assert _row(server, sid)["unread"] is False


def test_several_conversations_are_read_at_once_with_one_event(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("a"))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = _chat(server, tmp_path / "a")
    second = _chat(server, tmp_path / "b")
    events = Events(server)
    seqs = {}
    for sid in (first, second):
        _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
        seqs[sid] = events.done(sid)["payload"]["seq"]
    deadline = time.time() + 10
    while len(events.unread()) < 2 and time.time() < deadline:
        time.sleep(0.02)
    events.clear()
    read = _ok(
        server,
        "session.read",
        {
            "items": [
                {"session_id": first, "seq": seqs[first]},
                {"session_id": second, "seq": seqs[second]},
                {"session_id": "ses_gone", "seq": 3},  # deleted meanwhile: skipped
            ]
        },
    )
    assert [item["session_id"] for item in read["items"]] == [first, second]
    assert all(item["unread"] is False for item in read["items"])
    assert len(events.unread()) == 1


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"items": []},
        {"items": [{"session_id": "", "seq": 1}]},
        {"items": [{"session_id": "ses_x", "seq": -1}]},
        {"items": [{"session_id": "ses_x", "seq": True}]},
        {"items": [{"session_id": "ses_x"}]},
    ],
)
def test_a_bad_read_is_refused(server, params):
    assert _call(server, "session.read", params)["ok"] is False


def test_a_message_of_the_owner_reads_what_the_conversation_had(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("uno", "dos"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    first = events.done(sid)["payload"]["seq"]
    events.until(lambda e: e.get("event") == "session.unread.changed")
    events.clear()
    _ok(server, "session.turn.start", {"session_id": sid, "message": "otra"})
    read = events.until(lambda e: e.get("event") == "session.unread.changed")
    assert read["payload"]["items"] == [
        {"session_id": sid, "read_seq": first, "result_seq": first, "unread": False}
    ]
    # Its own answer is new again.
    second = events.done(sid)["payload"]["seq"]
    events.until(
        lambda e: (
            e.get("event") == "session.unread.changed"
            and e["payload"]["items"][0]["result_seq"] == second
        )
    )
    assert _row(server, sid)["unread"] is True


@pytest.mark.parametrize(("origin", "reads"), [("owner_channel", True), ("automation", False)])
def test_a_chat_message_reads_but_an_automation_does_not(
    server, tmp_path, monkeypatch, origin, reads
):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("uno", "dos"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    first = events.done(sid)["payload"]["seq"]
    events.until(lambda e: e.get("event") == "session.unread.changed")
    events.clear()
    _ok(
        server,
        "operation.start",
        {
            "operation_id": f"op-{origin}",
            "session_id": sid,
            "message": "desde el chat",
            "memory_origin": origin,
        },
    )
    events.done(sid)
    events.until(lambda e: e.get("event") == "session.unread.changed")
    read_seqs = [item["read_seq"] for p in events.unread() for item in p["items"]]
    assert (first in read_seqs) is reads


def test_a_turn_that_only_compacts_leaves_nothing_to_read(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("hola"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    seq = events.done(sid)["payload"]["seq"]
    # The turn's own result notice comes after turn.completed: wait for it, or it
    # can land after the clear below.
    events.until(
        lambda e: (
            e.get("event") == "session.unread.changed"
            and any(item["result_seq"] >= seq for item in e["payload"]["items"])
        )
    )
    _ok(server, "session.read", {"items": [{"session_id": sid, "seq": seq}]})
    events.clear()
    _ok(server, "context.compact", {"session_id": sid})
    assert events.done(sid)["payload"]["kind"] == "compaction"
    assert events.unread() == []
    assert _row(server, sid)["unread"] is False


def test_a_conversation_read_elsewhere_counts_as_changed_for_a_window_that_was_away(
    server, tmp_path, monkeypatch
):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("hola"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    seq = events.done(sid)["payload"]["seq"]
    rows = _ok(server, "session.list", {})["sessions"]
    since = max(max(row["updated_at"], row["last_active_at"]) for row in rows)
    time.sleep(0.01)
    assert _ok(server, "session.list", {"changed_since": since})["sessions"] == []
    _ok(server, "session.read", {"items": [{"session_id": sid, "seq": seq}]})
    changed = _ok(server, "session.list", {"changed_since": since})["sessions"]
    assert [(row["id"], row["unread"]) for row in changed] == [(sid, False)]


@pytest.mark.parametrize(
    ("event_name", "payload", "wrote", "expected"),
    [
        ("turn.failed", {}, False, True),
        ("turn.completed", {"content": "listo"}, False, True),
        ("turn.completed", {"kind": "compaction", "content": ""}, False, False),
        ("turn.stopped", {"details": {"content": ""}}, False, False),
        ("turn.stopped", {"details": {"content": "a medias"}}, False, True),
        ("turn.cancelled", {}, False, False),
        ("turn.cancelled", {}, True, True),
    ],
)
def test_which_ends_leave_something_to_read(event_name, payload, wrote, expected):
    assert is_result(event_name, payload, wrote) is expected


def test_the_timeline_says_the_seq_a_window_reads_each_result_up_to(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("hola"))
    sid = _chat(server, tmp_path)
    events = Events(server)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    completed = events.done(sid)["payload"]
    turns = _ok(server, "session.timeline", {"ref": sid})["turns"]
    turn = next(t for t in turns if t["turn_id"] == completed["turn_id"])
    assert turn["terminal_seq"] == completed["seq"]
