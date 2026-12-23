"""Continue a conversation in another environment (plan «Entornos», E6b).

Two Engines with their own homes stand for the PC and the server; the test
moves the package between them the way the desktop app does.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from rinari.application.context import build_app_context
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol import elsewhere
from rinari.engine_protocol.elsewhere import repo_key
from rinari.engine_protocol.server import EngineServer
from rinari.shared.clock import FakeClock
from rinari.storage.records import SessionEventRecord, SessionMessageRecord

_ids = itertools.count()


def _engine(tmp_path: Path, name: str, monkeypatch, *, account: str | None = None):
    monkeypatch.setenv("RINARI_KEYRING", "0")
    ctx = build_app_context(
        home=str(tmp_path / f"{name}-rinari"), clock=FakeClock(start=1_700_000_000.0, step=1.0)
    )
    user_home = tmp_path / f"{name}-home"
    user_home.mkdir()
    services = build_services(ctx, user_home=user_home)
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
    if account is not None:
        provider = ctx.provider_repo.get_by_alias("fake")
        provider.account_hint = account
        ctx.provider_repo.update(provider)
    server = EngineServer(services, user_home=user_home)
    _ok(server, "environment.update", {"name": name})
    return server, services, ctx


@pytest.fixture
def engines(tmp_path, monkeypatch):
    made = []

    def make(name: str, **kwargs):
        engine = _engine(tmp_path, name, monkeypatch, **kwargs)
        made.append(engine)
        return engine

    yield make
    for server, _services, ctx in made:
        server.close()
        ctx.close()


def _call(server, method, params=None):
    line: dict = {"id": f"r-{method}-{next(_ids)}", "method": method}
    if params is not None:
        line["params"] = params
    return server.handle_line(json.dumps(line))


def _ok(server, method, params=None):
    response = _call(server, method, params)
    assert response is not None and response["ok"] is True, response
    return response["result"]


def _error(server, method, params=None) -> dict:
    response = _call(server, method, params)
    assert response is not None and response["ok"] is False, response
    return response["error"]


def _conversation(server, services, ctx) -> tuple[str, list[str]]:
    """A chat with a file, a compacted summary, a checklist and a goal."""
    sid = _ok(server, "session.create", {"chat": True, "title": "Informe trimestral"})["session"][
        "id"
    ]
    store_uri = services.artifacts.create(
        sid, "media", "abc-octubre.pdf", b"%PDF-1.4 octubre", content_type="application/pdf"
    ).uri()
    rows = [
        SessionMessageRecord(
            id=ctx.ids.new("msg"),
            session_id=sid,
            seq=0,
            role="user",
            content=f"Lee el informe\n[attachment: {store_uri}]",
            display_content="Lee el informe",
            attachments=[{"uri": store_uri, "sha256": "x", "name": "octubre.pdf"}],
            created_at="2026-12-01T00:00:00Z",
        ),
        SessionMessageRecord(
            id=ctx.ids.new("msg"),
            session_id=sid,
            seq=0,
            role="assistant",
            content="Lo leí: ventas arriba.",
            created_at="2026-12-01T00:00:01Z",
            continuation={"protocol": "openai", "items": ["x"]},
        ),
        SessionMessageRecord(
            id=ctx.ids.new("msg"),
            session_id=sid,
            seq=0,
            role="user",
            content="Ahora el resumen",
            created_at="2026-12-01T00:00:02Z",
        ),
    ]
    ctx.message_repo.append_many(sid, rows)
    record = services.sessions.show(sid)
    record.compact_state = {
        "summary": f"Leyó {store_uri}",
        "covered_message_ids": [rows[0].id, rows[1].id],
        "artifacts": [store_uri],
    }
    record.mode = "plan"
    ctx.session_repo.update(record)
    services.checklist.replace(
        sid,
        [
            {"id": "a", "content": "Leer el informe", "status": "completed"},
            {"id": "b", "content": "Escribir el resumen", "status": "pending"},
        ],
    )
    services.goals.set(sid, "Entregar el resumen trimestral")
    ctx.db.execute(
        "INSERT INTO session_approval_grants (session_id, capability, granted_at) VALUES (?, ?, ?)",
        (sid, "shell.run", "2026-12-01T00:00:00Z"),
    )
    return sid, [row.id for row in rows]


def test_the_check_says_what_travels_what_stays_and_what_to_mind(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert check["travels"]["messages"] == 3
    assert check["travels"]["files"] == 1
    assert check["travels"]["compacted"] is True and check["travels"]["checklist"] is True
    assert check["travels"]["mode"] == "plan"
    assert check["stays"] == {"grants": 1, "children": 0, "schedules": 0}
    assert check["goal"] == {"objective": "Entregar el resumen trimestral", "state": "pursuing"}
    assert check["model"]["type"] == "openai" and check["model"]["model"] == "fake-model-1"
    assert check["turn_running"] is False and check["blocked"] == ""
    assert check["project"] is None
    # A check writes nothing.
    assert not [a for a in services.artifacts.list(session_id=sid) if a.namespace == "exports"]


def test_a_conversation_goes_on_in_the_other_engine_with_its_files_summary_and_list(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, services, ctx = engines("Servidor")
    sid, old_ids = _conversation(pc, pc_services, pc_ctx)
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    assert package["uri"].startswith(f"artifact://{sid}/exports/")
    assert zipfile.is_zipfile(package["path"])

    made = _ok(server, "session.import", {"path": package["path"]})
    assert made["created"] is True
    new = made["session"]
    assert new["id"] != sid and new["title"] == "Informe trimestral" and new["mode"] == "plan"
    assert new["continued_from"]["environment"]["name"] == "PC de casa"
    assert new["continued_from"]["session_id"] == sid
    assert new["continued_from"]["export_id"] == package["export_id"]

    messages = ctx.message_repo.list(new["id"])
    assert [m.role for m in messages] == ["user", "assistant", "user"]
    assert not set(old_ids) & {m.id for m in messages}
    # Its file came with it, under the new conversation, and the message names it there.
    uri = f"artifact://{new['id']}/media/abc-octubre.pdf"
    assert services.artifacts.get(uri) == b"%PDF-1.4 octubre"
    assert messages[0].attachments[0]["uri"] == uri and uri in messages[0].content
    assert messages[0].display_content == "Lee el informe"
    # The summary covers the same two messages, by their new ids.
    record = services.sessions.show(new["id"])
    assert record.compact_state["covered_message_ids"] == [messages[0].id, messages[1].id]
    assert record.compact_state["artifacts"] == [uri]
    # The same provider by type, endpoint and name keeps its model (G-3), but
    # without an account it may be another one: the provider's own state is dropped.
    assert made["model"]["kept"] is True and made["model"]["same_account"] is False
    assert made["session"]["model_id"] == made["model"]["model_id"]
    assert messages[1].continuation is None
    # The list waits where it was; grants and the goal stayed behind.
    checklist = services.checklist.get(new["id"])
    assert checklist.state == "open" and [i["status"] for i in checklist.items] == [
        "completed",
        "pending",
    ]
    assert services.goals.get(new["id"]) is None
    granted = ctx.db.query_one(
        "SELECT COUNT(*) AS n FROM session_approval_grants WHERE session_id = ?", (new["id"],)
    )
    assert granted["n"] == 0
    # The package itself is not one of its files.
    assert not [
        a for a in services.artifacts.list(session_id=new["id"]) if a.namespace == "exports"
    ]

    # Repeating does not make a second one.
    again = _ok(server, "session.import", {"path": package["path"]})
    assert again["created"] is False and again["session"]["id"] == new["id"]


def test_it_can_be_branched_from_an_answer_where_it_went_on(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, ctx = engines("Servidor")
    sid, old_ids = _conversation(pc, pc_services, pc_ctx)
    for turn, ids in (("turn_a", old_ids[:2]), ("turn_b", old_ids[2:])):
        for message_id in ids:
            pc_ctx.db.execute(
                "UPDATE session_messages SET turn_id = ? WHERE id = ?", (turn, message_id)
            )
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    new = _ok(server, "session.import", {"path": package["path"]})["session"]

    first, answer, last = (m.turn_id for m in ctx.message_repo.list(new["id"]))
    # The same turns, by ids of their own: it may come back to where it started.
    assert first == answer != last and None not in (first, last)
    assert not {first, last} & {"turn_a", "turn_b"}
    branch = _ok(server, "session.branch", {"ref": new["id"], "until_turn_id": answer})["session"]
    assert [m.role for m in ctx.message_repo.list(branch["id"])] == ["user", "assistant"]


def test_a_result_that_a_crash_left_in_the_events_travels(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, ctx = engines("Servidor")
    sid, _ids = _conversation(pc, pc_services, pc_ctx)
    call = {"id": "c1", "name": "fs.read", "arguments": {"path": "notes.txt"}}
    asked = SessionMessageRecord(
        id=pc_ctx.ids.new("msg"),
        session_id=sid,
        seq=0,
        role="assistant",
        content="",
        tool_calls=[call],
        created_at="2026-12-01T00:00:03Z",
        turn_id="turn_a",
    )
    pc_ctx.message_repo.append_many(sid, [asked])
    pc_ctx.event_repo.insert(
        SessionEventRecord(
            id=pc_ctx.ids.new("evt"),
            session_id=sid,
            seq=pc_ctx.event_repo.next_seq(sid),
            type="tool.completed",
            payload={"turn_id": "turn_a", "tool_call_id": "c1", "observation": "what it read"},
            created_at="2026-12-01T00:00:04Z",
            turn_id="turn_a",
        )
    )
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    new = _ok(server, "session.import", {"path": package["path"]})["session"]

    last = ctx.message_repo.list(new["id"])[-1]
    assert (last.role, last.content, last.tool_call_id) == ("tool", "what it read", "c1")


def _turn(ctx, sid: str, turn_id: str, end: str | None) -> None:
    """One that somebody asked for, and that ended so without an answer."""

    def event(kind: str) -> None:
        ctx.event_repo.insert(
            SessionEventRecord(
                id=ctx.ids.new("evt"),
                session_id=sid,
                seq=0,
                type=kind,
                payload={"turn_id": turn_id},
                created_at="2026-12-01T00:00:03Z",
                turn_id=turn_id,
            )
        )

    event("turn.started")
    asked = SessionMessageRecord(
        id=ctx.ids.new("msg"),
        session_id=sid,
        seq=0,
        role="user",
        content="delete the old invoices",
        created_at="2026-12-01T00:00:03Z",
        turn_id=turn_id,
        origin={"kind": "user"},
    )
    ctx.message_repo.append_many(sid, [asked])
    if end is not None:
        event(end)


@pytest.mark.parametrize(
    ("end", "said", "goes_on"),
    [
        (None, True, "cut"),
        ("turn.cancelled", True, None),
        ("turn.failed", True, None),
        # The package of an earlier version: what nobody knows is not taken up.
        (None, False, None),
    ],
)
def test_the_other_engine_knows_how_the_last_turn_ended(engines, monkeypatch, end, said, goes_on):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, _ctx = engines("Servidor")
    # The clock of the tests is before these turns: no pause counts as a long one.
    sid, _ids = _conversation(pc, pc_services, pc_ctx)
    _turn(pc_ctx, sid, "turn_a", end)
    if not said:
        monkeypatch.setattr(elsewhere, "to_tell", lambda *_: None)
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    new = _ok(server, "session.import", {"path": package["path"]})["session"]

    view = _ok(server, "session.resume_view.get", {"session_id": new["id"]})["view"]
    assert (view and view["ended"]) == goes_on


def test_without_an_account_the_only_provider_of_that_kind_keeps_the_model(engines):
    """G-3: opencode-go on both sides, under another name here, has no account."""
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, services, _ctx = engines("Servidor")
    services.providers.rename("fake", "fake-del-servidor")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    wanted = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]["model"]
    assert wanted["library_key"].startswith("id:")
    check = _ok(server, "session.import.check", {"model": wanted})["model"]
    assert check["kept"] is True and check["provider"] == "fake-del-servidor"
    assert check["same_account"] is False


def test_two_providers_of_that_kind_and_neither_named_so_is_not_a_guess(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, services, _ctx = engines("Servidor")
    services.providers.rename("fake", "uno")
    services.providers.add(
        AddProviderInput(
            alias="dos",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    services.models.add("dos", "fake-model-1", "fake-dos")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    wanted = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]["model"]
    check = _ok(server, "session.import.check", {"model": wanted})["model"]
    assert check["kept"] is False and check["reason"] == "not_here"


def test_it_goes_on_in_its_profile_when_that_profile_is_there(engines):
    """G-2: it was born in the server's active profile and the app never showed it."""
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, services, _ctx = engines("Servidor")
    for engine in (pc, server):
        _ok(engine, "profile_bundle.create", {"id": "trabajo", "name": "Trabajo"})
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    pc_ctx.session_repo.set_rinari_profile([sid], "trabajo")
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    made = _ok(server, "session.import", {"path": package["path"]})["session"]
    assert made["rinari_profile_id"] == "trabajo"
    # A profile it does not have: the active one, as before.
    pc_ctx.session_repo.set_rinari_profile([sid], "default")
    _ok(pc, "profile_bundle.create", {"id": "solo-pc", "name": "Solo PC"})
    other, _ = _conversation(pc, pc_services, pc_ctx)
    pc_ctx.session_repo.set_rinari_profile([other], "solo-pc")
    package = _ok(pc, "session.export", {"session_id": other})["package"]
    there = _ok(server, "session.import", {"path": package["path"]})["session"]
    assert there["rinari_profile_id"] == services.rinari_profiles.active_id()


def test_its_permissions_go_with_it_also_when_stored_with_a_former_name(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, _ctx = engines("Servidor")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    pc_ctx.db.execute("UPDATE sessions SET permission_profile = 'safe' WHERE id = ?", (sid,))
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert check["travels"]["permission_profile"] == "read-only"
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    made = _ok(server, "session.import", {"path": package["path"]})["session"]
    assert made["permission_profile"] == "read-only"


def test_the_same_provider_and_account_keeps_the_model_and_its_state(engines):
    pc, pc_services, pc_ctx = engines("PC de casa", account="owner@example.test")
    server, services, ctx = engines("Servidor", account="owner@example.test")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    check = _ok(
        server,
        "session.import.check",
        {"model": _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]["model"]},
    )
    assert check["model"]["kept"] is True and check["model"]["model"] == "fake-model-1"
    made = _ok(server, "session.import", {"path": package["path"]})
    assert made["model"]["kept"] is True
    record = services.sessions.show(made["session"]["id"])
    model = ctx.model_repo.get(record.model_id)
    assert model.provider_model_id == "fake-model-1"
    assert ctx.message_repo.list(record.id)[1].continuation == {
        "protocol": "openai",
        "items": ["x"],
    }


def test_coming_back_to_where_it_started_collides_with_nothing(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    back = _ok(pc, "session.import", {"path": package["path"]})["session"]
    assert back["id"] != sid
    assert len(ctx.message_repo.list(sid)) == 3 and len(ctx.message_repo.list(back["id"])) == 3
    # The original keeps its own file.
    assert services.artifacts.get(f"artifact://{sid}/media/abc-octubre.pdf")


def test_what_cannot_go_says_why(engines, monkeypatch):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    monkeypatch.setattr(pc._turns, "has_active_turn", lambda session_id: True)
    assert _error(pc, "session.export", {"session_id": sid})["code"] == "TURN_RUNNING"
    monkeypatch.undo()
    ctx.db.execute("UPDATE sessions SET agent_id = ? WHERE id = ?", ("agt_1", sid))
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert "Agency" in check["blocked"]
    assert _error(pc, "session.export", {"session_id": sid})["code"] == "CONFLICT"


def test_a_package_that_is_not_one_is_refused(engines, tmp_path):
    server, _services, _ctx = engines("Servidor")
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip")
    assert _error(server, "session.import", {"path": str(junk)})["code"] == "INVALID_PARAMS"
    other = tmp_path / "other.zip"
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("package.json", json.dumps({"format": "rinari.session", "version": 99}))
    error = _error(server, "session.import", {"path": str(other)})
    assert "version 99" in error["message"]


def test_the_one_that_stays_says_where_it_went_pauses_its_goal_and_drops_the_package(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    _ok(pc, "session.export", {"session_id": sid})
    stayed = _ok(
        pc,
        "session.continued",
        {
            "session_id": sid,
            "to": {"environment": {"id": "env_srv", "name": "Servidor"}, "session_id": "ses_x"},
        },
    )
    assert stayed["session"]["continued_to"]["environment"]["name"] == "Servidor"
    assert stayed["session"]["continued_to"]["session_id"] == "ses_x"
    assert stayed["goal_paused"] is True and services.goals.get(sid).state == "paused"
    assert not [a for a in services.artifacts.list(session_id=sid) if a.namespace == "exports"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_the_other_environment_says_whether_it_has_the_project_and_the_commit(engines, tmp_path):
    server, services, _ctx = engines("Servidor")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "T")
    _git(repo, "remote", "add", "origin", "git@github.com:Owner/Proyecto.git")
    (repo / "a.txt").write_text("a", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "a")
    head = _git(repo, "rev-parse", "HEAD")
    services.projects.add(repo)
    remote = "https://token@github.com/owner/proyecto"
    same = _ok(server, "session.import.check", {"project": {"remote": remote, "commit": head}})
    assert same["project"]["found"] is True and same["project"]["same_commit"] is True
    other = _ok(server, "session.import.check", {"project": {"remote": remote, "commit": "0" * 40}})
    assert other["project"]["found"] is True and other["project"]["same_commit"] is False
    none = _ok(
        server,
        "session.import.check",
        {"project": {"remote": "https://github.com/owner/otro", "commit": head}},
    )
    assert none["project"]["found"] is False
    assert _ok(server, "session.import.check", {})["project"] is None


def test_remotes_are_the_same_repository_however_they_are_written():
    assert repo_key("git@github.com:Owner/Repo.git") == "github.com/owner/repo"
    assert repo_key("https://user:tok@github.com/owner/repo/") == "github.com/owner/repo"
    assert repo_key("ssh://git@github.com:22/owner/repo.git") == "github.com/owner/repo"
    assert repo_key(None) is None


def test_presencia_moves_and_the_one_that_stops_being_her_is_a_chat(engines):
    pc, _, _ = engines("PC de casa")
    server, _, _ = engines("Servidor")
    mine = _ok(pc, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    theirs = _ok(server, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    package = _ok(pc, "session.export", {"session_id": mine})["package"]
    arrived = _ok(server, "session.import", {"path": package["path"]})["session"]
    # D22: adopted there first…
    adopted = _ok(server, "presence.adopt", {"session_id": arrived["id"], "language": "es"})
    assert adopted["presence"]["session"]["id"] == arrived["id"]
    assert (
        adopted["previous"]["id"] == theirs and adopted["previous"]["title"] == "Rinari (anterior)"
    )
    assert adopted["previous"]["lineage_kind"] is None
    listed = {s["id"] for s in _ok(server, "session.list", {})["sessions"]}
    assert theirs in listed and arrived["id"] not in listed
    # The one that was Presencia there can be deleted now.
    _ok(server, "session.delete", {"ref": theirs})
    # …and only then let go here: a chat, and the mode off.
    released = _ok(pc, "presence.release", {"language": "es"})
    assert released["released"]["id"] == mine
    assert released["released"]["title"] == "Rinari (anterior)"
    assert {k: v for k, v in released["presence"].items() if k not in ("autonomy", "messages")} == {
        "enabled": False,
        "session": None,
        "chat_permissions": "full-access",
    }
    # Her standing orders and her log belong to this Engine: asleep here.
    assert released["presence"]["autonomy"]["orders"] == 0
    listed = {s["id"] for s in _ok(pc, "session.list", {})["sessions"]}
    assert mine in listed
    # Adopting again is the same thing, not a new move.
    again = _ok(server, "presence.adopt", {"session_id": arrived["id"]})
    assert again["previous"] is None and again["presence"]["session"]["id"] == arrived["id"]


def _stay(server, sid, to_session):
    return _ok(
        server,
        "session.continued",
        {
            "session_id": sid,
            "to": {"environment": {"id": "env_srv", "name": "Servidor"}, "session_id": to_session},
        },
    )


def _arrived_from(ctx, sid) -> list[str]:
    rows = ctx.db.query("SELECT id, continued_from_json FROM sessions")
    return [
        row["id"]
        for row in rows
        if row["continued_from_json"]
        and json.loads(row["continued_from_json"])["session_id"] == sid
    ]


def test_a_retry_after_the_app_fell_over_finishes_without_a_second_conversation(engines):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, ctx = engines("Servidor")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    first = _ok(pc, "session.export", {"session_id": sid})["package"]
    made = _ok(server, "session.import", {"path": first["path"]})["session"]
    # The app fell over before `session.continued`; the owner presses again: a new export…
    second = _ok(pc, "session.export", {"session_id": sid})["package"]
    assert second["export_id"] != first["export_id"]
    again = _ok(server, "session.import", {"path": second["path"]})
    # …of the same state is the conversation already made, and the missing step finishes.
    assert again["created"] is False and again["session"]["id"] == made["id"]
    assert again["model"]["kept"] is True  # the same answer as the first time
    assert _stay(pc, sid, made["id"])["session"]["continued_to"]["session_id"] == made["id"]
    assert _arrived_from(ctx, sid) == [made["id"]]
    # New messages there make it another «go on elsewhere»: another conversation.
    pc_ctx.message_repo.append_many(
        sid,
        [
            SessionMessageRecord(
                id=pc_ctx.ids.new("msg"),
                session_id=sid,
                seq=0,
                role="user",
                content="Una cosa más",
                created_at="2026-12-02T00:00:00Z",
            )
        ],
    )
    third = _ok(pc, "session.export", {"session_id": sid})["package"]
    other = _ok(server, "session.import", {"path": third["path"]})
    assert other["created"] is True and other["session"]["id"] != made["id"]


def test_the_importer_drops_the_copy_it_was_handed(engines, tmp_path):
    pc, pc_services, pc_ctx = engines("PC de casa")
    server, _services, _ctx = engines("Servidor")
    sid, _ = _conversation(pc, pc_services, pc_ctx)
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    copy = tmp_path / "subida.zip"
    copy.write_bytes(Path(package["path"]).read_bytes())
    made = _ok(server, "session.import", {"path": str(copy), "discard": True})
    assert made["created"] is True and not copy.exists()
    copy.write_bytes(Path(package["path"]).read_bytes())
    again = _ok(server, "session.import", {"path": str(copy), "discard": True})
    assert again["created"] is False and not copy.exists()
    # Without `discard` the file is the caller's and stays.
    copy.write_bytes(Path(package["path"]).read_bytes())
    _ok(server, "session.import", {"path": str(copy)})
    assert copy.exists()


def test_a_package_nobody_confirmed_goes_after_a_day(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    _ok(pc, "session.export", {"session_id": sid})
    other = _ok(pc, "session.create", {"chat": True, "title": "Otra"})["session"]["id"]
    ctx.clock.advance(25 * 60 * 60)
    _ok(pc, "session.export", {"session_id": other})

    def packages(session_id):
        listed = services.artifacts.list(session_id=session_id)
        return [a for a in listed if a.namespace == "exports"]

    assert packages(sid) == [] and len(packages(other)) == 1


def test_an_errand_conversation_stays_with_the_one_that_asked(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    ctx.session_repo.set_lineage(sid, None, "errand", {"from": "Servidor"})
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert "errand" in check["blocked"]
    assert _error(pc, "session.export", {"session_id": sid})["code"] == "CONFLICT"


def test_the_check_says_what_the_package_weighs(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert check["package_bytes"] > check["travels"]["bytes"] > 0


def _repo(root: Path, remote: str, content: str) -> str:
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.test")
    _git(root, "config", "user.name", "T")
    _git(root, "remote", "add", "origin", remote)
    (root / "a.txt").write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", content)
    return _git(root, "rev-parse", "HEAD")


def test_a_project_goes_on_in_the_same_repo_even_at_another_commit_and_as_a_chat_without_it(
    engines, tmp_path
):
    pc, pc_services, _pc_ctx = engines("PC de casa")
    server, services, _ctx = engines("Servidor")
    bare, _bare_services, _bare_ctx = engines("Sin repo")
    pc_repo = tmp_path / "pc-repo"
    _repo(pc_repo, "git@github.com:Owner/Proyecto.git", "pc")
    (pc_repo / "a.txt").write_text("sin commit", encoding="utf-8")
    project = pc_services.projects.add(pc_repo)[0]
    sid = _ok(pc, "session.create", {"project_id": project.id})["session"]["id"]
    record = pc_services.sessions.show(sid)
    record.git_branch = "feature/x"
    _pc_ctx.session_repo.update(record)
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    # Changes not committed do not travel: the check says so.
    assert check["project"]["dirty"] is True
    package = _ok(pc, "session.export", {"session_id": sid})["package"]

    server_repo = tmp_path / "server-repo"
    _repo(server_repo, "https://github.com/owner/proyecto", "servidor")
    services.projects.add(server_repo)
    made = _ok(server, "session.import", {"path": package["path"]})
    assert made["project"]["found"] is True and made["project"]["same_commit"] is False
    there = services.sessions.show(made["session"]["id"])
    assert there.kind == "PROJECT" and Path(there.project_root_snapshot) == server_repo
    # The branch said where the repo was there, not here.
    assert there.git_branch != "feature/x"

    alone = _ok(bare, "session.import", {"path": package["path"]})
    assert alone["project"]["found"] is False and alone["session"]["kind"] == "CHAT"


def test_presencia_that_failed_between_adopt_and_release_finishes_on_retry(engines):
    pc, _, _ = engines("PC de casa")
    server, _services, ctx = engines("Servidor")
    mine = _ok(pc, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    theirs = _ok(server, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    package = _ok(pc, "session.export", {"session_id": mine})["package"]
    arrived = _ok(server, "session.import", {"path": package["path"]})["session"]
    first = _ok(server, "presence.adopt", {"session_id": arrived["id"], "language": "es"})
    assert first["previous"]["id"] == theirs
    # The app fell over before `presence.release`. The move runs again from the start:
    again = _ok(pc, "session.export", {"session_id": mine})["package"]
    same = _ok(server, "session.import", {"path": again["path"]})
    assert same["created"] is False and same["session"]["id"] == arrived["id"]
    adopted = _ok(server, "presence.adopt", {"session_id": arrived["id"], "language": "es"})
    assert adopted["previous"] is None
    released = _ok(pc, "presence.release", {"language": "es"})
    assert released["released"]["id"] == mine
    _stay(pc, mine, arrived["id"])
    assert _arrived_from(ctx, mine) == [arrived["id"]]
    assert _ok(server, "presence.get", {})["presence"]["session"]["id"] == arrived["id"]
    assert _ok(pc, "presence.get", {})["presence"]["enabled"] is False


def _her_state(ctx, presence_id: str) -> None:
    """Orders, kept items, «Hice sola», a reply, a diary day and her settings."""
    from rinari import presence

    now = "2026-12-17T10:00:00Z"
    ctx.db.execute(
        "INSERT INTO presence_orders (id, text, trigger, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("ord_1", "Avísame si cae el servidor", "event", "active", now, now),
    )
    ctx.db.execute(
        "INSERT INTO presence_inbox (id, event, category, session_id, title, status, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("inb_1", "turn.failed", "chats", presence_id, "Falló el respaldo", "new", now, now),
    )
    for action_id, status in (("act_done", "done"), ("act_run", "running")):
        ctx.db.execute(
            "INSERT INTO presence_actions (id, session_id, trigger, summary, status, undo_json, "
            "started_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                action_id,
                presence_id,
                "order",
                "Archivé el chat viejo",
                status,
                '[{"kind": "archive_chat", "ref": "ses_x"}]',
                now,
            ),
        )
    ctx.db.execute(
        "INSERT INTO presence_messages (id, inbox_id, who, text, kind, status, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("pmsg_1", "inbox_wa", "Ana", "Ya voy", "reply", "proposed", now, now),
    )
    ctx.db.execute(
        "INSERT INTO presence_diary (day, entry_json, created_at) VALUES (?, ?, ?)",
        ("2026-12-16", '{"text": "Día tranquilo"}', now),
    )
    presence.set_chat_permissions(ctx, "project")


def test_presencia_takes_her_orders_inbox_actions_diary_settings_and_memory(engines):
    pc, _, pc_ctx = engines("PC de casa")
    server, _, srv_ctx = engines("Servidor")
    mine = _ok(pc, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    _her_state(pc_ctx, mine)
    _ok(pc, "memory.remember", {"topic": "cafe", "text": "Le gusta el café sin azúcar"})
    # The server has its own Presencia with an order that is not hers.
    _ok(server, "presence.set", {"enabled": True})
    srv_ctx.db.execute(
        "INSERT INTO presence_orders (id, text, trigger, status, created_at, updated_at) "
        "VALUES ('ord_srv', 'Otro encargo', 'event', 'active', 'x', 'x')"
    )
    _ok(server, "memory.remember", {"topic": "cafe", "text": "Prefiere té"})

    check = _ok(pc, "session.export", {"session_id": mine, "check": True})["check"]
    assert check["travels"]["presence"] == {
        "orders": 1,
        "inbox": 1,
        "actions": 2,
        "replies": 1,
        "diary": 1,
        "memories": 1,
    }
    package = _ok(pc, "session.export", {"session_id": mine})["package"]
    arrived = _ok(server, "session.import", {"path": package["path"]})["session"]
    # Imported is not adopted: the server's own state is untouched until then.
    assert [o["id"] for o in _ok(server, "presence.orders.list", {})["orders"]] == ["ord_srv"]

    _ok(server, "presence.adopt", {"session_id": arrived["id"], "language": "es"})
    assert [o["id"] for o in _ok(server, "presence.orders.list", {})["orders"]] == ["ord_1"]
    actions = {
        row["id"]: dict(row)
        for row in srv_ctx.db.query(
            "SELECT id, session_id, status, undo_json FROM presence_actions"
        )
    }
    assert set(actions) == {"act_done", "act_run"}
    # Her conversation has its new id; undo steps and a running action do not come.
    assert {a["session_id"] for a in actions.values()} == {arrived["id"]}
    assert {a["undo_json"] for a in actions.values()} == {"[]"}
    assert actions["act_run"]["status"] == "interrupted"
    inbox = srv_ctx.db.query_one("SELECT session_id, title FROM presence_inbox")
    assert dict(inbox) == {"session_id": arrived["id"], "title": "Falló el respaldo"}
    assert srv_ctx.db.query_one("SELECT who FROM presence_messages")["who"] == "Ana"
    assert srv_ctx.db.query_one("SELECT day FROM presence_diary")["day"] == "2026-12-16"
    got = _ok(server, "presence.get", {})["presence"]
    assert got["enabled"] is True and got["chat_permissions"] == "project"
    # The memory is merged: what the server already knew under that topic wins.
    texts = [r["text"] for r in _ok(server, "memory.list", {})["records"]]
    assert "Prefiere té" in texts and "Le gusta el café sin azúcar" not in texts
    # Once taken, adopting again changes nothing.
    srv_ctx.db.execute("DELETE FROM presence_orders")
    _ok(server, "presence.adopt", {"session_id": arrived["id"]})
    assert _ok(server, "presence.orders.list", {})["orders"] == []


def test_a_memory_the_server_lacks_arrives_with_her(engines):
    pc, _, _ = engines("PC de casa")
    server, _, _ = engines("Servidor")
    mine = _ok(pc, "presence.set", {"enabled": True})["presence"]["session"]["id"]
    _ok(pc, "memory.remember", {"topic": "perro", "text": "Su perro se llama Tico"})
    package = _ok(pc, "session.export", {"session_id": mine})["package"]
    arrived = _ok(server, "session.import", {"path": package["path"]})["session"]
    _ok(server, "presence.adopt", {"session_id": arrived["id"]})
    texts = [r["text"] for r in _ok(server, "memory.list", {})["records"]]
    assert "Su perro se llama Tico" in texts


def test_an_ordinary_chat_carries_no_presence_state(engines):
    pc, services, ctx = engines("PC de casa")
    sid, _ = _conversation(pc, services, ctx)
    check = _ok(pc, "session.export", {"session_id": sid, "check": True})["check"]
    assert check["travels"]["presence"] is None
    package = _ok(pc, "session.export", {"session_id": sid})["package"]
    with zipfile.ZipFile(package["path"]) as package_zip:
        assert "presence.json" not in package_zip.namelist()
