"""The throwaway profiles of the managed browser, and what is left of them.

Each launch of a session's browser has its own profile,
``browser/profiles/<session>/<32 hex>``, that no later one reads: it goes when
the browser closes, and the ones a killed process left go on the next start.

Only that shape is ever removed. A profile the owner signed in to
(``browser/profiles/external/<project>``) is not one of them, a link is never
followed, and one in use stays: by the lease of the Rinari that launched it,
or by the browser's own lock when that Rinari is gone and the browser is not.
"""

from __future__ import annotations

import contextlib
import os
import re
import socket
import threading
from pathlib import Path

from rinari.sessions.turn_lock import SessionTurnLock, discard_lock, is_held
from rinari.shared.errors import ConflictError
from rinari.shared.removal import inside, is_folder, remove

EXTERNAL = "external"
_THROWAWAY = re.compile(r"[0-9a-f]{32}")


def _lease_path(profile: Path) -> Path:
    return profile.with_name(f"{profile.name}.lock")


def lease(profile: Path) -> SessionTurnLock:
    """Say the profile is in use for as long as this is held (`release` it)."""
    return SessionTurnLock(_lease_path(profile), profile.name).__enter__()


def release(held: SessionTurnLock) -> None:
    """Remove the profile, or as much of it as can go now, and give up the lease.

    In that order: a sweep looking at it in between would have it for a moment,
    and the profile would stay until the next start.
    """
    profile = held.path.with_suffix("")
    gone = _is_throwaway(profile) and _remove(profile)
    held.__exit__(None, None, None)
    if gone:
        _forget(profile)


def discard(profile: Path) -> None:
    """Remove a throwaway profile nobody is using."""
    lock = _lease_path(profile)
    if not _is_throwaway(profile) or is_held(lock, profile.name):
        return
    try:
        with SessionTurnLock(lock, profile.name):
            gone = _remove(profile)
    except (ConflictError, OSError):
        return
    if gone:
        _forget(profile)


def _is_throwaway(profile: Path) -> bool:
    return bool(_THROWAWAY.fullmatch(profile.name)) and profile.parent.name != EXTERNAL


def _remove(profile: Path) -> bool:
    """Whether all of it is gone."""
    return not _browser_holds(profile) and not remove(profile).left


def _forget(profile: Path) -> None:
    """The lease file of one that is gone, and its folder when it was the last."""
    discard_lock(_lease_path(profile), profile.name)
    with contextlib.suppress(OSError):
        profile.parent.rmdir()


def sweep(home_root: str | Path) -> None:
    """Remove the profiles that processes which were killed left behind."""
    folder = Path(home_root)
    for name in ("browser", "profiles"):
        folder = folder / name
        try:
            if not is_folder(os.lstat(folder)):
                return
        except OSError:
            return
    with contextlib.suppress(OSError):
        for session, info in inside(folder):
            if session.name == EXTERNAL or not is_folder(info):
                continue
            with contextlib.suppress(OSError):
                for entry, found in inside(session):
                    profile = entry.with_suffix("")
                    if is_folder(found):
                        discard(entry)
                    elif (
                        _is_throwaway(profile)
                        and entry == _lease_path(profile)
                        and not profile.exists()
                    ):
                        _forget(profile)


def sweep_in_background(home_root: str | Path) -> None:
    threading.Thread(target=sweep, args=(home_root,), daemon=True).start()


def _browser_holds(profile: Path) -> bool:
    """Whether a browser has it open: what Chromium itself leaves to say so."""
    if os.name == "nt":
        # Open without sharing while the browser lives: it cannot be removed.
        try:
            os.unlink(profile / "lockfile")
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return False
    try:
        owner = os.readlink(profile / "SingletonLock")  # "<host>-<pid>"
    except OSError:
        return False
    host, _, pid = owner.rpartition("-")
    if host != socket.gethostname():
        return True  # Unknown: leave it.
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError):
        return True
    return True
