"""A branch keeps all of what it copies, and opens it by itself (0.4.6).

Its messages lost their pictures, their attachments, the text that was shown and
their turn, and what they named was still the source's: the branch could not open it,
and it went with the source.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.agents.orchestrator import agent_session
from rinari.application.branch_files import BranchFiles
from rinari.application.vision import observation_origin
from rinari.artifacts.transfer import media_bytes
from rinari.cli.agent_runtime import _restore_history
from rinari.documents.revisions import RevisionStore
from rinari.storage.records import SessionEventRecord, SessionMessageRecord
from tests.unit import test_session_delete as deletion
from tests.unit.test_removal import _write
from tests.unit.test_session_delete import _call, _delete, _insert

services, server = deletion.services, deletion.server

PHOTO = f"{'a' * 64}-photo.png"


def _chat(server) -> tuple[str, Path]:
    session = _call(server, "session.create", {"chat": True})["result"]["session"]
    return session["id"], Path(session["current_cwd"])


def _folder(services, session_id: str) -> Path:
    return services.ctx.layout.artifacts_dir / session_id


def _say(services, session_id: str, turn_id: str | None, role: str, content: str, **more) -> None:
    message = SessionMessageRecord(
        id=services.ctx.ids.new("msg"),
        session_id=session_id,
        seq=0,
        role=role,
        content=content,
        created_at=_now(services),
        turn_id=turn_id,
        **more,
    )
    services.ctx.message_repo.append_many(session_id, [message])


def _now(services) -> str:
    from rinari.shared.clock import now_iso

    return now_iso(services.ctx.clock)


def _event(services, session_id: str, turn_id: str, kind: str, **payload) -> None:
    event = SessionEventRecord(
        id=services.ctx.ids.new("evt"),
        session_id=session_id,
        seq=0,
        type=kind,
        payload={**payload, "turn_id": turn_id},
        created_at=_now(services),
        turn_id=turn_id,
    )
    services.ctx.event_repo.insert(event)


def _uri(services, path: Path) -> str:
    return "artifact://" + path.relative_to(services.ctx.layout.artifacts_dir).as_posix()


@pytest.fixture
def source(services, server) -> str:
    """A turn with a picture, a paper and what its tools saved, and another turn."""
    source, _ = _chat(server)
    store = services.artifacts
    photo = store.create(source, "media", PHOTO, b"pixels", content_type="image/png")
    paper = store.create_text(source, "derived", "paper-extracted.txt", "the paper")
    picture = {"uri": photo.uri(), "sha256": photo.sha256}
    # Saved by the tools, without a row: one of them, one of a subagent and a download.
    output = _write(_folder(services, source) / "runtime" / "call_1-abc.txt", "output")
    helper = _folder(services, agent_session(source, "agt_001")) / "runtime" / "call_2-abc.txt"
    download = _write(_folder(services, source) / "downloads" / "the year, v2.txt", "download")
    _write(helper, "helper")
    _say(
        services,
        source,
        "turn_a",
        "user",
        "look at these\n[text of the paper]",
        display_content="look at these",
        images=[picture],
        attachments=[{**picture, "name": "photo.png", "derived_uri": paper.uri()}],
        origin={"kind": "user", "via": {"window": "phone"}},
    )
    call = {"id": "c1", "name": "fs.read", "arguments": {"path": _uri(services, output)}}
    _say(services, source, "turn_a", "assistant", "", tool_calls=[call])
    saved = {"helper": _uri(services, helper), "path": str(download)}
    _say(services, source, "turn_a", "tool", json.dumps(saved), tool_call_id="c1", name="fs.read")
    _say(services, source, "turn_a", "assistant", f"All is in `{_uri(services, output)}`.")
    _say(services, source, "turn_b", "user", "go on")
    _say(services, source, "turn_b", "assistant", "done")
    return source


def _branch(server, session_id: str, turn_id: str | None = None) -> str:
    params = {"ref": session_id} | ({"until_turn_id": turn_id} if turn_id else {})
    return _call(server, "session.branch", params)["result"]["session"]["id"]


def _rows(services, session_id: str) -> str:
    """Its messages, but for the ids of each and of its turn."""
    rows = [asdict(row) for row in services.ctx.message_repo.list(session_id)]
    return json.dumps([{k: v for k, v in r.items() if k not in ("id", "turn_id")} for r in rows])


def _turns(services, session_id: str) -> list[str | None]:
    return [row.turn_id for row in services.ctx.message_repo.list(session_id)]


def _opened(server, services, session_id: str) -> set[str]:
    """What the files that its messages name say, each opened as its own."""
    said = _rows(services, session_id)
    found = set()
    for uri in set(re.findall(r"artifact://[\w./-]*\w", said)):
        assert uri.startswith(f"artifact://{session_id}")
        found.add(_call(server, "artifact.read", {"uri": uri})["result"]["text"])
        if "/runtime/" not in uri:
            params = {"session_id": session_id, "path": uri}
            assert _call(server, "workspace.file.resolve", params)["ok"]
    path = re.search(r'path\\": \\"([^"]+)\\"', said)
    assert path is not None
    found.add(Path(path[1].replace("\\\\\\\\", "\\")).read_text(encoding="utf-8"))
    return found


ALL = {"pixels", "the paper", "output", "helper", "download"}


def test_a_branch_keeps_the_whole_of_each_message(services, server, source) -> None:
    branch = _branch(server, source)

    assert _rows(services, branch) == _rows(services, source).replace(source, branch)
    was, now = _turns(services, source), _turns(services, branch)
    assert len(set(zip(was, now, strict=True))) == len(set(now)) == 2
    assert not set(was) & set(now)


def test_a_branch_is_branched_again_from_any_of_its_answers(services, server, source) -> None:
    record = services.sessions.show(source)
    record.compact_state = {
        "summary": "saw the photo of turn_a",
        "covered_message_ids": [m.id for m in services.ctx.message_repo.list(source)[:4]],
    }
    services.ctx.session_repo.update(record)
    branch = _branch(server, source)
    again = _branch(server, branch, _turns(services, branch)[0])

    copies = services.ctx.message_repo.list(again)
    assert [m.content for m in copies][
        -1
    ] == f"All is in `artifact://{again}/runtime/call_1-abc.txt`."
    summary = services.sessions.show(again).compact_state
    assert summary["covered_message_ids"] == [m.id for m in copies]
    assert summary["summary"] == f"saw the photo of {copies[0].turn_id}"
    assert _opened(server, services, again) == ALL


@pytest.mark.parametrize("gone", ["deleted", "without its folder", "never"])
def test_what_a_branch_shows_opens_whatever_happens_to_the_source(
    gone, services, server, source
) -> None:
    branch = _branch(server, source)
    again = _branch(server, branch)
    if gone == "deleted":
        _delete("protocol", server, source, cascade=True, files=True)
    elif gone == "without its folder":
        for folder in services.ctx.layout.artifacts_dir.glob(f"{source}*"):
            shutil.rmtree(folder)
    else:
        assert _opened(server, services, source) == ALL
    assert _opened(server, services, branch) == ALL

    _delete("protocol", server, branch, cascade=True, files=True)

    assert _opened(server, services, again) == ALL
    if gone == "never":
        assert _opened(server, services, source) == ALL


def test_a_file_of_two_conversations_is_there_once_and_goes_with_the_last(
    services, server, source
) -> None:
    video = services.artifacts.create(source, "media", "film.mp4", b"0" * 3 * 1024**2)
    _say(services, source, "turn_c", "assistant", f"made {video.uri()}")

    def used() -> int:
        sections = _call(server, "storage.usage")["result"]["sections"]
        return next(s["bytes"] for s in sections if s["id"] == "artifacts")

    before, on_disk = media_bytes(services.artifacts), used()
    branch = _branch(server, source)
    photo, copy = (_folder(services, ref) / "media" / PHOTO for ref in (source, branch))

    assert os.path.samefile(photo, copy)
    listed = _call(server, "artifact.media_list", {"session_id": branch})["result"]
    assert (listed["count"], listed["used_bytes"]) == (2, before)
    assert used() - on_disk < 1024
    for ref in (source, branch):
        _delete("protocol", server, ref, cascade=True)
    assert not list(services.ctx.layout.artifacts_dir.glob("ses_*"))


def test_what_one_writes_again_stays_as_it_was_in_the_other(services, server, source) -> None:
    branch = _branch(server, source)
    services.artifacts.create(source, "media", PHOTO, b"another")
    other = _write(services.ctx.home / "new.png", "one more")
    services.artifacts.create_from_file(branch, "derived", "paper-extracted.txt", other)

    assert services.artifacts.get(f"artifact://{branch}/media/{PHOTO}") == b"pixels"
    paper = f"artifact://{source}/derived/paper-extracted.txt"
    assert services.artifacts.get(paper) == b"the paper"


def test_a_branch_that_cannot_be_made_leaves_no_files(
    services, server, source, monkeypatch
) -> None:
    def full(*_):
        raise OSError("disk full")

    monkeypatch.setattr(services.ctx.message_repo, "append_many", full)
    with pytest.raises(OSError, match="disk full"):
        services.sessions.fork(source)
    folders = {path.name for path in services.ctx.layout.artifacts_dir.glob("ses_*")}
    assert folders == {source, agent_session(source, "agt_001")}


def test_what_another_process_forgets_as_it_is_made_is_in_no_branch(
    services, server, source, monkeypatch
) -> None:
    [asked] = [row for row in services.ctx.message_repo.list(source) if row.content == "go on"]
    plain = BranchFiles.summary

    def summary(files, state):
        services.ctx.memory_repo.source_suppression_insert(source, asked.id, _now(services))
        return plain(files, state)

    monkeypatch.setattr(BranchFiles, "summary", summary)
    before = {row.id for row in services.ctx.session_repo.list(limit=50)}
    answer = _call(server, "session.branch", {"ref": source})
    assert "memory privacy action" in answer["error"]["message"]
    assert {row.id for row in services.ctx.session_repo.list(limit=50)} == before
    folders = {path.name for path in services.ctx.layout.artifacts_dir.glob("ses_*")}
    assert folders == {source, agent_session(source, "agt_001")}


def test_a_cleanup_of_another_process_as_it_is_made_takes_none_of_its_files(
    services, server, source, monkeypatch
) -> None:
    plain = BranchFiles.summary

    def summary(files, state):
        services.artifacts.gc()
        return plain(files, state)

    monkeypatch.setattr(BranchFiles, "summary", summary)
    branch = _branch(server, source)
    assert _opened(server, services, branch) == _opened(server, services, source)


def test_a_branch_of_an_old_one_takes_the_files_that_it_named(services, server, source) -> None:
    old = services.sessions.fork(_chat(server)[0]).session.id
    services.ctx.db.execute("UPDATE sessions SET forked_from = ? WHERE id = ?", (source, old))
    # As they were copied before 0.4.6: with the names that they had in the source.
    for row in services.ctx.message_repo.list(source):
        _say(services, old, None, row.role, row.content, tool_calls=row.tool_calls)
    branch = _branch(server, old)
    for ref in (source, old):
        _delete("protocol", server, ref, cascade=True, files=True)

    assert _opened(server, services, branch) == {"output", "helper", "download"}


def test_a_file_opens_where_its_turn_worked(services, server, tmp_path) -> None:
    source, folder = _chat(server)
    _write(folder / "notes.md", "in the chat")
    _say(services, source, "turn_a", "assistant", "see notes.md")
    root = tmp_path / "demo"
    _write(root / "notes.md", "in the project")
    project = services.projects.upsert(root)
    services.sessions.move(source, project.id)
    _say(services, source, "turn_b", "assistant", "see notes.md")
    branch = _branch(server, _branch(server, source))
    report, _ = _delete("protocol", server, source, cascade=True, files=True)

    def read(turn_id: str | None) -> str:
        params = {"session_id": branch, "path": "notes.md", "turn_id": turn_id}
        return _call(server, "workspace.file.read", params)["result"]["content"]

    assert [read(turn_id) for turn_id in _turns(services, branch)] == [
        "in the chat",
        "in the project",
    ]
    assert report["files"]["kept"] == [{"path": str(folder), "in_use": True}]


def test_what_the_copied_turns_showed_or_changed_elsewhere_opens(
    services, server, source, tmp_path
) -> None:
    shown, changed, later = (tmp_path / "elsewhere" / n for n in ("a.mp3", "b.md", "c.mp3"))
    _write(shown), _write(later)
    # A picture that another conversation made, handed over by this one.
    other, _ = _chat(server)
    chart = _write(_folder(services, other) / "chart.png")
    items = [{"path": str(path)} for path in (shown, chart)]
    _event(services, source, "turn_a", "file.presented", items=items)
    tracker = services.changes.begin(services, services.sessions.show(source), "turn_a")
    seen = tracker.before_tool(
        "fs.write", {"path": str(changed)}, SimpleNamespace(cwd=changed.parent)
    )
    _write(changed)
    tracker.after_tool(seen)
    tracker.finalize()
    _event(services, source, "turn_b", "file.presented", items=[{"path": str(later)}])
    branch = _branch(server, _branch(server, source, "turn_a"))
    for ref in (source, other):
        _delete("protocol", server, ref, cascade=True, files=True)

    def opens(path: Path) -> bool:
        turn_id = _turns(services, branch)[0]
        params = {"session_id": branch, "path": str(path), "turn_id": turn_id}
        return _call(server, "workspace.file.resolve", params)["ok"]

    assert [opens(path) for path in (shown, chart, changed, later)] == [True, True, True, False]


def test_nothing_made_after_the_answer_comes(services, server, source) -> None:
    db, documents = services.ctx.db, RevisionStore(services.artifacts)

    def make(name: str) -> None:
        documents.create(b"x", session_id=source, name=name, operation="create", backend="demo")
        services.ctx.pin_repo.pin(source, "term", name, "", _now(services))
        _insert(db, "checkpoints", "session_ref", source, id=name, created_at=_now(services))

    # The rows of a turn are saved as it ends: what it made is older than they are.
    make("turn-c.docx")
    _say(services, source, "turn_c", "assistant", "made")
    _event(services, source, "turn_d", "turn.started")
    make("turn-d.docx")
    _say(services, source, "turn_d", "assistant", "made another")
    params = {"ref": source, "until_turn_id": "turn_c"}
    result = _call(server, "session.branch", params)["result"]
    branch = result["session"]["id"]

    assert [r.name for r in documents.list(session_id=branch)] == ["turn-c.docx"]
    assert [pin["pin_ref"] for pin in services.ctx.pin_repo.list(branch)] == ["turn-c.docx"]
    assert result["checkpoints_copied"] == 1


def test_a_document_is_the_branchs_own_and_what_was_checked_is_not(
    services, server, source
) -> None:
    documents = RevisionStore(services.artifacts)
    first = documents.create(
        b"one", session_id=source, name="a.docx", operation="create", backend="demo"
    )
    second = documents.create(
        b"two", session_id=source, name="a.docx", operation="edit", backend="demo", parent=first
    )
    documents.set_state(second.id, "final")
    documents.set_report(second.id, {"text": {"status": "passed"}})
    _say(services, source, "turn_c", "tool", json.dumps({"revision": second.id}))
    record = services.sessions.show(source)
    record.compact_state = {"goal": "a paper", "validations": ["a.docx: ok"], "approvals": ["x"]}
    services.ctx.session_repo.update(record)
    branch = _branch(server, source)
    _delete("protocol", server, source, cascade=True)

    named = json.loads(services.ctx.message_repo.list(branch)[-1].content)["revision"]
    copy = documents.get(named, session_id=branch)
    assert documents.path(copy).read_bytes() == b"two"
    assert documents.path(documents.get(copy.parent_id, session_id=branch)).read_bytes() == b"one"
    assert (copy.state, copy.report) == ("draft", None)
    assert services.sessions.show(branch).compact_state == {"goal": "a paper"}


def test_what_another_model_saw_in_a_picture_is_known_in_the_branch(
    services, server, source
) -> None:
    def seen(session_id: str) -> str:
        message = services.ctx.message_repo.list(session_id)[0]
        images = [(image["uri"], image["sha256"]) for image in message.images]
        return f"vision-{observation_origin(message, images)}-key-op.txt"

    services.artifacts.create_text(source, "derived", seen(source), "a cat")
    branch = _branch(server, source)

    assert services.artifacts.get(f"artifact://{branch}/derived/{seen(branch)}") == b"a cat"


def test_signed_blocks_come_as_they_are_or_not_at_all(services, server, source) -> None:
    signed = {"blocks": [{"signature": "s"}]}
    naming = {"blocks": [{"signature": "s", "input": f"artifact://{source}/media/{PHOTO}"}]}
    for blocks in (signed, naming):
        _say(services, source, "turn_c", "assistant", "", continuation=blocks)
    branch = _branch(server, source)

    copies = services.ctx.message_repo.list(branch)
    assert [copy.continuation for copy in copies[-2:]] == [signed, None]


@pytest.mark.parametrize("summarized", [False, True])
def test_a_result_that_a_crash_left_in_the_events_comes_too(services, server, summarized) -> None:
    session, _ = _chat(server)
    call = {"id": "c1", "name": "fs.read", "arguments": {"path": "notes.txt"}}
    _say(services, session, "turn_a", "user", "read it")
    _say(services, session, "turn_a", "assistant", "", tool_calls=[call])
    done = {"tool_call_id": "c1", "observation": "what it read"}
    _event(services, session, "turn_a", "tool.completed", **done)
    _say(services, session, "turn_b", "user", "go on")
    if summarized:
        covered = [row.id for row in services.ctx.message_repo.list(session)[:2]]
        record = services.sessions.show(session)
        record.compact_state = {
            "projection_version": 1,
            "summary": "It read the notes.",
            "covered_message_ids": covered,
        }
        services.ctx.session_repo.update(record)

    branch = _branch(server, session)
    rows = services.ctx.message_repo.list(branch)
    assert [(row.role, row.content) for row in rows] == [
        ("user", "read it"),
        ("assistant", ""),
        ("tool", "what it read"),
        ("user", "go on"),
    ]
    assert rows[2].turn_id == rows[1].turn_id != rows[3].turn_id
    # What the model reads there is what it reads in the source.
    seen, there = (
        [(m.role, m.content) for m in _restore_history(services, services.sessions.show(ref))]
        for ref in (session, branch)
    )
    assert there == seen and ("tool" in dict(seen)) is not summarized


def test_what_an_old_failed_turn_did_comes_too(services, server) -> None:
    session, _ = _chat(server)
    _say(services, session, "turn_a", "user", "write it")
    _event(services, session, "turn_a", "turn.started")
    asked = {"tool_call_id": "c1", "tool": "fs.write", "full_arguments": {"path": "notes.txt"}}
    _event(services, session, "turn_a", "tool.requested", **asked)
    _event(services, session, "turn_a", "tool.completed", tool_call_id="c1", observation="written")
    _event(services, session, "turn_a", "turn.failed")

    rows = services.ctx.message_repo.list(_branch(server, session))
    assert [(row.role, row.content) for row in rows] == [
        ("user", "write it"),
        ("assistant", ""),
        ("tool", "written"),
    ]
    call = {"id": "c1", "name": "fs.write", "arguments": {"path": "notes.txt"}}
    assert rows[1].tool_calls == [call] and rows[2].tool_call_id == "c1"
    assert len({row.turn_id for row in rows}) == 1


def test_a_file_named_with_escaped_letters_is_the_branchs_too(services, server) -> None:
    session, _ = _chat(server)
    name = "el año 😀, v2.txt"
    saved = _write(_folder(services, session) / "downloads" / name, "mine")
    said = json.dumps({"path": str(saved)})
    assert "\\u00f1" in said
    _say(services, session, "turn_a", "tool", said, tool_call_id="c1", name="shell.exec")

    branch = _branch(server, session)
    [row] = services.ctx.message_repo.list(branch)
    ours = _folder(services, branch) / "downloads" / name
    assert Path(json.loads(row.content)["path"]) == ours and ours.is_file()
