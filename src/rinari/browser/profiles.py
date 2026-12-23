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
    """Give up the lease and remove the profile, or as much of it as can go now."""
    profile = held.path.with_suffix("")
    held.__exit__(None, None, None)
    discard(profile)


def discard(profile: Path) -> None:
    """Remove a throwaway profile nobody is using."""
    lock = _lease_path(profile)
    if not _THROWAWAY.fullmatch(profile.name) or profile.parent.name == EXTERNAL:
        return
    if is_held(lock, profile.name):
        return
    try:
        with SessionTurnLock(lock, profile.name):
            if _browser_holds(profile):
                return
            gone = not remove(profile).left
    except (ConflictError, OSError):
        return
    if gone:
        discard_lock(lock, profile.name)
        with contextlib.suppress(OSError):
            profile.parent.rmdir()  # Only when it was the last one.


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
                for profile, found in inside(session):
                    if is_folder(found):
                        discard(profile)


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
