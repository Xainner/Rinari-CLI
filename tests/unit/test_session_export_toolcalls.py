"""A conversation written as a document, and read back as another one.

The calls of a message are plain dicts in its row (an export that expected ToolCall
objects crashed), and what only its events say goes with it too.
"""

import json

import pytest

from rinari.cli.session_export import export_session, import_session
from rinari.storage.records import SessionEventRecord, SessionMessageRecord


@pytest.fixture
def written(app_ctx, tmp_path):
    """What the document says of messages with those calls and that origin."""
    services, record = _real_services(app_ctx, tmp_path)

    def written(*messages: tuple[list | None, dict | None]) -> list[dict]:
        rows = [
            SessionMessageRecord(
                id=f"w{index}",
                session_id=record.id,
                seq=0,
                role="assistant",
                content="hi",
                tool_calls=calls,
                created_at="2026-09-15T00:00:01.000Z",
                origin=origin,
            )
            for index, (calls, origin) in enumerate(messages)
        ]
        services.ctx.message_repo.append_many(record.id, rows)
        return export_session(services, record.id)["messages"][1:]

    return written


def test_export_preserves_message_origin(written) -> None:
    origin = {"kind": "peer", "session_id": "ses_peer", "message_id": "pm_1"}
    assert [m["origin"] for m in written(([], origin), ([], None))] == [origin, None]


def test_export_preserves_tool_calls_in_order(written) -> None:
    calls = [
        {"id": "c1", "name": "fs.read", "arguments": {"path": "a"}},
        {"id": "c2", "name": "shell.exec", "arguments": {"command": "ls"}},
        {"id": "c3", "name": "fs.write", "arguments": {"path": "b"}},
    ]
    assert [m["tool_calls"] for m in written((calls, None), (None, None), ([], None))] == [
        calls,
        [],
        [],
    ]


def test_export_normalizes_missing_arguments(written) -> None:
    calls = [{"id": "c1", "name": "fs.read"}, {"id": "c2", "name": "fs.read", "arguments": None}]
    [message] = written((calls, None))
    assert message["tool_calls"] == [
        {"id": "c1", "name": "fs.read", "arguments": {}},
        {"id": "c2", "name": "fs.read", "arguments": {}},
    ]


def _real_services(app_ctx, tmp_path):
    from rinari.application.services import build_services
    from rinari.storage.records import SessionRecord

    user_home = tmp_path / "home"
    user_home.mkdir()
    s = build_services(app_ctx, user_home=user_home)
    record = SessionRecord(
        id="ses_rt",
        kind="CHAT",
        title="roundtrip",
        project_id=None,
        project_root_snapshot=None,
        created_cwd=str(tmp_path),
        current_cwd=str(tmp_path),
        provider_id="prov",
        model_id="mdl",
        profile_id="workspace",
        mode="build",
        state="interrupted",
        compact_state=None,
        created_at="2026-09-15T00:00:00.000Z",
        updated_at="2026-09-15T00:00:00.000Z",
        last_active_at="2026-09-15T00:00:00.000Z",
    )
    s.ctx.session_repo.insert(record)
    s.ctx.message_repo.append_many(
        record.id,
        [
            SessionMessageRecord(
                id="m1",
                session_id=record.id,
                seq=0,
                role="assistant",
                content="hi",
                tool_calls=[{"id": "c1", "name": "shell.exec", "arguments": {"command": "ls"}}],
                created_at="2026-09-15T00:00:00.000Z",
            )
        ],
    )
    return s, record


def test_export_roundtrip_real_storage(app_ctx, tmp_path) -> None:
    s, record = _real_services(app_ctx, tmp_path)
    reloaded = s.ctx.message_repo.list(record.id)
    assert reloaded[0].tool_calls == [
        {"id": "c1", "name": "shell.exec", "arguments": {"command": "ls"}}
    ]
    document = export_session(s, record.id)
    assert document["session"]["id"] == record.id
    assert document["session"]["state"] == "interrupted"
    assert document["messages"][0]["tool_calls"] == [
        {"id": "c1", "name": "shell.exec", "arguments": {"command": "ls"}}
    ]


def test_an_import_keeps_the_turns_and_what_was_shown(app_ctx, tmp_path) -> None:
    s, record = _real_services(app_ctx, tmp_path)
    said = [
        ("turn_a", "user", "read it\\n[text of the paper]", "read it"),
        ("turn_a", "assistant", "done", None),
        ("turn_b", "user", "go on", None),
        (None, "user", "from before there were turns", None),
    ]
    rows = [
        SessionMessageRecord(
            id=f"n{index}",
            session_id=record.id,
            seq=0,
            role=role,
            content=content,
            display_content=shown,
            created_at="2026-09-15T00:00:01.000Z",
            turn_id=turn_id,
        )
        for index, (turn_id, role, content, shown) in enumerate(said)
    ]
    s.ctx.message_repo.append_many(record.id, rows)

    made = import_session(s, json.dumps(export_session(s, record.id)))
    came = s.ctx.message_repo.list(made.id)[1:]
    assert [m.display_content for m in came] == ["read it", None, None, None]
    first, answer, last, before = (m.turn_id for m in came)
    assert first == answer != last and not {first, last} & {"turn_a", "turn_b", None}
    assert before is None


def test_a_result_that_a_crash_left_in_the_events_is_in_the_document(app_ctx, tmp_path) -> None:
    s, record = _real_services(app_ctx, tmp_path)
    [asked] = s.ctx.message_repo.list(record.id)
    turn = {"turn_id": "turn_a"}
    s.ctx.db.execute("UPDATE session_messages SET turn_id = 'turn_a' WHERE id = ?", (asked.id,))
    s.ctx.event_repo.insert(
        SessionEventRecord(
            id="e1",
            session_id=record.id,
            seq=0,
            type="tool.completed",
            payload={**turn, "tool_call_id": "c1", "observation": "what it listed"},
            created_at="2026-09-15T00:00:01.000Z",
            **turn,
        )
    )
    made = import_session(s, json.dumps(export_session(s, record.id)))
    result = s.ctx.message_repo.list(made.id)[-1]
    assert (result.role, result.content, result.tool_call_id) == ("tool", "what it listed", "c1")


def test_export_runtime_states_do_not_mutate(app_ctx, tmp_path) -> None:
    import dataclasses

    s, record = _real_services(app_ctx, tmp_path)
    stopped = dataclasses.replace(record, id="ses_rt_stopped", title="stopped", state="stopped")
    s.ctx.session_repo.insert(stopped)
    s.ctx.message_repo.append_many(
        stopped.id,
        [
            SessionMessageRecord(
                id="m2",
                session_id=stopped.id,
                seq=0,
                role="assistant",
                content="hi",
                tool_calls=[{"id": "c9", "name": "fs.read", "arguments": {"path": "x"}}],
                created_at="2026-09-15T00:00:00.000Z",
            )
        ],
    )
    for session_id, state in ((record.id, "interrupted"), (stopped.id, "stopped")):
        before = [(m.id, m.created_at) for m in s.ctx.message_repo.list(session_id)]
        document = export_session(s, session_id)
        assert document["session"]["state"] == state
        current = s.ctx.session_repo.get(session_id)
        assert current is not None and current.state == state
        assert [(m.id, m.created_at) for m in s.ctx.message_repo.list(session_id)] == before


def test_a_session_with_tool_calls_round_trips_through_export_and_import(app_ctx, tmp_path):
    """The import stored ToolCall objects json.dumps cannot write, and gave the
    session a mode («auto») and a state («idle») a session cannot have."""
    from rinari.application.provider_service import AddProviderInput
    from rinari.application.services import build_services

    user_home = tmp_path / "home"
    user_home.mkdir()
    services = build_services(app_ctx, user_home=user_home)
    services.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    services.models.add("fake", "fake-model-1", "fake-one")
    services.providers.use("fake")
    sid = services.sessions.new(cwd=tmp_path, title="Con herramientas", forced_chat=True).id
    app_ctx.message_repo.append_many(
        sid,
        [
            SessionMessageRecord(
                id=app_ctx.ids.new("msg"),
                session_id=sid,
                seq=0,
                role="assistant",
                content="",
                tool_calls=[{"id": "c1", "name": "fs.read", "arguments": {"path": "a.txt"}}],
                created_at="2026-12-01T00:00:00Z",
            ),
            SessionMessageRecord(
                id=app_ctx.ids.new("msg"),
                session_id=sid,
                seq=0,
                role="tool",
                content="hola",
                tool_call_id="c1",
                name="fs.read",
                created_at="2026-12-01T00:00:01Z",
            ),
        ],
    )
    document = export_session(services, sid)
    record = import_session(services, json.dumps(document))
    assert record.mode in ("plan", "build", "review", "ask") and record.state == "active"
    back = app_ctx.message_repo.list(record.id)
    assert back[0].tool_calls == [{"id": "c1", "name": "fs.read", "arguments": {"path": "a.txt"}}]
    assert back[1].tool_call_id == "c1"
    assert services.sessions.show(record.id).title == "Con herramientas"
