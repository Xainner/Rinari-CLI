import base64
import errno
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from rinari.checkpoints import core
from rinari.checkpoints.service import CheckpointService
from rinari.shared.errors import InvalidUsageError


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.t")
    _git(root, "config", "user.name", "t")
    (root / "committed.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", "committed.py")
    _git(root, "commit", "-qm", "init")
    return root


def _session(app_ctx, project_root: Path) -> str:
    from rinari.storage.records import SessionRecord

    now = "2026-01-01T00:00:00Z"
    rec = SessionRecord(
        id="ses_ckpt",
        kind="PROJECT",
        title="t",
        project_id=None,
        project_root_snapshot=str(project_root),
        created_cwd=str(project_root),
        current_cwd=str(project_root),
        provider_id="",
        model_id="",
        profile_id="",
        mode="default",
        state="active",
        compact_state=None,
        created_at=now,
        updated_at=now,
        last_active_at=now,
    )
    app_ctx.session_repo.insert(rec)
    return "ses_ckpt"


def test_create_and_restore_agent_change(app_ctx, repo):
    # session baseline captured while tree is clean
    from rinari.projects.worktree import snapshot_worktree
    from rinari.storage.records import WorktreeBaselineRecord

    sid = _session(app_ctx, repo)
    entries = snapshot_worktree(repo)  # empty (clean)
    base_now = "2026-01-01T00:00:01Z"
    recs = [
        WorktreeBaselineRecord(
            session_id=sid,
            path=p,
            git_status=status,
            blob_sha=sha,
            created_at=base_now,
        )
        for p, (status, sha) in entries.items()
    ]
    app_ctx.worktree_repo.insert_many(sid, recs)

    # agent modifies a committed file + creates a new file
    (repo / "committed.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "new.py").write_text("y = 2\n", encoding="utf-8")

    service = CheckpointService(app_ctx)
    cp = service.create(repo, label="before break", session_id=sid)
    assert cp["agent_changes"] == 2
    assert cp["user_owned"] == 0

    # then the agent breaks things further
    (repo / "committed.py").write_text("x = 999\n", encoding="utf-8")
    (repo / "new.py").write_text("boom\n", encoding="utf-8")

    preview = service.restore(repo, checkpoint_id=cp["id"], preview=True)
    assert all(op["action"] == "restore" for op in preview["operations"])

    result = service.restore(repo, checkpoint_id=cp["id"])
    assert sorted(result["applied"]) == ["committed.py", "new.py"]
    assert (repo / "committed.py").read_text() == "x = 2\n"
    assert (repo / "new.py").read_text() == "y = 2\n"
    assert result["skipped"] == []


def test_user_owned_not_touched(app_ctx, repo):
    from rinari.projects.worktree import snapshot_worktree
    from rinari.storage.records import WorktreeBaselineRecord

    # user had a dirty file before the session
    (repo / "user.txt").write_text("user work\n", encoding="utf-8")
    sid = _session(app_ctx, repo)
    entries = snapshot_worktree(repo)
    assert "user.txt" in entries
    base_now = "2026-01-01T00:00:01Z"
    app_ctx.worktree_repo.insert_many(
        sid,
        [
            WorktreeBaselineRecord(
                session_id=sid, path=p, git_status=s, blob_sha=sha, created_at=base_now
            )
            for p, (s, sha) in entries.items()
        ],
    )
    # agent adds a new file
    (repo / "agent.txt").write_text("agent work\n", encoding="utf-8")

    service = CheckpointService(app_ctx)
    cp = service.create(repo, session_id=sid)
    assert cp["user_owned"] >= 1

    # later, agent destroys user.txt and its own file
    (repo / "user.txt").write_text("DESTROYED\n", encoding="utf-8")
    (repo / "agent.txt").write_text("gone\n", encoding="utf-8")

    # Without allow-mixed, user.txt is skipped (user-owned: untracked at
    # baseline), agent.txt is restored.
    result = service.restore(repo, checkpoint_id=cp["id"])
    assert any(s["path"] == "user.txt" for s in result["skipped"])
    assert (repo / "user.txt").read_text() == "DESTROYED\n"  # untouched
    assert (repo / "agent.txt").read_text() == "agent work\n"


def test_mixed_allows_rewrite(app_ctx, repo):
    from rinari.projects.worktree import snapshot_worktree
    from rinari.storage.records import WorktreeBaselineRecord

    # Tracked file, user-dirty at baseline (content differs from HEAD).
    (repo / "mixed.txt").write_text("v0\n", encoding="utf-8")
    _git(repo, "add", "mixed.txt")
    _git(repo, "commit", "-qm", "add mixed")
    (repo / "mixed.txt").write_text("v1-user\n", encoding="utf-8")
    sid = _session(app_ctx, repo)
    entries = snapshot_worktree(repo)
    now = "2026-01-01T00:00:01Z"
    app_ctx.worktree_repo.insert_many(
        sid,
        [
            WorktreeBaselineRecord(
                session_id=sid, path=p, git_status=s, blob_sha=sha, created_at=now
            )
            for p, (s, sha) in entries.items()
        ],
    )
    (repo / "mixed.txt").write_text("v2-in-session\n", encoding="utf-8")
    service = CheckpointService(app_ctx)
    cp = service.create(repo, session_id=sid)

    (repo / "mixed.txt").write_text("v3\n", encoding="utf-8")
    result = service.restore(repo, checkpoint_id=cp["id"], allow_mixed=True)
    assert (repo / "mixed.txt").read_text() == "v2-in-session\n"
    assert result["skipped"] == []


def test_requires_git(app_ctx, tmp_path):
    plain = tmp_path / "nongit"
    plain.mkdir()
    service = CheckpointService(app_ctx)
    with pytest.raises(InvalidUsageError):
        service.create(plain, session_id="ses_x")


def test_list_and_remove(app_ctx, repo):
    sid = _session(app_ctx, repo)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    service = CheckpointService(app_ctx)
    cp1 = service.create(repo, session_id=sid)
    cp2 = service.create(repo, session_id=sid)
    items = service.list(repo)
    assert [c["id"] for c in items] == [cp2["id"], cp1["id"]]
    assert service.remove(cp1["id"]) is True
    assert service.remove(cp1["id"]) is False
    assert service.remove("missing") is False


def test_plan_restore_classifies(app_ctx, repo):
    entries = [
        core.CheckpointEntry("a.py", core.OWNERSHIP_AGENT, " M", None, b"a = 1\n", True),
        core.CheckpointEntry("u.py", core.OWNERSHIP_USER, "??", None, b"u\n", True),
        core.CheckpointEntry("m.py", core.OWNERSHIP_MIXED, " M", None, b"m\n", True),
        core.CheckpointEntry("d.py", core.OWNERSHIP_AGENT, "??", None, None, False),
    ]
    ops = core.plan_restore(entries, allow_mixed=False)
    by_path = {op.path: op.action for op in ops}
    assert by_path["a.py"] == "restore"
    assert by_path["u.py"] == "skip"
    assert by_path["m.py"] == "skip"
    assert by_path["d.py"] == "delete"
    assert (
        core.apply_restore(
            repo, core.CheckpointEntry("d.py", core.OWNERSHIP_AGENT, "??", None, None, False)
        )
        == "noop"
    )


# -- what is put back, and what is never removed (2026-12 review) ------------------


@pytest.fixture
def made(app_ctx, repo):
    """The service, and what makes a checkpoint of what is there now: all the agent's."""
    sid = _session(app_ctx, repo)
    service = CheckpointService(app_ctx)
    return service, lambda: service.create(repo, session_id=sid)["id"]


def _actions(service, repo, checkpoint_id) -> dict[str, tuple[str, str]]:
    plan = service.restore(repo, checkpoint_id=checkpoint_id, preview=True)
    return {op["path"]: (op["action"], op["code"]) for op in plan["operations"]}


def test_a_new_folder_and_an_empty_file_are_put_back_not_removed(made, repo) -> None:
    """The folder was kept as one path with no content, and an empty content was read
    as none: restoring removed both."""
    service, create = made
    (repo / "mod" / "sub").mkdir(parents=True)
    (repo / "mod" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "mod" / "sub" / "año nuevo.md").write_text("uno\n", encoding="utf-8")
    (repo / "empty.py").write_text("", encoding="utf-8")
    (repo / "same.py").write_text("s = 1\n", encoding="utf-8")
    point = create()
    (repo / "mod" / "a.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "mod" / "after.py").write_text("later\n", encoding="utf-8")
    (repo / "mod" / "sub" / "año nuevo.md").unlink()
    (repo / "empty.py").write_text("no longer\n", encoding="utf-8")
    assert _actions(service, repo, point) == {
        "empty.py": ("restore", "agent"),
        "mod/a.py": ("restore", "agent"),
        "mod/sub/año nuevo.md": ("restore", "agent"),
        "same.py": ("noop", "same"),
    }
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == ["empty.py", "mod/a.py", "mod/sub/año nuevo.md"]
    assert (repo / "mod" / "a.py").read_text("utf-8") == "a = 1\n"
    assert (repo / "mod" / "after.py").read_text("utf-8") == "later\n"
    assert (repo / "mod" / "sub" / "año nuevo.md").read_text("utf-8") == "uno\n"
    assert (repo / "empty.py").read_bytes() == b""


def test_what_could_not_be_kept_is_said_and_left_alone(made, repo, monkeypatch) -> None:
    """A big file came back cut at the limit."""
    service, create = made
    monkeypatch.setattr(core, "MAX_SNAPSHOT_BYTES", 10)
    monkeypatch.setattr(core, "MAX_CHECKPOINT_BYTES", 12)
    for name, size in (("big.bin", 10), ("one.bin", 9), ("two.bin", 9)):
        (repo / name).write_bytes(b"x" * size)
    nested = repo / "nested"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / "inside.py").write_text("i = 1\n", encoding="utf-8")
    point = create()
    kept = {row["path"]: row["bytes"] for row in service.show(point)["files"]}
    assert kept == {"big.bin": None, "nested": None, "one.bin": 9, "two.bin": None}
    for name in kept:
        if name != "nested":
            (repo / name).write_bytes(b"now")
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == ["one.bin"]
    assert {(row["path"], row["code"]) for row in result["skipped"]} == {
        ("big.bin", "not_kept"),
        ("nested", "not_kept"),
        ("two.bin", "not_kept"),
    }
    assert (repo / "big.bin").read_bytes() == b"now" and (nested / "inside.py").is_file()


def test_what_the_agent_had_deleted_is_deleted_again_and_never_a_folder(made, repo) -> None:
    service, create = made
    (repo / "committed.py").unlink()
    point = create()
    assert _actions(service, repo, point) == {"committed.py": ("noop", "same")}
    (repo / "committed.py").write_text("back\n", encoding="utf-8")
    assert _actions(service, repo, point) == {"committed.py": ("delete", "agent")}
    assert service.restore(repo, checkpoint_id=point)["applied"] == ["committed.py"]
    assert not (repo / "committed.py").exists()
    (repo / "committed.py").mkdir()
    (repo / "committed.py" / "mine.txt").write_text("mine\n", encoding="utf-8")
    [left] = service.restore(repo, checkpoint_id=point)["skipped"]
    assert left["code"] == "failed" and "folder" in left["reason"]
    assert (repo / "committed.py" / "mine.txt").is_file()


def test_one_file_that_cannot_be_written_does_not_stop_the_rest(made, repo) -> None:
    service, create = made
    for name in ("a.py", "b.py"):
        (repo / name).write_text("1\n", encoding="utf-8")
    point = create()
    (repo / "a.py").unlink()
    (repo / "a.py").mkdir()
    (repo / "b.py").write_text("2\n", encoding="utf-8")
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == ["b.py"]
    assert [(row["path"], row["code"]) for row in result["skipped"]] == [("a.py", "failed")]


def test_a_checkpoint_made_before_does_not_remove_what_it_did_not_keep(app_ctx, made, repo) -> None:
    """Rows of a 0.4.5: a folder and an unread file have no content, like a deleted one."""
    service, create = made
    (repo / "kept.py").write_text("k = 1\n", encoding="utf-8")
    point = create()
    cut = base64.b64encode(b"x" * core.MAX_SNAPSHOT_BYTES).decode()
    for path, status, blob in (
        ("mod", "??", None),
        ("con espacio \\303\\261.txt", "??", None),
        ("big.bin", "??", cut),
        ("empty.py", "??", ""),
        ("gone.py", "D", None),
    ):
        app_ctx.db.execute(
            "INSERT INTO checkpoint_files (checkpoint_id, path, ownership, prior_status, "
            "prior_blob) VALUES (?, ?, 'agent', ?, ?)",
            (point, path, status, blob),
        )
    (repo / "mod").mkdir()
    (repo / "mod" / "a.py").write_text("a\n", encoding="utf-8")
    for name in ("big.bin", "empty.py", "gone.py"):
        (repo / name).write_text("now\n", encoding="utf-8")
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == ["empty.py", "gone.py"]
    assert {row["code"] for row in result["skipped"]} == {"not_kept"}
    assert (repo / "mod" / "a.py").is_file()
    assert (repo / "big.bin").read_text("utf-8") == "now\n"
    assert (repo / "empty.py").read_bytes() == b"" and not (repo / "gone.py").exists()


def test_a_folder_of_the_owner_is_one_path_and_nothing_of_it_is_kept(app_ctx, repo) -> None:
    from rinari.projects.worktree import snapshot_worktree
    from rinari.storage.records import WorktreeBaselineRecord

    (repo / "datos año").mkdir()
    (repo / "datos año" / "uno.csv").write_text("1\n", encoding="utf-8")
    sid = _session(app_ctx, repo)
    app_ctx.worktree_repo.insert_many(
        sid,
        [
            WorktreeBaselineRecord(sid, path, status, sha, "2026-01-01T00:00:01Z")
            for path, (status, sha) in snapshot_worktree(repo).items()
        ],
    )
    (repo / "datos año" / "dos.csv").write_text("2\n", encoding="utf-8")
    (repo / "agent.py").write_text("a\n", encoding="utf-8")
    service = CheckpointService(app_ctx)
    point = service.create(repo, session_id=sid)
    assert (point["agent_changes"], point["user_owned"]) == (1, 1)
    files = {row["path"]: row for row in service.show(point["id"])["files"]}
    assert files["datos año"]["ownership"] == "user" and files["datos año"]["bytes"] is None
    assert _actions(service, repo, point["id"])["datos año"] == ("skip", "user")


def test_a_checkpoint_that_cannot_cover_the_changes_is_not_made(made, repo, monkeypatch) -> None:
    service, create = made
    for name in ("a.py", "b.py", "c.py"):
        (repo / name).write_text("1\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(core, "MAX_CHECKPOINT_FILES", 2)
        patch.setattr(core, "_sha256_bounded", lambda path: pytest.fail("it was read"))
        with pytest.raises(InvalidUsageError, match="Too many changed files"):
            create()
    (repo / ".git" / "HEAD").write_text("broken", encoding="utf-8")
    with pytest.raises(InvalidUsageError, match="Git could not list"):
        create()
    assert service.list(repo) == []


def test_new_files_git_is_set_not_to_list_are_left_out(repo) -> None:
    """The owner's are not in the baseline either: they would count as the agent's."""
    _git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "notes.md").write_text("of the owner\n", encoding="utf-8")
    (repo / "committed.py").write_text("x = 2\n", encoding="utf-8")
    assert [entry.path for entry in core.classify_worktree(repo, {})] == ["committed.py"]


def test_nothing_out_of_the_project_is_touched_through_a_folder_that_is_a_link_now(
    made, repo, tmp_path
) -> None:
    service, create = made
    docs, elsewhere = repo / "docs", tmp_path / "elsewhere"
    for folder in (docs, elsewhere):
        folder.mkdir()
        (folder / "gone.md").write_text("of the owner\n", encoding="utf-8")
    (elsewhere / "kept.md").write_text("of the owner\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "docs")
    (docs / "gone.md").unlink()
    (docs / "kept.md").write_text("of the agent\n", encoding="utf-8")
    point = create()
    (docs / "kept.md").unlink()
    docs.rmdir()
    if os.name == "nt":  # a junction: a link needs a permission there
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", docs, elsewhere], check=True, stdout=subprocess.DEVNULL
        )
    else:
        docs.symlink_to(elsewhere, target_is_directory=True)
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == []
    reason = "could not be written: its folder is a link to another place now"
    assert [(row["path"], row["code"], row["reason"]) for row in result["skipped"]] == [
        ("docs/gone.md", "failed", reason),
        ("docs/kept.md", "failed", reason),
    ]
    assert {path.name: path.read_text(encoding="utf-8") for path in elsewhere.iterdir()} == {
        "gone.md": "of the owner\n",
        "kept.md": "of the owner\n",
    }


def test_a_link_where_the_file_was_is_replaced_not_written_through(made, repo, tmp_path) -> None:
    service, create = made
    other = tmp_path / "other.py"
    other.write_text("of the owner\n", encoding="utf-8")
    (repo / "a.py").write_text("1\n", encoding="utf-8")
    point = create()
    (repo / "a.py").unlink()
    try:
        (repo / "a.py").symlink_to(other)
    except OSError:
        pytest.skip("a link needs a permission here")
    assert service.restore(repo, checkpoint_id=point)["applied"] == ["a.py"]
    assert not (repo / "a.py").is_symlink()
    assert (repo / "a.py").read_text(encoding="utf-8") == "1\n"
    assert other.read_text(encoding="utf-8") == "of the owner\n"


def test_a_write_that_fails_half_way_leaves_the_file_as_it_was(made, repo, monkeypatch) -> None:
    service, create = made
    (repo / "a.py").write_text("one\n", encoding="utf-8")
    point = create()
    (repo / "a.py").write_text("two\n", encoding="utf-8")

    def full(path: Path, content: bytes) -> None:
        with open(path, "wb") as out:
            out.write(content[:1])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", full)
    result = service.restore(repo, checkpoint_id=point)
    assert result["applied"] == []
    assert [(row["path"], row["reason"]) for row in result["skipped"]] == [
        ("a.py", "could not be written: No space left on device")
    ]
    assert (repo / "a.py").read_text(encoding="utf-8") == "two\n"
    assert sorted(path.name for path in repo.iterdir()) == [".git", "a.py", "committed.py"]


@pytest.mark.skipif(os.name == "nt", reason="a file has no such permission there")
def test_a_program_that_is_put_back_can_still_be_run(made, repo) -> None:
    service, create = made
    (repo / "run.sh").write_text("echo one\n", encoding="utf-8")
    (repo / "run.sh").chmod(0o755)
    point = create()
    (repo / "run.sh").write_text("echo two\n", encoding="utf-8")
    assert service.restore(repo, checkpoint_id=point)["applied"] == ["run.sh"]
    assert (repo / "run.sh").read_text(encoding="utf-8") == "echo one\n"
    assert (repo / "run.sh").stat().st_mode & 0o111 == 0o111


def test_the_conversation_of_a_folder_is_found_however_many_came_after(app_ctx, repo) -> None:
    mine = app_ctx.session_repo.get(_session(app_ctx, repo))
    other = str(repo.parent / "other")
    for n in range(60):
        newer = replace(
            mine,
            id=f"ses_{n}",
            project_root_snapshot=other,
            current_cwd=other,
            last_active_at="2026-01-02T00:00:00Z",
        )
        app_ctx.session_repo.insert(newer)
    made = CheckpointService(app_ctx).create(repo)
    row = app_ctx.db.query_one("SELECT session_ref FROM checkpoints WHERE id = ?", (made["id"],))
    assert row["session_ref"] == mine.id
