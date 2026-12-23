# ruff: noqa: F811 - the turn fixtures are imported by name
"""A long conversation costs what its next request needs of it, and that request is the same.

Every turn read all its messages and all its events twice, and then left out what the
summary covers. What another window had forgotten meanwhile went on being sent until the
turn ended.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from rinari.application.context import build_app_context
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.models.types import ModelResponse, StopReason, ToolCall
from rinari.providers.errors import ProviderError, ProviderErrorCode
from rinari.runtime import agent, durable_history
from rinari.sessions.turn_lock import is_held, lock_path
from tests.unit.test_engine_turns import (  # noqa: F401 - fixtures
    FakeModel,
    _collect_until,
    _req,
    server,
    services,
)
from tests.unit.test_session_fork_files import _event, _say

ANSWER = ModelResponse(content="done", stop_reason=StopReason.END_TURN)


def _chat(services, tmp_path) -> str:
    return services.sessions.new(tmp_path, forced_chat=True).id


def _turns(services, sid: str, first: int, last: int) -> None:
    """Whole ones: a request, a call with its result and an answer, and their events."""
    for n in range(first, last):
        turn, call = f"turn_{n}", f"call_{n}"
        asked = {"id": call, "name": "fs.read", "arguments": {"path": f"{n}.txt"}}
        _event(services, sid, turn, "turn.started")
        _say(services, sid, turn, "user", f"look at {n}", origin={"kind": "user"})
        _say(services, sid, turn, "assistant", "I look.", tool_calls=[asked])
        done = {"tool_call_id": call, "observation": f"text of {n}"}
        _event(services, sid, turn, "tool.completed", **done)
        _say(services, sid, turn, "tool", f"text of {n}", tool_call_id=call, name="fs.read")
        _say(services, sid, turn, "assistant", f"answer {n}")
        _event(services, sid, turn, "turn.completed")


def _cut_off(services, sid: str, turn: str, call: str, observation: str | None = None) -> None:
    """The process went down while the call ran, or before its result was saved."""
    _event(services, sid, turn, "turn.started")
    _say(services, sid, turn, "user", f"do {call}", origin={"kind": "user"})
    asked = {"id": call, "name": "shell.exec", "arguments": {"argv": ["x"]}}
    _say(services, sid, turn, "assistant", "", tool_calls=[asked])
    if observation is not None:
        _event(services, sid, turn, "tool.completed", tool_call_id=call, observation=observation)


def _summarize(services, sid: str, covered: list[str]) -> None:
    state = {"projection_version": 1, "summary": "Half was looked at.", "revision": 1}
    state["covered_message_ids"] = covered
    services.ctx.session_repo.update_fields(sid, compact_state=state)


def _ids(services, sid: str) -> list[str]:
    return [row.id for row in services.ctx.message_repo.list(sid)]


def _restored(services, sid: str) -> list[dict]:
    record = services.sessions.show(sid)
    return [asdict(message) for message in agent_runtime._restore_history(services, record)]


def _in_part(services, sid: str) -> bool:
    found = durable_history.left_by_the_summary(services, services.sessions.show(sid))
    return found is not None


class _Read:
    """The texts that are read from the store: of messages, and of events."""

    def __init__(self, db, monkeypatch) -> None:
        self.messages: list[str] = []
        self.events: list[str] = []
        for name in ("query", "query_one"):
            monkeypatch.setattr(db, name, self._watch(getattr(db, name)))

    def _watch(self, plain):
        def query(sql, params=()):
            found = plain(sql, params)
            for row in found if isinstance(found, list) else [found] if found else []:
                if "session_messages" in sql and "content" in dict(row):
                    self.messages.append(row["content"])
                if "session_events" in sql and "payload_json" in dict(row):
                    self.events.append(row["payload_json"])
            return found

        return query


# -- what is read ---------------------------------------------------------------------


def test_only_what_the_summary_leaves_is_read(services, tmp_path, monkeypatch) -> None:
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 12)
    ids = _ids(services, sid)
    # A request kept word for word, and the last turns.
    _summarize(services, sid, [*ids[:20], *ids[21:40]])
    whole = durable_history.left_by_the_summary
    monkeypatch.setattr(durable_history, "left_by_the_summary", lambda *_: None)
    before = _restored(services, sid)
    monkeypatch.setattr(durable_history, "left_by_the_summary", whole)

    record = services.sessions.show(sid)
    read = _Read(services.ctx.db, monkeypatch)
    after = [asdict(m) for m in agent_runtime._restore_history(services, record)]
    assert after == before
    assert read.messages == [message["content"] for message in after]
    assert len(after) == 9 and after[0]["content"] == "look at 5"
    assert read.events == []


def _look(services, sid: str, n: int) -> None:
    saved = services.artifacts.create(sid, "media", f"{n}.png", b"x%d" % n)
    picture = {"uri": saved.uri(), "sha256": saved.sha256}
    _say(services, sid, f"turn_{n}", "user", f"look at {n}", images=[picture])
    _say(services, sid, f"turn_{n}", "assistant", f"answer {n}")


def _pictures(services, sid: str) -> None:
    for n in range(4):
        _look(services, sid, n)
    ids = _ids(services, sid)
    _summarize(services, sid, [*ids[:4], ids[5]])


def _forgotten(services, sid: str) -> None:
    _turns(services, sid, 0, 8)
    ids = _ids(services, sid)
    for at in (4, 24):
        services.ctx.memory_repo.source_suppression_insert(sid, ids[at], "2026-06-15T10:00:00Z")
    _summarize(services, sid, [*ids[:4], *ids[8:16]])


def _after_a_crash(services, sid: str) -> None:
    _turns(services, sid, 0, 3)
    _cut_off(services, sid, "turn_a", "a1")
    _turns(services, sid, 3, 6)
    covered = [message["message_id"] for message in _restored(services, sid)[:18]]
    # The result that nobody stored is one of those that the summary covers.
    assert set(covered) - set(_ids(services, sid)) == {f"{covered[13]}-a1"}
    _summarize(services, sid, covered)
    _cut_off(services, sid, "turn_b", "b1", "what it said")
    _cut_off(services, sid, "turn_c", "c1")


def _failed_before_answering(services, sid: str) -> None:
    _turns(services, sid, 0, 4)
    _event(services, sid, "turn_f", "turn.started")
    _say(services, sid, "turn_f", "user", "and this?")
    _event(services, sid, "turn_f", "turn.failed")
    _turns(services, sid, 4, 6)
    _summarize(services, sid, _ids(services, sid)[:17])


@pytest.mark.parametrize("shape", [_pictures, _forgotten, _after_a_crash, _failed_before_answering])
@pytest.mark.parametrize("branched", [False, True])
def test_read_in_part_it_says_the_same(
    services, server, tmp_path, monkeypatch, shape, branched
) -> None:
    sid = _chat(services, tmp_path)
    shape(services, sid)
    if branched:
        if shape is _forgotten:
            pytest.skip("a conversation with something forgotten has no branches")
        sid = services.sessions.fork(sid).session.id
    assert _in_part(services, sid)
    after = _restored(services, sid)
    monkeypatch.setattr(durable_history, "left_by_the_summary", lambda *_: None)
    assert _restored(services, sid) == after and after


def _a_hole(services, sid: str) -> None:
    _turns(services, sid, 0, 6)
    ids = _ids(services, sid)
    _summarize(services, sid, ids[:16])
    services.ctx.db.execute("DELETE FROM session_messages WHERE id = ?", (ids[5],))


def _named_and_gone(services, sid: str) -> None:
    _turns(services, sid, 0, 6)
    _summarize(services, sid, [*_ids(services, sid)[:16], "msg_gone"])


def _without_turns(services, sid: str) -> None:
    for n in range(6):
        _say(services, sid, None, "user", f"look at {n}")
        _say(services, sid, None, "assistant", f"answer {n}")
    _summarize(services, sid, _ids(services, sid)[:8])


def _an_answer_left_out(services, sid: str) -> None:
    _turns(services, sid, 0, 6)
    ids = _ids(services, sid)
    _summarize(services, sid, [*ids[:7], *ids[8:16]])


def _a_later_picture_covered(services, sid: str) -> None:
    _look(services, sid, 0)
    _look(services, sid, 1)
    _turns(services, sid, 2, 4)
    ids = _ids(services, sid)
    _summarize(services, sid, ids[1:8])


def _an_old_summary(services, sid: str) -> None:
    _turns(services, sid, 0, 6)
    services.ctx.session_repo.update_fields(sid, compact_state={"goal": "a report"})


def _an_old_failed_turn(services, sid: str) -> None:
    _event(services, sid, "turn_o", "turn.started")
    _say(services, sid, "turn_o", "user", "write it")
    asked = {"tool_call_id": "o1", "tool": "fs.write", "full_arguments": {"path": "a.txt"}}
    _event(services, sid, "turn_o", "tool.requested", **asked)
    _event(services, sid, "turn_o", "turn.failed")
    _turns(services, sid, 0, 6)
    _summarize(services, sid, _ids(services, sid)[:13])


@pytest.mark.parametrize(
    "shape",
    [
        _a_hole,
        _named_and_gone,
        _without_turns,
        _an_answer_left_out,
        _a_later_picture_covered,
        _an_old_summary,
        _an_old_failed_turn,
    ],
)
def test_one_that_does_not_add_up_is_read_whole(services, tmp_path, monkeypatch, shape) -> None:
    sid = _chat(services, tmp_path)
    shape(services, sid)
    read = _Read(services.ctx.db, monkeypatch)
    _restored(services, sid)
    said = read.messages[:]
    assert [row.content for row in services.ctx.message_repo.list(sid)] == said[
        -len(_ids(services, sid)) :
    ]


def _one_turn(services, monkeypatch, sid: str, *scripted: ModelResponse, **more) -> FakeModel:
    model = FakeModel(scripted=[*scripted, ANSWER])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    session = agent_runtime.build_agent_session(
        services, services.sessions.show(sid), interactive=False, with_history=False
    )
    agent_runtime.run_turn(session, "go on", **more)
    session.end()
    return model


def test_a_turn_reads_as_much_however_long_the_conversation_is(
    services, tmp_path, monkeypatch
) -> None:
    write = ToolCall("w1", "fs.write", {"path": "a.txt", "content": "x"})
    read = {}
    for length in (6, 30):
        sid = _chat(services, tmp_path)
        _turns(services, sid, 0, length)
        _summarize(services, sid, _ids(services, sid)[:-8])
        with monkeypatch.context() as patch:
            watched = _Read(services.ctx.db, patch)
            _one_turn(services, patch, sid, ModelResponse(content="I write.", tool_calls=(write,)))
        read[length] = (len(watched.messages), len(watched.events))
    assert read[6] == read[30]


def test_what_is_asked_of_a_turn_reads_as_much_however_long_the_conversation_is(
    services, server, tmp_path, monkeypatch
) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    read = {}
    for length in (3, 30):
        sid = _chat(services, tmp_path)
        _turns(services, sid, 0, length)
        _event(services, sid, "turn_1", "question.requested", request_id="q1", status="answered")
        with monkeypatch.context() as patch:
            watched = _Read(services.ctx.db, patch)
            asked = {"session_id": sid, "turn_id": "turn_1", "path": "a.txt"}
            assert server._desktop.resolve_file(asked).path == tmp_path / "a.txt"
            assert len(server._turns.questions.list(sid)["questions"]) == 1
            server._turns.emit_persisted_activity(
                "followup.resolved", session_id=sid, turn_id="turn_1", payload={}
            )
        read[length] = len(watched.events)
    assert read[3] == read[30] < 12


def test_the_conversation_is_read_once_inside_its_turn(
    services, server, tmp_path, monkeypatch
) -> None:
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 3)
    held = []
    plain = agent_runtime._restore_history

    def restore(services, record, *more):
        path = lock_path(services.ctx.layout.dir("sessions"), record.id)
        held.append(is_held(path, record.id))
        return plain(services, record, *more)

    monkeypatch.setattr(agent_runtime, "_restore_history", restore)
    model = FakeModel(scripted=[ANSWER])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    started = server.handle_line(
        _req("t", "session.turn.start", {"session_id": sid, "message": "go on"})
    )
    assert started["ok"], started
    _collect_until(server, sid)
    assert held == [True]
    assert "answer 2" in [message.content for message in model.requests[0].messages]


# -- forgotten while a turn runs ------------------------------------------------------


@pytest.fixture
def forget(services):
    """Another process of the same home."""
    other = build_services(build_app_context(home=services.ctx.layout.root))

    def forget(sid: str, text: str) -> None:
        [row] = [row for row in other.ctx.message_repo.list(sid) if row.content == text]
        other.ctx.memory_repo.source_suppression_insert(sid, row.id, other.memory._now())
        other.memory.invalidate_compact_state(sid)

    yield forget
    other.ctx.close()


class _Meanwhile(FakeModel):
    """Something happens as the model is asked, the first time."""

    happens = None

    def invoke(self, request):
        happens, self.happens = self.happens, None
        self.requests.append(request)
        if happens is not None:
            happens()
        return self.scripted.pop(0)


class _Streamed(_Meanwhile):
    def capabilities(self):
        return replace(super().capabilities(), streaming=True)

    def invoke_stream(self, request, on_delta):
        return self.invoke(request)


def _run(services, monkeypatch, sid: str, model, message: str = "go on") -> list[str]:
    """One turn; what each request said, in one text."""
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    session = agent_runtime.build_agent_session(
        services, services.sessions.show(sid), interactive=False
    )
    agent_runtime.run_turn(session, message)
    session.end()
    return ["\n".join(m.content or "" for m in request.messages) for request in model.requests]


LOOK = ModelResponse(content="I look.", tool_calls=(ToolCall("g1", "fs.list", {"path": "."}),))


@pytest.mark.parametrize("summarized", [False, True])
def test_what_another_process_forgets_is_not_sent_again(
    services, tmp_path, monkeypatch, forget, summarized
) -> None:
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 6)
    _cut_off(services, sid, "turn_x", "x1")
    if summarized:
        _summarize(services, sid, _ids(services, sid)[:12])
    stored = len(_ids(services, sid))
    model = _Meanwhile(scripted=[LOOK, ANSWER])
    model.happens = lambda: forget(sid, "look at 4")
    first, second = _run(services, monkeypatch, sid, model)

    assert "look at 4" in first and "answer 4" in first
    assert "look at 4" not in second and "answer 4" not in second and "text of 4" not in second
    assert "look at 5" in second and "go on" in second and "I look." in second
    # The summary may tell of it: what it covered comes back in its place.
    assert ("Half was looked at." in first) is summarized
    assert "Half was looked at." not in second and "look at 1" in second
    # Only this turn's messages were added.
    added = services.ctx.message_repo.list(sid)[stored:]
    assert [row.role for row in added if (row.origin or {}).get("kind") != "harness"] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


def test_it_is_not_sent_again_after_a_wait_either(services, tmp_path, monkeypatch, forget) -> None:
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 3)
    monkeypatch.setattr(agent, "MODEL_RETRY_DELAYS_S", (0.0,))

    def fails():
        forget(sid, "look at 1")
        raise ProviderError("busy", code=ProviderErrorCode.SERVER_ERROR, retryable=True)

    model = _Streamed(scripted=[ANSWER])
    model.happens = fails
    first, second = _run(services, monkeypatch, sid, model)
    assert "look at 1" in first and "look at 1" not in second and "go on" in second


def test_a_turn_goes_on_with_its_own_message(services, tmp_path, monkeypatch, forget) -> None:
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 2)
    model = _Meanwhile(scripted=[LOOK, ANSWER, ANSWER])
    model.happens = lambda: forget(sid, "forget what I say here")
    _, second = _run(services, monkeypatch, sid, model, "forget what I say here")
    assert "forget what I say here" in second and "I look." in second
    model.requests.clear()
    [later] = _run(services, monkeypatch, sid, model)
    assert "forget what I say here" not in later and "look at 1" in later


@pytest.mark.parametrize("ended", [True, False])
def test_a_summary_of_what_was_forgotten_goes_with_the_turn_that_made_it(
    services, tmp_path, monkeypatch, forget, ended
) -> None:
    """That turn goes on with its own words, and what it compacts in the meantime has them."""
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 2)
    asked = "forget what I say here"

    def happens() -> None:
        forget(sid, asked)
        _summarize(services, sid, _ids(services, sid))

    if ended:
        model = _Meanwhile(scripted=[LOOK, ANSWER, ANSWER])
        model.happens = happens
        _run(services, monkeypatch, sid, model, asked)
        assert services.sessions.show(sid).compact_state is None
        model.requests.clear()
    else:  # The process went down in it.
        _say(services, sid, "turn_x", "user", asked, origin={"kind": "user"})
        happens()
        model = _Meanwhile(scripted=[ANSWER])
    [later] = _run(services, monkeypatch, sid, model)
    assert "Half was looked at." not in later and asked not in later and "look at 1" in later


def test_a_summary_without_what_was_forgotten_stays(services, tmp_path, monkeypatch, forget):
    sid = _chat(services, tmp_path)
    _turns(services, sid, 0, 4)
    forget(sid, "look at 3")
    _summarize(services, sid, _ids(services, sid)[:8])
    [said] = _run(services, monkeypatch, sid, FakeModel(scripted=[ANSWER]))
    assert "Half was looked at." in said and "look at 1" not in said and "look at 3" not in said


# -- the evidence of a call -----------------------------------------------------------


def _results(services, sid: str) -> list[str]:
    return [m["content"] for m in _restored(services, sid) if m["role"] == "tool"]


def test_a_repeated_id_does_not_answer_a_call_that_nobody_saw_end(services, tmp_path) -> None:
    """Some providers number the calls of each answer from the start."""
    sid = _chat(services, tmp_path)
    call = {"id": "call_0", "name": "shell.exec", "arguments": {"argv": ["send"]}}
    _event(services, sid, "turn_a", "turn.started")
    _say(services, sid, "turn_a", "user", "send both")
    _say(services, sid, "turn_a", "assistant", "", tool_calls=[call])
    done = {"tool_call_id": "call_0", "observation": "the first was sent"}
    _event(services, sid, "turn_a", "tool.completed", **done)
    _say(services, sid, "turn_a", "tool", "the first was sent", tool_call_id="call_0")
    _say(services, sid, "turn_a", "assistant", "", tool_calls=[call])

    first, second = _results(services, sid)
    assert first == "the first was sent"
    assert json.loads(second)["outcome"] == "unknown"
    branch = services.sessions.fork(sid).session.id
    assert [row.content for row in services.ctx.message_repo.list(branch)][-1] == ""


def _failed_long_ago(services, sid: str) -> None:
    _event(services, sid, "turn_a", "turn.started")
    _say(services, sid, "turn_a", "user", "write it")
    asked = {"tool_call_id": "a1", "tool": "fs.write", "full_arguments": {"path": "a.txt"}}
    _event(services, sid, "turn_a", "tool.requested", **asked)
    done = {"tool_call_id": "a1", "observation": "written"}
    _event(services, sid, "turn_a", "tool.completed", **done)


def test_what_the_terminal_did_later_is_not_of_the_turn_that_failed(services, tmp_path) -> None:
    sid = _chat(services, tmp_path)
    _failed_long_ago(services, sid)
    _event(services, sid, "turn_a", "turn.failed")
    # Its events name no turn, and it stores the result of each call as a message.
    agent_runtime._persist_event(services, sid, "AgentTurnStarted", {"preview": "go on"})
    asked = {"tool_call_id": "t1", "tool": "fs.read", "arguments": {"path": "b.txt"}}
    agent_runtime._persist_event(services, sid, "ToolRequested", asked)
    _say(services, sid, "turn_t", "user", "go on")
    call = {"id": "t1", "name": "fs.read", "arguments": {"path": "b.txt"}}
    _say(services, sid, "turn_t", "assistant", "", tool_calls=[call])
    _say(services, sid, "turn_t", "tool", "what b says", tool_call_id="t1")

    assert _results(services, sid) == ["written", "what b says"]


def test_a_forgotten_turn_does_not_come_back_from_its_events(services, tmp_path) -> None:
    sid = _chat(services, tmp_path)
    _failed_long_ago(services, sid)
    _say(services, sid, "turn_a", "user", "with my secret", origin={"kind": "user"})
    _event(services, sid, "turn_a", "turn.failed")
    assert _results(services, sid) == ["written"]
    [secret] = [r for r in services.ctx.message_repo.list(sid) if "secret" in r.content]
    services.ctx.memory_repo.source_suppression_insert(sid, secret.id, "2026-06-15T10:00:00Z")
    assert [message["content"] for message in _restored(services, sid)] == ["write it"]


def test_an_earlier_call_with_its_id_does_not_stand_for_this_turns(
    services, tmp_path, monkeypatch
) -> None:
    sid = _chat(services, tmp_path)
    call = {"tool_call_id": "call_0", "tool": "fs.read", "full_arguments": {}, "turn_index": 0}
    _event(services, sid, "turn_a", "tool.requested", **call)
    since = services.ctx.event_repo.last_seq(sid)
    wrote = {**call, "tool": "fs.write", "full_arguments": {"path": "a.py"}, "turn_index": 1}
    _event(services, sid, "turn_b", "tool.requested", **wrote)
    session = agent_runtime.build_agent_session(
        services, services.sessions.show(sid), interactive=False
    )
    assert agent_runtime._turn_requested_mutation(session, 1, since)
    assert agent_runtime._required_evidence(session, 1, since) == ("test",)
    session.end()
