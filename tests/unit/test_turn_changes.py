from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol import orphans
from rinari.engine_protocol.server import EngineServer
from rinari.policy.engine import PermissionProfile
from rinari.shared.errors import InvalidUsageError
from rinari.storage.records import SessionEventRecord, SessionRecord


@pytest.fixture
def changes_runtime(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    user_home.mkdir()
    workspace.mkdir()
    services = build_services(app_ctx, user_home=user_home)
    provider = services.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="not-a-real-secret",
        )
    )
    model = services.models.add("fake", "fake-model", "fake-model")
    now = "2026-01-01T00:00:00Z"
    record = SessionRecord(
        id="ses_changes",
        kind="CHAT",
        title="changes",
        project_id=None,
        project_root_snapshot=None,
        created_cwd=str(workspace),
        current_cwd=str(workspace),
        provider_id=provider.id,
        model_id=model.id,
        profile_id="default",
        mode="build",
        state="active",
        compact_state=None,
        created_at=now,
        updated_at=now,
        last_active_at=now,
        permission_profile="full-access",
    )
    app_ctx.session_repo.insert(record)
    context = SimpleNamespace(
        cwd=workspace,
        kind="CHAT",
        project_root=None,
        profile=PermissionProfile.FULL_ACCESS,
        user_home=user_home,
        worktree=None,
        private_roots=(),
    )
    return services, record, context, workspace


def test_created_file_is_reviewable_and_conflict_safe_to_undo(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    target = workspace / "created.txt"
    tracker = services.changes.begin(services, record, "turn_created")

    observation = tracker.before_tool("fs.write", {"path": str(target)}, context)
    target.write_text("hello\n", encoding="utf-8")
    tracker.after_tool(observation)
    changeset = tracker.finalize()

    assert changeset is not None
    assert changeset["files"][0]["kind"] == "created"
    assert "before_blob_ref" not in changeset["files"][0]
    review = services.changes.review("turn_created")
    assert "+hello" in review["files"][0]["diff"]
    result = services.changes.undo("turn_created")
    assert result["status"] == "undone"
    assert not target.exists()


def test_has_changes_says_whether_a_project_file_really_changed(changes_runtime) -> None:
    # P1b: the completion gate asks this, so a turn that only made an image
    # or a capture (no project file changed) is not flagged as unverified.
    services, record, context, workspace = changes_runtime
    target = workspace / "same.txt"
    target.write_text("same\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_has_changes")
    assert tracker.has_changes() is False

    observation = tracker.before_tool("fs.write", {"path": str(target)}, context)
    target.write_text("same\n", encoding="utf-8")
    tracker.after_tool(observation)
    assert tracker.has_changes() is False

    observation = tracker.before_tool("fs.write", {"path": str(target)}, context)
    target.write_text("different\n", encoding="utf-8")
    tracker.after_tool(observation)
    assert tracker.has_changes() is True


def test_divergent_file_blocks_total_undo_and_is_audited(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    target = workspace / "existing.txt"
    target.write_text("before\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_conflict")

    observation = tracker.before_tool("fs.patch", {"path": str(target)}, context)
    target.write_text("agent\n", encoding="utf-8")
    tracker.after_tool(observation)
    tracker.finalize()
    target.write_text("user-after\n", encoding="utf-8")

    result = services.changes.undo("turn_conflict")
    assert result["status"] == "conflicted"
    assert result["applied"] == []
    assert result["conflicts"][0]["reason"] == "changed_after_turn"
    assert target.read_text(encoding="utf-8") == "user-after\n"
    row = services.ctx.db.query_one(
        "SELECT status FROM turn_change_undo_operations WHERE id = ?",
        (result["undo_operation_id"],),
    )
    assert row is not None and row["status"] == "conflicted"


def test_sensitive_file_never_exposes_content_or_supports_undo(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    target = workspace / ".env"
    target.write_text("SECRET=before\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_secret")

    observation = tracker.before_tool("fs.write", {"path": str(target)}, context)
    target.write_text("SECRET=after\n", encoding="utf-8")
    tracker.after_tool(observation)
    changeset = tracker.finalize()

    assert changeset is not None
    changed = services.changes.review("turn_secret")["files"][0]
    assert changed["sensitive"] is True
    assert changed["diff"] is None
    assert changed["undoable"] is False
    assert changed["conflict_reason"] == "sensitive_file"


def test_read_only_shell_does_not_create_changeset(changes_runtime) -> None:
    services, record, context, _workspace = changes_runtime
    tracker = services.changes.begin(services, record, "turn_read")
    observation = tracker.before_tool("shell.exec", {"command": "git status"}, context)
    assert observation is None
    assert tracker.finalize() is None


def test_shell_rename_is_one_change_and_can_be_reversed(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    source = workspace / "before.txt"
    target = workspace / "after.txt"
    source.write_text("same content\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_rename")

    observation = tracker.before_tool(
        "shell.exec", {"command": "Move-Item before.txt after.txt"}, context
    )
    source.rename(target)
    tracker.after_tool(observation)
    changeset = tracker.finalize()

    assert changeset is not None
    assert [(row["kind"], row["path"]) for row in changeset["files"]] == [("renamed", str(target))]
    result = services.changes.undo("turn_rename")
    assert result["status"] == "undone"
    assert source.read_text(encoding="utf-8") == "same content\n"
    assert not target.exists()


def _cut(services, record, turn_id: str, *more: str) -> list[tuple[str, dict]]:
    """The Engine went down in that turn; what the next one says of it."""
    for kind in ("turn.started", *more):
        payload = {"turn_id": turn_id, "tool_call_id": "c1", "tool": "shell.exec"}
        event = SessionEventRecord(
            id=services.ctx.ids.new("evt"),
            session_id=record.id,
            seq=0,
            type=kind,
            payload=payload,
            created_at="2026-01-01T00:00:00Z",
            turn_id=turn_id,
        )
        services.ctx.event_repo.insert(event)
    said: list[tuple[str, dict]] = []
    closed = orphans.reconcile(
        services, is_live=lambda _: False, emit=lambda name, payload: said.append((name, payload))
    )
    assert closed == [turn_id]
    return said


def test_what_a_turn_had_changed_is_there_after_a_cut(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    kept, made, again = (workspace / name for name in ("kept.txt", "made.txt", "again.txt"))
    kept.write_text("one\n", encoding="utf-8")
    again.write_text("same\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_cut")

    def leaves(tool, path, text, **arguments) -> None:
        seen = tracker.before_tool(tool, arguments or {"path": str(path)}, context)
        path.write_text(text, encoding="utf-8")
        tracker.after_tool(seen)

    leaves("fs.write", kept, "two\n")
    leaves("shell.exec", made, "new\n", command="touch made.txt")
    leaves("fs.write", again, "other\n")
    leaves("fs.write", again, "same\n")
    # While it runs there is no list of it to review, or to undo.
    for ask in (services.changes.get, services.changes.undo):
        with pytest.raises(InvalidUsageError, match="not found"):
            ask("turn_cut")

    changed, failed = _cut(services, record, "turn_cut")
    assert (changed[0], failed[0]) == ("turn.changes.completed", "turn.failed")
    assert (changed[1]["additions"], changed[1]["deletions"]) == (2, 1)
    assert not changed[1]["warnings"] or "cut" not in changed[1]["warnings"][-1]
    files = {row["absolute_path"]: row for row in services.changes.review("turn_cut")["files"]}
    assert {path: row["kind"] for path, row in files.items()} == {
        str(kept): "modified",
        str(made): "created",
    }
    assert "+two" in files[str(kept)]["diff"] and "+new" in files[str(made)]["diff"]
    assert services.changes.undo("turn_cut")["status"] == "undone"
    assert kept.read_text(encoding="utf-8") == "one\n" and not made.exists()


def test_a_cut_while_a_tool_ran_says_that_something_may_be_missing(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    tracker = services.changes.begin(services, record, "turn_cut")
    seen = tracker.before_tool("fs.write", {"path": "a.txt"}, context)
    (workspace / "a.txt").write_text("a", encoding="utf-8")
    tracker.after_tool(seen)
    cancelled, changed, _ = _cut(services, record, "turn_cut", "tool.requested")
    assert (cancelled[0], changed[0]) == ("tool.cancelled", "turn.changes.completed")
    assert changed[1]["attribution_complete"] is False and changed[1]["undoable"] is False
    assert "may be missing" in changed[1]["warnings"][-1]
    # One that changed nothing has nothing to say.
    assert [name for name, _ in _cut(services, record, "turn_idle")] == ["turn.failed"]


def test_a_file_that_is_not_compared_says_no_numbers(changes_runtime, monkeypatch) -> None:
    services, record, context, workspace = changes_runtime
    data, large, small = (workspace / name for name in ("data.json", "large.txt", "small.txt"))
    lines = [f'  "key_{n % 300}": true,' for n in range(30_000)]
    data.write_text("\n".join(lines), encoding="utf-8")
    monkeypatch.setattr("rinari.changes.tracker.MAX_SNAPSHOT_BYTES", 2 * data.stat().st_size)
    large.write_text("x\n" * data.stat().st_size, encoding="utf-8")
    small.write_text("one\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_data")
    seen = tracker.before_tool("shell.exec", {"command": "touch data.json"}, context)
    here_and_there = [f"{line} " if n % 100 == 0 else line for n, line in enumerate(lines)]
    data.write_text("\n".join(here_and_there), encoding="utf-8")
    large.write_text("y\n", encoding="utf-8")
    small.write_text("two\n", encoding="utf-8")
    tracker.after_tool(seen)

    changeset = tracker.finalize()
    assert changeset is not None
    said = {row["path"]: (row["additions"], row["deletions"]) for row in changeset["files"]}
    assert {Path(path).name: counts for path, counts in said.items()} == {
        "data.json": (None, None),
        "large.txt": (None, None),
        "small.txt": (1, 1),
    }
    assert (changeset["additions"], changeset["deletions"]) == (1, 1)
    undone = services.changes.undo("turn_data", apply_safe_only=True)
    assert {Path(path).name for path in undone["applied"]} == {"data.json", "small.txt"}
    assert data.read_text(encoding="utf-8") == "\n".join(lines)


def test_a_file_put_back_as_it_was_leaves_no_copy(changes_runtime) -> None:
    """No list names it, so nothing would remove it with its conversation."""
    services, record, context, workspace = changes_runtime
    private, other = workspace / "private.txt", workspace / "other.txt"
    for path in (private, other):
        path.write_text("private words\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_back")

    def written(path, text: str) -> int:
        seen = tracker.before_tool("fs.write", {"path": str(path)}, context)
        path.write_text(text, encoding="utf-8")
        tracker.after_tool(seen)
        kept = (services.ctx.layout.root / "change-blobs").rglob("*")
        return sum(copy.is_file() for copy in kept)

    assert written(private, "x\n") == 1 == written(other, "y\n")
    # The other file is still another, and its copy is the same one.
    assert written(private, "private words\n") == 1
    assert written(other, "private words\n") == 0
    assert written(private, "z\n") == 1
    changeset = tracker.finalize()
    assert [row["absolute_path"] for row in changeset["files"]] == [str(private)]
    services.changes.undo("turn_back")
    assert private.read_text(encoding="utf-8") == "private words\n"


def test_a_turn_that_ends_has_one_list(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    before, after = workspace / "before.txt", workspace / "after.txt"
    before.write_text("same\n", encoding="utf-8")
    tracker = services.changes.begin(services, record, "turn_moved")
    seen = tracker.before_tool("shell.exec", {"command": "mv before.txt after.txt"}, context)
    before.rename(after)
    tracker.after_tool(seen)
    [running] = services.ctx.turn_change_repo.list_by_session(record.id)
    assert (running["status"], len(running["files"])) == ("open", 2)
    changeset = tracker.finalize()
    assert changeset is not None
    [ended] = services.ctx.turn_change_repo.list_by_session(record.id)
    assert (ended["id"], ended["status"]) == (running["id"], "active")
    assert (
        [row["kind"] for row in ended["files"]]
        == ["renamed"]
        == [row["kind"] for row in changeset["files"]]
    )


def test_protocol_reads_changes_and_timeline_keeps_it_nonterminal(changes_runtime) -> None:
    services, record, context, workspace = changes_runtime
    target = workspace / "protocol.txt"
    tracker = services.changes.begin(services, record, "turn_protocol")
    observation = tracker.before_tool("fs.write", {"path": str(target)}, context)
    target.write_text("protocol\n", encoding="utf-8")
    tracker.after_tool(observation)
    changeset = tracker.finalize()
    assert changeset is not None
    server = EngineServer(services)
    server.turns.emit_persisted_activity(
        "turn.changes.completed",
        session_id=record.id,
        turn_id="turn_protocol",
        payload=changeset,
    )

    response = server.handle_line(
        json.dumps(
            {
                "id": "req_changes",
                "method": "turn.changes.get",
                "params": {"turn_id": "turn_protocol"},
            }
        )
    )
    assert response is not None and response["ok"] is True
    assert response["result"]["files"][0]["path"] == str(target)
    timeline = server.handle_line(
        json.dumps(
            {
                "id": "req_timeline",
                "method": "session.timeline",
                "params": {"ref": record.id},
            }
        )
    )
    assert timeline is not None and timeline["ok"] is True
    turn = timeline["result"]["turns"][0]
    assert turn["status"] == "running"
    assert turn["items"][0]["event"] == "turn.changes.completed"


def test_private_restore_blob_is_content_address_verified(changes_runtime) -> None:
    services, _record, _context, _workspace = changes_runtime
    reference = services.changes.blobs.put(b"trusted")
    target = services.changes.blobs.root / reference[:2] / reference
    target.write_bytes(b"tampered")
    with pytest.raises(OSError, match="integrity"):
        services.changes.blobs.read(reference)
