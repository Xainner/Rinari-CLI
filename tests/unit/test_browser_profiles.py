"""A launch of the browser does not leave its profile behind (0.4.6)."""

from __future__ import annotations

import os
import socket
import time
from pathlib import Path

import pytest

from rinari.application.context import build_app_context
from rinari.application.services import build_services
from rinari.browser import manager as browser_manager
from rinari.browser import profiles
from rinari.browser.manager import BrowserManager
from rinari.engine_protocol.server import EngineServer
from rinari.sessions.turn_lock import SessionTurnLock
from rinari.shared.paths import ENV_HOME


class _Process:
    pid = 1
    stderr = None

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def launched(tmp_path, monkeypatch):
    """A manager whose browser is a stand-in: it writes into its profile."""
    monkeypatch.delenv(browser_manager.ENV_ENDPOINT, raising=False)
    monkeypatch.setattr(browser_manager, "find_browser", lambda _configured: "browser")

    def start(argv, **_kwargs):
        profile = next(a.partition("=")[2] for a in argv if a.startswith("--user-data-dir="))
        (Path(profile) / "Cookies").write_text("x", "utf-8")
        return _Process()

    monkeypatch.setattr(browser_manager.subprocess, "Popen", start)
    monkeypatch.setattr(BrowserManager, "_drain_stderr", lambda *_a: None)
    monkeypatch.setattr(BrowserManager, "_ensure_session", lambda *_a, **_k: True)

    def build(session="ses_a") -> BrowserManager:
        manager = BrowserManager(session_id=session, home_root=tmp_path)
        manager.launch()
        return manager

    return build


def _left_behind(home: Path, session: str, name: str) -> Path:
    profile = home / "browser" / "profiles" / session / name
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("x", "utf-8")
    return profile


def _held_by_a_browser(profile: Path):
    """What Chromium leaves while it has the profile open."""
    if os.name == "nt":
        return (profile / "lockfile").open("w")  # Open: Windows will not remove it.
    os.symlink(f"{socket.gethostname()}-{os.getpid()}", profile / "SingletonLock")
    return None


def _is_gone(path: Path) -> bool:
    """It is cleaned in the background: nobody waits for it but this."""
    deadline = time.monotonic() + 10
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return not path.exists()


def test_closing_the_browser_removes_its_profile(launched) -> None:
    manager = launched()
    profile = manager.profile_dir
    assert (profile / "Cookies").exists()
    manager.close()
    assert not profile.exists() and _is_gone(profile.parent)


def test_a_sweep_that_looks_while_it_closes_does_not_leave_the_profile(launched, tmp_path) -> None:
    manager = launched()
    profile, lease = manager.profile_dir, manager._lease
    give_up, looking = lease.__exit__, SessionTurnLock(lease.path, "another start")

    def given_up(*reason) -> None:
        give_up(*reason)
        looking.__enter__()  # It probes each lease, and this one is free now.

    lease.__exit__ = given_up
    manager.close()
    assert not profile.exists()
    looking.__exit__(None, None, None)
    profiles.sweep(tmp_path)  # And what that look kept from going, the lease, goes later.
    assert _is_gone(profile.parent)


def test_a_relaunch_after_a_crash_keeps_the_profile(launched) -> None:
    manager = launched()
    (manager.profile_dir / "Kept").write_text("x", "utf-8")
    manager.launch()  # The stand-in never connects: a second launch.
    assert (manager.profile_dir / "Kept").exists()
    manager.close()


def test_the_next_launch_removes_what_a_killed_process_left(launched, tmp_path) -> None:
    left = _left_behind(tmp_path, "ses_gone", "a" * 32)
    other = launched("ses_other")  # One in use, by a living manager.
    manager = launched()
    assert _is_gone(left.parent)
    assert (other.profile_dir / "Cookies").exists()
    assert (manager.profile_dir / "Cookies").exists()
    other.close()
    manager.close()


def test_what_is_not_a_throwaway_profile_stays(tmp_path) -> None:
    signed_in = _left_behind(tmp_path, "external", "prj_1")
    looks_like_one = _left_behind(tmp_path, "external", "b" * 32)
    unknown = _left_behind(tmp_path, "ses_a", "mine")
    elsewhere = tmp_path / "elsewhere" / ("c" * 32)
    elsewhere.mkdir(parents=True)
    (elsewhere / "file").write_text("x", "utf-8")
    link = tmp_path / "browser" / "profiles" / "ses_a" / ("c" * 32)
    linked_session = tmp_path / "browser" / "profiles" / "ses_link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(elsewhere), str(link))
        _winapi.CreateJunction(str(elsewhere.parent), str(linked_session))
    else:
        link.symlink_to(elsewhere)
        linked_session.symlink_to(elsewhere.parent)
    profiles.sweep(tmp_path)
    assert signed_in.exists() and looks_like_one.exists() and unknown.exists()
    assert (elsewhere / "file").exists() and link.exists()


def test_a_profile_a_browser_still_has_open_stays(tmp_path) -> None:
    profile = _left_behind(tmp_path, "ses_a", "d" * 32)
    held = _held_by_a_browser(profile)
    try:
        profiles.sweep(tmp_path)
        assert (profile / "Cookies").exists()
    finally:
        if held is not None:
            held.close()


def test_the_engine_removes_them_when_it_starts(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "home"))
    ctx = build_app_context()
    engine = EngineServer(build_services(ctx), user_home=tmp_path)
    try:
        left = _left_behind(ctx.home, "ses_a", "e" * 32)
        engine.start_background()
        assert _is_gone(left)
    finally:
        engine.close()
        ctx.close()
