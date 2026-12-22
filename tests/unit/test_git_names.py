"""A file is called what it is called, accents and all (2026-12 review).

Git escapes a name that is not plain ASCII unless it is asked not to. Read as
it came, `configuración.md` was `configuraci\\303\\263n.md` in «Changes», with an
empty diff, and what the owner had pending in it was not known to be theirs.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from rinari.agents.worktree_manager import WorktreeManager
from rinari.engine_protocol.workspace import git_diff, git_files
from rinari.projects.worktree import WorktreeGuard, snapshot_worktree
from rinari.shared.git_names import listed, status_entries, unquoted
from rinari.storage.records import WorktreeBaselineRecord

from .test_checkpoints import _session

NAMES = ("configuración.md", "año nuevo.txt", "日本語.txt", "app/[id]/página.tsx", "plain.txt")


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.test"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=root, capture_output=True, encoding="utf-8", check=True
    )
    return done.stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    (root / "app" / "[id]").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    # What a user may have set for their own terminal does not change ours.
    _git(root, "config", "core.quotepath", "true")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "user.email", "t@example.test")
    for name in NAMES:
        (root / name).write_text("one\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_a_listing_is_read_by_its_records() -> None:
    records = ("## main", " M a -> b.md", "R  new.md", "old.md", "?? mod/", "?? año.md", "")
    assert status_entries("\0".join(records)) == [
        (" M", "a -> b.md"),
        ("R ", "new.md"),
        ("??", "mod/"),
        ("??", "año.md"),
    ]
    assert status_entries("") == [] == listed("")
    assert listed("b.md\0a.md\0b.md\0") == ["a.md", "b.md"]


def test_a_name_kept_escaped_is_read_as_it_is_on_disk() -> None:
    assert unquoted("configuraci\\303\\263n.md") == "configuración.md"
    assert unquoted('d\\303\\255as \\"x\\"\\t\\\\y.md') == 'días "x"\t\\y.md'
    for name in ("plain.md", "año.md", "a\\b.md", "bad\\377\\376.md"):
        assert unquoted(name) == name


def test_what_changed_is_listed_by_name_and_its_diff_is_not_empty(repo) -> None:
    for name in NAMES:
        (repo / name).write_text("two\n", encoding="utf-8")
    (repo / "sin añadir.md").write_text("new\n", encoding="utf-8")
    shown = {row["path"]: row for row in git_files(repo).files}
    assert set(shown) == {*NAMES, "sin añadir.md"}
    assert shown["sin añadir.md"]["staged"] == shown["sin añadir.md"]["unstaged"] == "?"
    for name in NAMES:
        diff = git_diff(repo, name)["diff"]
        assert "+two" in diff and f"b/{name}" in diff, name
    state = git_files(repo)
    assert (state.branch, state.dirty, state.detached) == ("main", True, False)


def test_a_renamed_file_is_the_one_there_is_now(repo) -> None:
    _git(repo, "mv", "configuración.md", "ajustes del año.md")
    [row] = git_files(repo).files
    assert (row["path"], row["staged"], row["unstaged"]) == ("ajustes del año.md", "R", None)
    assert snapshot_worktree(repo)["ajustes del año.md"][1] is not None


def test_what_the_owner_had_pending_is_theirs_whatever_its_name(app_ctx, repo) -> None:
    """With accents it was nobody's: written over without a word in a project's mode."""
    for name in NAMES[:3]:
        (repo / name).write_text("mine\n", encoding="utf-8")
    baseline = snapshot_worktree(repo)
    assert set(baseline) == set(NAMES[:3])
    guard = WorktreeGuard(repo, baseline)
    assert {guard.classify(repo / name) for name in NAMES[:3]} == {"user-dirty"}
    assert guard.classify(repo / "plain.txt") is None
    # The baseline of a conversation from before was kept as git had escaped it.
    status, sha = baseline["configuración.md"]
    old = WorktreeBaselineRecord(
        _session(app_ctx, repo), "configuraci\\303\\263n.md", status, sha, "2026-01-01T00:00:01Z"
    )
    app_ctx.worktree_repo.insert_many(old.session_id, [old])
    [row] = app_ctx.worktree_repo.list(old.session_id)
    guard = WorktreeGuard(repo, {row.path: (row.git_status, row.blob_sha)})
    assert guard.classify(repo / "configuración.md") == "user-dirty"


def test_what_a_copy_changed_and_what_collides_is_told_by_name(repo) -> None:
    manager = WorktreeManager(repo)
    info = manager.create("agt_001")
    (info.path / "configuración.md").write_text("theirs\n", encoding="utf-8")
    (info.path / "nota añadida.md").write_text("new\n", encoding="utf-8")
    assert manager.changed_files(info) == ["configuración.md", "nota añadida.md"]
    assert manager.commit_result(info, "change")["committed"] is True
    assert manager.changed_files_against_base(info) == ["configuración.md", "nota añadida.md"]
    assert manager.branch_files(info.branch, None) == ["configuración.md", "nota añadida.md"]
    (repo / "configuración.md").write_text("mine\n", encoding="utf-8")
    assert manager.uncommitted_files() == ["configuración.md"]
    _git(repo, "commit", "-qam", "mine")
    merged = manager.try_merge(info)
    assert (merged["merged"], merged["conflicts"]) == (False, ["configuración.md"])
    assert manager.abort_merge() is True
