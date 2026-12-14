"""Session fork (phase 4).

Regression contract: `session fork` copies the full durable state (kind,
project identity, provider/model/profile, mode, compact state, stored branch)
and the conversation into a new, independent session; the forked row carries
durable provenance (`forked_from` + a `SessionForked` event); the source
session is never modified.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.shared.clock import now_iso
from rinari.shared.errors import NotFoundError
from rinari.storage.records import SessionMessageRecord


def _msg(
    services, session_id: str, seq: int, role: str, content: str, **extra
) -> SessionMessageRecord:
    return SessionMessageRecord(
        id=services.ctx.ids.new("msg"),
        session_id=session_id,
        seq=seq,
        role=role,
        content=content,
        tool_calls=extra.get("tool_calls"),
        tool_call_id=extra.get("tool_call_id"),
        name=extra.get("name"),
        created_at=now_iso(services.ctx.clock),
    )


@pytest.fixture
def env(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    s = build_services(app_ctx, user_home=user_home)
    s.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    s.models.add("fake", "fake-model-1", "fake-one")
    s.providers.use("fake")
    return tmp_path, user_home, s


def _start_chat(s, cwd: Path):
    return s.sessions.start(cwd).session


def test_fork_copies_state(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    source.git_branch = "main"
    source.compact_state = {"goal": "ship it", "decisions": ["use uv"]}
    s.ctx.session_repo.update(source)

    started = s.sessions.fork(source.id)
    forked = started.session
    assert started.created is True
    assert forked.id != source.id
    assert forked.kind == source.kind
    assert forked.project_id == source.project_id
    assert forked.current_cwd == source.current_cwd
    assert forked.provider_id == source.provider_id
    assert forked.model_id == source.model_id
    assert forked.profile_id == source.profile_id
    assert forked.mode == source.mode
    assert forked.state == "active"
    assert forked.git_branch == "main"
    assert forked.compact_state == {"goal": "ship it", "decisions": ["use uv"]}
    assert forked.forked_from == source.id


def test_a_fork_summary_covers_its_own_copies(env) -> None:
    """The compacted summary named the source's message ids: in the fork it
    covered nothing, and the model got the summary and the whole history it
    summarizes."""
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    messages = [
        _msg(s, source.id, 1, "user", "read the report"),
        _msg(s, source.id, 2, "assistant", "sales are up"),
        _msg(s, source.id, 3, "user", "now the summary"),
    ]
    s.ctx.message_repo.append_many(source.id, messages)
    source = s.ctx.session_repo.get(source.id)
    covered = [messages[0].id, messages[1].id]
    source.compact_state = {"summary": "sales are up", "covered_message_ids": covered}
    s.ctx.session_repo.update(source)

    forked = s.sessions.fork(source.id).session
    copies = s.ctx.message_repo.list(forked.id)
    assert forked.compact_state["covered_message_ids"] == [copies[0].id, copies[1].id]
    assert forked.compact_state["summary"] == "sales are up"
    assert s.ctx.session_repo.get(source.id).compact_state["covered_message_ids"] == covered


def test_fork_copies_conversation_independently(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    messages = [
        _msg(s, source.id, 1, "user", "fix the bug"),
        _msg(
            s,
            source.id,
            2,
            "assistant",
            "",
            tool_calls=[{"id": "tc1", "name": "fs.read", "arguments": {"path": "a"}}],
        ),
        _msg(s, source.id, 3, "tool", "file contents", tool_call_id="tc1", name="fs.read"),
    ]
    s.ctx.message_repo.append_many(source.id, messages)

    forked = s.sessions.fork(source.id).session
    copied = s.ctx.message_repo.list(forked.id)
    assert [m.seq for m in copied] == [1, 2, 3]
    assert [m.role for m in copied] == ["user", "assistant", "tool"]
    assert copied[1].tool_calls == [{"id": "tc1", "name": "fs.read", "arguments": {"path": "a"}}]
    assert copied[2].tool_call_id == "tc1"
    assert all(m.id != original.id for m, original in zip(copied, messages, strict=True))

    # the source keeps exactly its own messages, byte for byte
    original = s.ctx.message_repo.list(source.id)
    assert [m.id for m in original] == [m.id for m in messages]


def test_fork_preserves_provenance(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    forked = s.sessions.fork(source.id).session
    assert forked.forked_from == source.id
    assert s.ctx.session_repo.get(forked.id).forked_from == source.id
    events = s.ctx.event_repo.list(forked.id)
    forked_events = [e for e in events if e.type == "SessionForked"]
    assert len(forked_events) == 1
    assert forked_events[0].payload == {"from": source.id}
    # provenance is not implied on normal sessions
    assert s.ctx.session_repo.get(source.id).forked_from is None


def test_fork_does_not_modify_source(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    s.ctx.message_repo.append_many(source.id, [_msg(s, source.id, 1, "user", "hello")])
    before = s.ctx.session_repo.get(source.id)
    before_messages = s.ctx.message_repo.list(source.id)

    s.sessions.fork(source.id)

    after = s.ctx.session_repo.get(source.id)
    assert after.updated_at == before.updated_at
    assert after.title == before.title
    assert after.state == before.state
    assert after.forked_from is None
    assert [m.id for m in s.ctx.message_repo.list(source.id)] == [m.id for m in before_messages]


def test_fork_title_handling(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    explicit = s.sessions.fork(source.id, title="alternate-approach").session
    assert explicit.title == "alternate-approach"
    default = s.sessions.fork(source.id).session
    assert default.title == f"{source.title} (fork)"


def test_forked_session_continues_independently(env) -> None:
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    s.ctx.message_repo.append_many(source.id, [_msg(s, source.id, 1, "user", "hello")])
    forked = s.sessions.fork(source.id).session

    # appending to the fork never reaches the source
    s.ctx.message_repo.append_many(forked.id, [_msg(s, forked.id, 1, "user", "continue?")])
    assert len(s.ctx.message_repo.list(forked.id)) == 2
    assert len(s.ctx.message_repo.list(source.id)) == 1

    # the fork can be resumed like any session (reconciliation included)
    resumed = s.sessions.resume(forked.id)
    assert resumed.created is False
    assert resumed.session.id == forked.id
    assert resumed.findings
    assert resumed.session.forked_from == source.id


def test_fork_unknown_ref_raises(env) -> None:
    _tmp_path, _user_home, s = env
    with pytest.raises(NotFoundError):
        s.sessions.fork("ses_doesnotexist")


def test_a_fork_records_its_lineage(env) -> None:
    """Plan 0.4.0 #40: the fork hangs from its mother in the sidebar."""
    tmp_path, _user_home, s = env
    cwd = tmp_path / "chatdir"
    cwd.mkdir()
    source = _start_chat(s, cwd)
    forked = s.sessions.fork(source.id).session
    assert (forked.parent_session_id, forked.lineage_kind) == (source.id, "fork")
    stored = s.sessions.show(forked.id)
    assert stored.parent_session_id == source.id and stored.brief["title"]


# -- plan 0.4.6 §7.3: fork from an answer -------------------------------------------


def _turns(s, session_id):
    """Two turns: «revisa» → answer, then «sigue» → answer."""
    from dataclasses import replace

    rows = [
        ("t1", "user", "revisa el proyecto"),
        ("t1", "assistant", "Tiene dos carpetas."),
        ("t2", "user", "sigue"),
        ("t2", "assistant", "Ya revisé la segunda."),
    ]
    messages = [
        replace(_msg(s, session_id, i, role, text), turn_id=turn)
        for i, (turn, role, text) in enumerate(rows, 1)
    ]
    s.ctx.message_repo.append_many(session_id, messages)
    return messages


def test_a_fork_from_an_answer_copies_up_to_that_turn(env) -> None:
    tmp_path, _user_home, s = env
    source = _start_chat(s, tmp_path)
    _turns(s, source.id)
    forked = s.sessions.fork(source.id, until_turn_id="t1").session
    copied = s.ctx.message_repo.list(forked.id)
    assert [m.content for m in copied] == ["revisa el proyecto", "Tiene dos carpetas."]
    assert forked.forked_from == source.id
    # The source keeps its whole conversation.
    assert len(s.ctx.message_repo.list(source.id)) == 4


def test_a_fork_from_an_unknown_turn_is_refused(env) -> None:
    tmp_path, _user_home, s = env
    source = _start_chat(s, tmp_path)
    _turns(s, source.id)
    with pytest.raises(NotFoundError):
        s.sessions.fork(source.id, until_turn_id="t9")


def test_a_summary_of_what_came_after_the_cut_is_left_out(env) -> None:
    tmp_path, _user_home, s = env
    source = _start_chat(s, tmp_path)
    messages = _turns(s, source.id)
    source = s.ctx.session_repo.get(source.id)
    source.compact_state = {
        "summary": "revisó las dos carpetas",
        "covered_message_ids": [m.id for m in messages[:3]],
    }
    s.ctx.session_repo.update(source)
    assert s.sessions.fork(source.id, until_turn_id="t1").session.compact_state is None
    # A summary inside the cut still covers its copies.
    kept = s.sessions.fork(source.id, until_turn_id="t2").session
    assert kept.compact_state["summary"] == "revisó las dos carpetas"
