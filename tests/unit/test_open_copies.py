"""The temporary copies of artifacts do not pile up for ever (0.4.6)."""

from __future__ import annotations

import os
import time
from pathlib import Path

from rinari.shared import open_copies
from tests.unit.test_desktop_workspace_files import desktop_runtime  # noqa: F401

_LONG_AGO = time.time() - open_copies.KEEP_SECONDS - 60


def _age(folder: Path) -> None:
    for path in [*folder.iterdir(), folder]:
        os.utime(path, (_LONG_AGO, _LONG_AGO))


def _copy(name: str) -> Path:
    folder = open_copies.root() / name
    folder.mkdir(parents=True)
    (folder / "report.pdf").write_text("x", "utf-8")
    return folder


def test_old_copies_go_and_what_else_is_there_stays(tmp_path) -> None:
    old = _copy("a" * 16)
    edited = _copy("b" * 16)  # Written in a moment ago.
    shown = _copy(open_copies.folder_of("artifact://ses_a/files/x").name + "-not-it")
    other = _copy("not-one-of-ours")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "file").write_text("x", "utf-8")
    link = open_copies.root() / ("c" * 16)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(elsewhere), str(link))
    else:
        link.symlink_to(elsewhere)
    for folder in (old, shown, other, elsewhere):
        _age(folder)
    open_copies.sweep([])
    assert not old.exists()
    assert edited.exists() and shown.exists() and other.exists()
    assert (elsewhere / "file").exists() and link.exists()


def test_a_copy_a_conversation_still_shows_stays(desktop_runtime) -> None:  # noqa: F811
    services, server, primary, _other, _workspace, _tmp = desktop_runtime
    copies = []
    for name in ("shown.pdf", "gone.pdf"):
        uri = services.artifacts.create(primary.id, "previews", name, name.encode()).uri()
        resolved = server._desktop.resolve_file({"session_id": primary.id, "path": uri})
        copies.append(resolved.path)
    services.artifacts.remove(uri)
    for copy in copies:
        _age(copy.parent)
    server._sweep_open_copies()
    shown, gone = copies
    assert shown.exists() and not gone.exists()
