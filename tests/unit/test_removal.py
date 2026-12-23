"""`remove` takes a folder whole, or as much of it as can go now."""

from __future__ import annotations

import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from rinari.shared import removal
from rinari.shared.removal import Removal, inside, is_folder, remove


def _write(path: Path, text: str = "hello") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _link(link: Path, target: Path) -> None:
    """A link to a folder: a junction on Windows, where a link asks for privileges."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@contextmanager
def open_elsewhere(path: Path, monkeypatch: pytest.MonkeyPatch):
    """A file that cannot be removed now. On Windows, one that a program has open;
    elsewhere that stops nobody, so there it is only said."""
    if os.name == "nt":
        with path.open("rb"):
            yield
        return
    real = removal._drop
    with monkeypatch.context() as patch:
        patch.setattr(removal, "_drop", lambda how, item: Path(item) != path and real(how, item))
        yield


def test_all_of_a_folder_goes_with_what_git_leaves_read_only(tmp_path) -> None:
    folder = tmp_path / "chat"
    _write(folder / "notes.md")
    _write(folder / "deep" / "er" / "data.csv")
    packed = _write(folder / "repo" / ".git" / "objects" / "ab" / "cdef")
    packed.chmod(stat.S_IREAD)
    _write(folder / "locked" / "a.txt").parent.chmod(stat.S_IREAD | stat.S_IEXEC)
    (folder / "empty").mkdir()

    assert remove(folder) == Removal(removed=4)
    assert not folder.exists()
    assert remove(folder) == Removal()  # Gone already: nothing to say.
    assert remove(_write(tmp_path / "one.txt")) == Removal(removed=1)


def test_a_link_goes_and_what_it_points_at_does_not(tmp_path) -> None:
    owners = _write(tmp_path / "photos" / "cat.jpg")
    folder = tmp_path / "chat"
    folder.mkdir()
    _link(folder / "photos", owners.parent)
    assert not is_folder(os.lstat(folder / "photos")) and is_folder(os.lstat(owners.parent))

    assert remove(folder) == Removal(removed=1)
    assert not folder.exists() and owners.read_text(encoding="utf-8") == "hello"
    # The folder itself may be the link.
    _link(folder, owners.parent)
    assert remove(folder) == Removal(removed=1)
    assert not folder.exists() and owners.exists()


def test_what_cannot_go_now_is_counted_and_the_rest_goes(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "chat"
    held = _write(folder / "report" / "draft.docx")
    others = [_write(folder / name) for name in ("a.txt", "report/b.txt", "z/c.txt")]

    with open_elsewhere(held, monkeypatch):
        assert remove(folder) == Removal(removed=3, left=1)
        assert held.exists() and not any(path.exists() for path in others)
        assert not (folder / "z").exists()

    assert remove(folder) == Removal(removed=1)
    assert not folder.exists()


def test_what_has_to_stay_stays_where_it_is(tmp_path) -> None:
    folder = tmp_path / "chat"
    stays = _write(folder / "site" / "index.html")
    whole = _write(folder / "photos" / "cat.jpg").parent
    _write(folder / "site" / "old.html")
    named = {os.path.normcase(stays), os.path.normcase(whole)}

    done = remove(folder, keep=lambda path, _: os.path.normcase(path) in named)

    assert done == Removal(removed=1, kept=2)
    left = sorted(path.name for path in folder.rglob("*") if path.is_file())
    assert left == ["cat.jpg", "index.html"]


def test_it_stops_when_its_time_is_over(tmp_path) -> None:
    folder = tmp_path / "chat"
    for number in range(5):
        _write(folder / f"{number}.txt")

    done = remove(folder, until=time.monotonic() - 1)
    assert (done.removed, done.late) == (0, True) and done.left
    assert len(inside(folder)) == 5
    assert remove(folder, until=time.monotonic() + 60) == Removal(removed=5)


def test_a_path_longer_than_windows_allows_goes(tmp_path) -> None:
    folder = tmp_path / "chat"
    deep = folder.joinpath(*["n" * 60] * 6)
    long = Path(f"\\\\?\\{deep}") if os.name == "nt" else deep
    long.mkdir(parents=True)
    (long / "data.csv").write_text("1", encoding="utf-8")

    assert remove(folder) == Removal(removed=1)
    assert not folder.exists()
