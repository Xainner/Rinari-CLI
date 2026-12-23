# ruff: noqa: F811 - the turn fixtures are imported by name
"""Work left in the middle goes on as the same work.

The Engine died in a turn, or a call ended and nobody saw how, or the work waited for
hours: the turn that goes on is told once what was asked, what was done, what is not known,
what changed since and what to check before it does anything again.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.cli import agent_runtime
from rinari.cli.session_export import export_session, import_session
from rinari.context.resume_view import MAX_CHARS, PAUSE_S, render, resume_view
from rinari.engine_protocol import orphans
from rinari.models.types import ModelResponse, ToolCall
from rinari.policy.engine import PermissionProfile
from rinari.projects.branch_tracking import BranchTracker
from rinari.sessions.turn_lock import SessionTurnLock, lock_path
from tests.unit.test_engine_turns import (  # noqa: F401 - fixtures
    FakeModel,
    _req,
    server,
    services,
)
from tests.unit.test_long_conversations import ANSWER, _cut_off, _ids, _Read, _run, _turns
from tests.unit.test_resume_reconciliation import _git, repo  # noqa: F401 - fixture
from tests.unit.test_session_fork_files import _event, _say

GO_ON = "go on"


@pytest.fixture
def work(tmp_path) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


@pytest.fixture
def sid(services, work) -> str:
    return services.sessions.new(work, forced_chat=True).id


def _view(services, sid: str) -> dict | None:
    return resume_view(services, services.sessions.show(sid))


def _notes(request) -> list[str]:
    return [m.content for m in request.messages if (m.origin or {}).get("source") == "resume"]


def _call(services, sid: str, turn: str, call: str, tool: str, said: str | None, **arguments):
    """A call that was asked for, and its result, when there is one."""
    asked = {"id": call, "name": tool, "arguments": arguments}
    _say(services, sid, turn, "assistant", "", tool_calls=[asked])
    if said is not None:
        _say(services, sid, turn, "tool", said, tool_call_id=call, name=tool)


def _changed(services, sid: str, turn: str, path: Path, text: str | None) -> None:
    """The turn left that file so, and its list of changes says it."""
    record = services.sessions.show(sid)
    tracker = services.changes.begin(services, record, turn)
    seen = tracker.before_tool("fs.write", {"path": str(path)}, SimpleNamespace(cwd=path.parent))
    path.unlink() if text is None else path.write_text(text, encoding="utf-8")
    tracker.after_tool(seen)
    assert tracker.finalize()["files"]


def _touched(path: Path, seconds: float) -> None:
    os.utime(path, (seconds, seconds))


def _report_cut(services, sid: str, work: Path) -> None:
    """A report was written, and the Engine died while it was being exported."""
    _turns(services, sid, 0, 2)
    _event(services, sid, "turn_r", "turn.started")
    _say(services, sid, "turn_r", "user", "Export the report to PDF", origin={"kind": "user"})
    (work / "report.md").write_text("table", encoding="utf-8")
    _touched(work / "report.md", services.ctx.clock.now())
    _call(services, sid, "turn_r", "w1", "fs.write", '{"ok": true}', path="report.md", content="t")
    _call(services, sid, "turn_r", "x1", "shell.exec", None, argv=["export", "report.md"])
    services.checklist.begin_turn(sid, "turn_r")
    steps = [("s1", "Write it", "completed"), ("s2", "Export it", "in_progress")]
    names = ("id", "content", "status")
    services.checklist.replace(sid, [dict(zip(names, step, strict=True)) for step in steps])
    orphans.reconcile(services, is_live=lambda turn: False)


def test_work_cut_by_a_crash_goes_on_as_the_same_work(services, sid, work, monkeypatch) -> None:
    _report_cut(services, sid, work)
    # Somebody else goes over it before the conversation is taken up again.
    (work / "report.md").write_text("another table", encoding="utf-8")
    _touched(work / "report.md", services.ctx.clock.now() + 60)

    view = _view(services, sid)
    assert (view["turn_id"], view["ended"]) == ("turn_r", "cut")
    assert view["reasons"] == ["cut", "unknown_results"]
    assert [(row["turn_id"], row["text"]) for row in view["requests"]] == [
        ("turn_r", "Export the report to PDF")
    ]
    changed, wrote = view["done"]
    assert changed == {"turn_id": "turn_r", "files": ["report.md"], "more": 0}
    assert (wrote["tool_call_id"], wrote["target"]) == ("w1", "report.md")
    [export] = view["unknown"]
    assert export == {
        "turn_id": "turn_r",
        "tool_call_id": "x1",
        "tool": "shell.exec",
        "target": "export report.md",
    }
    assert view["changes"] == [{"code": "file_changed", "path": "report.md", "turn_id": "turn_r"}]
    assert (view["next"]["source"], view["next"]["item_id"]) == ("checklist", "s2")
    assert view["check_first"] == [
        {"code": "call", "id": "x1"},
        {"code": "file", "id": "report.md"},
    ]

    def asked(message: str):
        model = FakeModel(scripted=[ANSWER] * 4)
        _run(services, monkeypatch, sid, model, message)
        return model.requests[0]

    first, second = asked(GO_ON), asked("and now?")
    [note] = _notes(first)
    assert note == render(view)
    for said in ("turn_r was cut", "«Export the report to PDF»", "shell.exec export report.md"):
        assert said in note
    assert "report.md is not as turn_r left it" in note and "s2 of the checklist" in note
    # It is told once, after the message that goes on, and stays there for the cache.
    sources = [(m.origin or {}).get("source") for m in first.messages]
    assert first.messages[sources.index("resume") - 2].content == GO_ON
    assert _notes(second) == [note]
    assert [m.content for m in second.messages[: len(first.messages)]] == [
        m.content for m in first.messages
    ]


def _ended_well(services, sid: str) -> None:
    _turns(services, sid, 0, 3)


def _never_started(services, sid: str) -> None:
    """Nothing was said yet."""


def _provider_failed(services, sid: str) -> None:
    _turns(services, sid, 0, 2)
    _event(services, sid, "turn_f", "turn.started")
    _say(services, sid, "turn_f", "user", "look")
    _call(services, sid, "turn_f", "f1", "fs.read", '{"ok": false}', path="a.txt")
    _event(services, sid, "turn_f", "turn.failed", error={"code": "RATE_LIMIT"})


def _result_in_the_events(services, sid: str) -> None:
    _cut_off(services, sid, "turn_e", "e1", '{"ok": true}')
    _event(services, sid, "turn_e", "turn.stopped")


def _of_the_terminal(services, sid: str) -> None:
    """Its turns store no events of their own."""
    _say(services, sid, "turn_t", "user", "look")
    _call(services, sid, "turn_t", "t1", "fs.read", "what it says", path="a.txt")
    _say(services, sid, "turn_t", "assistant", "seen")


def _nobody_ran_it(services, sid: str) -> None:
    """It failed before its message was stored: there was no work in it."""
    _turns(services, sid, 0, 2)
    _event(services, sid, "turn_n", "turn.started", message="look")
    _event(services, sid, "turn_n", "turn.failed", error={"code": "NO_MODEL"})


def _answered_before_the_crash(services, sid: str) -> None:
    """Only its end was not stored: the answer was there."""
    _event(services, sid, "turn_a", "turn.started")
    _say(services, sid, "turn_a", "user", "look")
    _say(services, sid, "turn_a", "assistant", "seen")
    orphans.reconcile(services, is_live=lambda turn: False)


def _lost_long_ago(services, sid: str) -> None:
    """The terminal went on since then."""
    _event(services, sid, "turn_z", "turn.started", message="look")
    orphans.reconcile(services, is_live=lambda turn: False)
    _of_the_terminal(services, sid)


@pytest.mark.parametrize(
    "shape",
    [
        _answered_before_the_crash,
        _lost_long_ago,
        _ended_well,
        _never_started,
        _provider_failed,
        _result_in_the_events,
        _of_the_terminal,
        _nobody_ran_it,
    ],
)
def test_an_ordinary_turn_is_told_nothing(services, sid, monkeypatch, shape) -> None:
    shape(services, sid)
    assert _view(services, sid) is None
    model = FakeModel(scripted=[ANSWER, ANSWER])
    _run(services, monkeypatch, sid, model, GO_ON)
    _run(services, monkeypatch, sid, model, "and now?")
    assert [_notes(request) for request in model.requests] == [[], []]


def test_an_ordinary_turn_reads_as_little_in_a_long_conversation(
    services, work, monkeypatch
) -> None:
    read = {}
    for length in (4, 40):
        sid = services.sessions.new(work, forced_chat=True).id
        _turns(services, sid, 0, length)
        with monkeypatch.context() as patch:
            watched = _Read(services.ctx.db, patch)
            assert _view(services, sid) is None
        read[length] = (len(watched.messages), len(watched.events))
    assert read[4] == read[40] == (0, 2)


def test_one_that_ended_with_a_call_of_unknown_result_is_told(services, sid) -> None:
    _cut_off(services, sid, "turn_c", "c1")
    _event(services, sid, "turn_c", "turn.cancelled")
    view = _view(services, sid)
    assert (view["ended"], view["reasons"]) == ("cancelled", ["unknown_results"])
    assert [row["tool_call_id"] for row in view["unknown"]] == ["c1"]
    assert "Done: nothing has its result stored, to be checked." in render(view)


def test_one_that_somebody_stopped_is_not_taken_up_unasked(services, sid) -> None:
    _cut_off(services, sid, "turn_c", "c1")
    _event(services, sid, "turn_c", "turn.cancelled")
    note = render(_view(services, sid))
    assert note.startswith("The work before this turn was stopped on request: turn_c (")
    assert "only if the user asks for that above" in note and "to go on with" not in note


def _branched(services, sid: str) -> str:
    return services.sessions.fork(sid).session.id


def _written_down(services, sid: str) -> str:
    return import_session(services, json.dumps(export_session(services, sid))).id


COPIES = pytest.mark.parametrize("copied", [_branched, _written_down])


@COPIES
@pytest.mark.parametrize("ended", ["cancelled", "failed", "stopped", "cut"])
def test_a_copy_goes_on_as_its_original_did(services, sid, copied, ended) -> None:
    """It has the messages of its turns, and none of the events that say how they ended."""
    _turns(services, sid, 0, 2)
    for turn, call, result in (("turn_c", "c1", None), ("turn_d", "d1", '{"ok": true}')):
        _event(services, sid, turn, "turn.started")
        _say(services, sid, turn, "user", f"delete them: {call}", origin={"kind": "user"})
        _call(services, sid, turn, call, "shell.exec", result, argv=["rm"])
        if ended != "cut":
            _event(services, sid, turn, f"turn.{ended}")
        here = _view(services, sid)
        there = copied(services, sid)
        for copy in (there, copied(services, there)):
            view = _view(services, copy)
            assert (view and view["ended"], view and view["reasons"]) == (
                here and here["ended"],
                here and here["reasons"],
            )
        # Somebody ended it and nothing waits: only work that was cut is told of.
        assert (here is None) is (result is not None and ended != "cut")


@COPIES
def test_the_work_of_one_that_is_copied_as_it_works_is_not_the_copys(services, sid, copied) -> None:
    _cut_off(services, sid, "turn_c", "c1")
    with SessionTurnLock(lock_path(services.ctx.layout.dir("sessions"), sid), sid):
        there = copied(services, sid)
    assert _view(services, there) is None and _view(services, copied(services, there)) is None
    assert _view(services, sid)["ended"] == _view(services, copied(services, sid))["ended"] == "cut"


def test_a_document_that_does_not_say_how_its_turns_ended_is_not_taken_up(services, sid) -> None:
    """One of an earlier version."""
    _cut_off(services, sid, "turn_c", "c1")
    document = export_session(services, sid)
    del document["session"]["ends"]
    assert _view(services, import_session(services, json.dumps(document)).id) is None


def test_an_engine_that_closes_leaves_work_that_was_cut(services, sid) -> None:
    """Nobody stopped it: the app was closed, or its server started again."""
    asked = {"id": "c1", "name": "fs.read", "arguments": {"path": "a.txt"}}
    _event(services, sid, "turn_c", "turn.started")
    _say(services, sid, "turn_c", "user", "look at all of them", origin={"kind": "user"})
    _say(services, sid, "turn_c", "assistant", "", tool_calls=[asked])
    _say(services, sid, "turn_c", "tool", '{"ok": true}', tool_call_id="c1", name="fs.read")
    _event(services, sid, "turn_c", "turn.cancelled", reason="engine_exited")
    view = _view(services, sid)
    assert (view["ended"], view["reasons"], view["unknown"]) == ("cut", ["cut"], [])
    assert "turn_c was cut before it ended" in render(view)


def test_what_a_command_changed_before_the_cut_is_named(services, sid, work) -> None:
    record = services.sessions.show(sid)
    _event(services, sid, "turn_c", "turn.started")
    _say(services, sid, "turn_c", "user", "format it", origin={"kind": "user"})
    tracker = services.changes.begin(services, record, "turn_c")
    context = SimpleNamespace(
        cwd=work,
        kind="CHAT",
        project_root=None,
        profile=PermissionProfile.FULL_ACCESS,
        user_home=work.parent,
        worktree=None,
        private_roots=(),
    )
    seen = tracker.before_tool("shell.exec", {"command": "touch made.txt"}, context)
    (work / "made.txt").write_text("x", encoding="utf-8")
    tracker.after_tool(seen)
    door = {"name": "shell.exec", "arguments": {"argv": ["touch", "made.txt"]}}
    _call(services, sid, "turn_c", "c1", "tool.call", '{"ok": true}', **door)
    _call(services, sid, "turn_c", "c2", "tool.call", None, **door)
    orphans.reconcile(services, is_live=lambda turn: False)
    (work / "made.txt").write_text("y", encoding="utf-8")

    view = _view(services, sid)
    changed, ran = view["done"]
    assert [Path(path).name for path in changed["files"]] == ["made.txt"]
    # A call is named by the tool that it ran, not by the door it went through.
    assert [(row["tool"], row["target"]) for row in (ran, *view["unknown"])] == [
        ("shell.exec", "touch made.txt")
    ] * 2
    assert [row["code"] for row in view["changes"]] == ["file_changed"]


def test_a_turn_of_the_terminal_that_was_cut_is_told(services, sid) -> None:
    _say(services, sid, "turn_t", "user", "send it")
    _call(services, sid, "turn_t", "t1", "shell.exec", None, argv=["send"])
    assert _view(services, sid)["reasons"] == ["cut", "unknown_results"]
    # One that failed says so, and all it did has its result.
    _say(services, sid, "turn_u", "user", "again")
    failed = {"turn_id": "turn_u", "reason": "ProviderError"}
    agent_runtime._persist_event(services, sid, "TurnInterrupted", failed)
    assert _view(services, sid) is None
    # Hours later it is work that was left, also when half an answer is stored.
    _say(services, sid, "turn_u", "assistant", "[Interrupted model response] It is")
    assert _view(services, sid) is None
    services.ctx.clock.advance(PAUSE_S)
    view = _view(services, sid)
    assert (view["ended"], view["reasons"]) == ("failed", ["long_pause"])


def test_one_that_never_ran_does_not_take_its_place(services, sid) -> None:
    """The owner went on, and no model could be asked: the work is still the one before."""
    _cut_off(services, sid, "turn_c", "c1")
    _event(services, sid, "turn_n", "turn.started", message="go on")
    _event(services, sid, "turn_n", "turn.failed", error={"code": "NO_MODEL"})
    assert _view(services, sid)["turn_id"] == "turn_c"


def test_the_message_that_the_crash_took_is_the_request(services, sid) -> None:
    _turns(services, sid, 0, 2)
    _event(services, sid, "turn_z", "turn.started", message="send it to ana")
    orphans.reconcile(services, is_live=lambda turn: False)
    view = _view(services, sid)
    [request] = view["requests"]
    assert (request["turn_id"], request["text"]) == ("turn_z", "send it to ana")
    assert request["message_id"] is None


@pytest.mark.parametrize("left", [True, False])
def test_after_a_long_pause_only_work_that_was_left_is_told(services, sid, left) -> None:
    services.checklist.begin_turn(sid, "turn_1")
    steps = [{"id": "s1", "content": "Do it", "status": "pending" if left else "completed"}]
    services.checklist.replace(sid, steps)
    services.checklist.end_turn(sid)
    _turns(services, sid, 0, 2)
    services.ctx.clock.advance(PAUSE_S - 600)
    assert _view(services, sid) is None
    services.ctx.clock.advance(600)
    view = _view(services, sid)
    assert (view is not None) is left
    if left:
        assert (view["reasons"], view["ended"]) == (["long_pause"], "completed")
        assert view["requests"][0]["text"] == "look at 1"


def test_only_what_the_owner_wrote_is_the_owners_request(services, sid) -> None:
    def cut(turn: str, text: str, **origin) -> None:
        _event(services, sid, turn, "turn.started")
        _say(services, sid, turn, "user", text, origin={"kind": "user", **origin})

    _turns(services, sid, 0, 2)
    cut("turn_a", "Export it")
    _say(services, sid, "turn_a", "user", "as A4", origin={"kind": "user", "steer_id": "st_1"})
    cut("turn_b", "go on, please")
    cut("turn_c", "continue", source="auto_resume")
    cut("turn_d", "a brief", source="parent_message")
    cut("turn_e", "the goal", source="goal")
    services.ctx.session_repo.update_fields(sid, compact_state={"goal": "write a poem"})

    view = _view(services, sid)
    assert view["turn_id"] == "turn_e"
    # The one that counts is the last; what it goes on with comes before.
    assert [row["text"] for row in view["requests"]] == ["Export it", "as A4", "go on, please"]
    assert "poem" not in render(view)


def test_a_scheduled_run_leaves_it_for_the_turn_that_goes_on(services, sid, monkeypatch) -> None:
    _cut_off(services, sid, "turn_c", "c1")
    model = FakeModel(scripted=[ANSWER, ANSWER])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    session = agent_runtime.build_agent_session(
        services, services.sessions.show(sid), interactive=False
    )
    session.context.pending_origin = {"kind": "schedule", "task_name": "demo"}
    agent_runtime.run_turn(session, "the news of the day")
    session.end()
    _run(services, monkeypatch, sid, model, GO_ON)
    [scheduled], [note] = [_notes(r) or [None] for r in model.requests]
    assert scheduled is None and "turn_c was cut" in note


def test_a_check_counts_for_the_version_it_checked(services, sid, work) -> None:
    (work / "a.py").write_text("x = 1\n", encoding="utf-8")
    check = {"kind": "test", "command": "pytest -q", "session_ref": sid}
    services.verification.record(work, result="failed", **check)
    now = services.verification.record(work, result="passed", **check)
    services.verification.record(work, result="passed", kind="lint", session_ref="ses_other")
    _cut_off(services, sid, "turn_c", "c1")
    [found] = _view(services, sid)["checks"]
    assert (found["id"], found["result"], found["applies"]) == (now["id"], "passed", True)

    (work / "a.py").write_text("x = 2 + 2\n", encoding="utf-8")
    view = _view(services, sid)
    assert view["checks"][0]["applies"] is False
    assert {"code": "check", "id": now["id"]} in view["check_first"]
    assert "passed, for an earlier version of the files" in render(view)


def test_files_that_are_not_as_they_were_left_are_named(services, sid, work) -> None:
    same, other, gone, back = (work / f"{name}.txt" for name in ("same", "other", "gone", "back"))
    back.write_text("old", encoding="utf-8")
    for path, text in ((same, "a"), (other, "a"), (gone, "a"), (back, None)):
        _changed(services, sid, f"turn_{path.stem}", path, text)
    _cut_off(services, sid, "turn_c", "c1")
    assert _view(services, sid)["changes"] == []

    other.write_text("b", encoding="utf-8")
    gone.unlink()
    back.write_text("old", encoding="utf-8")
    view = _view(services, sid)
    assert {(row["code"], Path(row["path"]).name, row["turn_id"]) for row in view["changes"]} == {
        ("file_changed", "other.txt", "turn_other"),
        ("file_gone", "gone.txt", "turn_gone"),
        ("file_back", "back.txt", "turn_back"),
    }
    # The turn that was cut did nothing that has its result: these did.
    assert view["done"][0]["turn_id"] == "turn_back"


def test_the_branch_the_folder_and_the_computer_are_looked_at(
    services, sid, work, repo, monkeypatch
) -> None:
    project = services.sessions.start(repo).session.id
    _cut_off(services, project, "turn_c", "c1")
    tracker = BranchTracker(services.ctx.db, services.ctx.clock)
    tracker.record_work(repo, session_id=project, turn_id="turn_c", source="turn.start")
    assert _view(services, project)["changes"] == []
    _git(repo, "checkout", "-qb", "fix")
    moved = {"code": "branch_changed", "from": "main", "to": "fix", "turn_id": "turn_c"}
    assert _view(services, project)["changes"] == [moved]
    model = FakeModel(scripted=[ANSWER])
    [said] = _run(services, monkeypatch, project, model, GO_ON)
    assert "the branch was main in turn_c, and it is fix" in said
    # Where this one was, nothing says once another conversation worked there.
    _cut_off(services, project, "turn_d", "d1")
    tracker.record_work(repo, session_id="ses_other", turn_id="turn_o", source="turn.end")
    _git(repo, "checkout", "-q", "main")
    assert _view(services, project)["changes"] == []

    _cut_off(services, sid, "turn_c", "c1")
    at = datetime.fromtimestamp(services.ctx.clock.now() + 9).astimezone().isoformat()
    came = {"environment": {"name": "the laptop"}, "at": at}
    services.ctx.session_repo.set_continued_from(sid, came)
    [moved] = _view(services, sid)["changes"]
    assert (moved["code"], moved["from"]) == ("moved_here", "the laptop")
    services.ctx.session_repo.set_continued_from(sid, None)
    shutil.rmtree(work)
    assert [row["code"] for row in _view(services, sid)["changes"]] == ["folder_gone"]


def test_what_was_forgotten_is_not_told(services, sid) -> None:
    _turns(services, sid, 0, 2)
    _cut_off(services, sid, "turn_c", "c1")
    [asked] = [row for row in services.ctx.message_repo.list(sid) if row.content == "do c1"]
    services.ctx.memory_repo.source_suppression_insert(sid, asked.id, "2026-06-15T10:00:00Z")
    assert _view(services, sid) is None


def test_what_a_forgotten_turn_did_is_not_told(services, sid, work) -> None:
    _turns(services, sid, 0, 1)
    for turn, name in (("turn_f", "illness"), ("turn_g", "garden")):
        _say(services, sid, turn, "user", f"write of my {name}", origin={"kind": "user"})
        _changed(services, sid, turn, work / f"{name}.txt", "x")
        check = {"kind": "test", "command": f"check {name}.txt", "session_ref": sid}
        services.verification.record(work, result="passed", **check)
        _say(services, sid, turn, "assistant", "done")
        services.ctx.clock.advance(1)
    _cut_off(services, sid, "turn_c", "c1")
    for name in ("illness", "garden"):
        (work / f"{name}.txt").unlink()

    def told() -> set[str]:
        said = json.dumps(_view(services, sid))
        return {word for word in ("illness", "garden", "turn_f", "turn_g") if word in said}

    assert told() == {"illness", "garden", "turn_f", "turn_g"}
    [asked] = [row for row in services.ctx.message_repo.list(sid) if "illness" in row.content]
    services.ctx.memory_repo.source_suppression_insert(sid, asked.id, "2026-06-15T10:00:00Z")
    assert told() == {"garden", "turn_g"}


def test_the_note_has_a_size(services, sid, work) -> None:
    for name in range(30):
        _changed(services, sid, f"turn_{name}", work / f"{'long' * 20}-{name}.txt", "a")
        (work / f"{'long' * 20}-{name}.txt").write_text("b", encoding="utf-8")
        check = {"kind": "test", "command": f"check {name} " * 30, "session_ref": sid}
        services.verification.record(work, result="passed", **check)
    _event(services, sid, "turn_c", "turn.started")
    for n in range(4):
        _say(services, sid, "turn_c", "user", f"{n} " + "word " * 2000, origin={"kind": "user"})
    for n in range(12):
        said = '{"ok": true}' if n < 6 else None
        _call(services, sid, "turn_c", f"c{n}", "shell.exec", said, argv=["run", "x" * 500, str(n)])
    view = _view(services, sid)
    note = render(view)
    assert 1500 < len(note) <= MAX_CHARS
    assert "3 more" in note or "more." in note
    assert "Check before you repeat it or count on it: what those calls did" in note
    assert "not known how it ended: shell.exec run" in note


def test_a_client_asks_for_the_same_and_nothing_is_written(
    services, server, sid, work, monkeypatch
) -> None:
    numbers = count()

    def ask(**params):
        return server.handle_line(_req(f"v{next(numbers)}", "session.resume_view.get", params))

    _report_cut(services, sid, work)
    expected = _view(services, sid)
    before = services.ctx.db.query_one("SELECT total_changes() AS n")["n"]
    answer = ask(session_id=sid)
    assert answer.get("result") == {"view": expected}, answer
    assert services.ctx.db.query_one("SELECT total_changes() AS n")["n"] == before
    assert "ses_none" in ask(session_id="ses_none")["error"]["message"]
    # While a turn runs, or is being prepared, nothing was left: it is in hand.
    with monkeypatch.context() as patch:
        patch.setattr(server._turns, "has_active_turn", lambda session_id: session_id == sid)
        assert ask(session_id=sid)["result"] == {"view": None}
    with SessionTurnLock(lock_path(services.ctx.layout.dir("sessions"), sid), sid):
        answer = ask(session_id=sid)
        assert answer.get("result") == {"view": None}, answer


def test_a_turn_with_its_tools_leaves_nothing(services, sid, monkeypatch) -> None:
    look = ModelResponse(content="I look.", tool_calls=(ToolCall("g1", "fs.list", {"path": "."}),))
    _run(services, monkeypatch, sid, FakeModel(scripted=[look, ANSWER]), "look")
    assert len(_ids(services, sid)) > 3
    assert _view(services, sid) is None
