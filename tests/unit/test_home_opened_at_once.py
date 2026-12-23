"""Several processes open the same home at the same moment: the first time ever,
or right after an update (the app and a command in a terminal).

One of them failed: «database is locked» on a new home, «duplicate column name»
or a backup file in use on one to upgrade.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

from rinari.application.context import build_app_context
from rinari.shared.clock import FakeClock
from rinari.shared.errors import LockTimeoutError
from rinari.shared.locking import file_lock
from rinari.storage.db import Database
from rinari.storage.migrations import runner
from rinari.storage.migrations.runner import MIGRATION_LOCK, MigrationRunner, discover_migrations

OLDER = 60
VERSIONS = [migration.version for migration in discover_migrations()]

# It says it is ready with everything imported, so all of them open the home
# within the same instant.
OPENS_THE_HOME = """
import sys
from rinari.application.context import build_app_context

print("ready", flush=True)
sys.stdin.readline()
context = build_app_context()
rows = context.db.query("SELECT version FROM schema_migrations ORDER BY version")
print([row["version"] for row in rows])
context.close()
"""

# It stops for good with a migration half done, holding the lock.
HALTS_WHILE_MIGRATING = """
import time
from rinari.application.context import build_app_context
from rinari.storage.migrations import runner

def halt(clock):
    print("migrating", flush=True)
    time.sleep(600)

runner._now_iso = halt
build_app_context()
"""


def _start(home, script) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "RINARI_HOME": str(home), "RINARI_KEYRING": "0"},
    )


def _open_at_once(home) -> None:
    processes = [_start(home, OPENS_THE_HOME) for _ in range(3)]
    for process in processes:
        assert process.stdout.readline().strip() == "ready", process.stderr.read()
    for process in processes:
        process.stdin.write("\n")
        process.stdin.flush()
    said = [process.communicate(timeout=60) for process in processes]
    assert [out.strip() for out, _ in said] == [str(VERSIONS)] * 3, [err for _, err in said]
    assert [process.returncode for process in processes] == [0, 0, 0]


@pytest.fixture
def older_home(tmp_path):
    """A home of the version that shipped migration 60, with something in it."""
    staged = tmp_path / "older"
    staged.mkdir()
    for migration in discover_migrations():
        if migration.version <= OLDER:
            shutil.copy(migration.path, staged / migration.path.name)
    home = tmp_path / "home"
    db = Database(home / "state.db")
    MigrationRunner(db, FakeClock(), directory=staged).migrate()
    db.execute(
        "INSERT INTO providers (id, alias, type, auth_method, created_at, updated_at) "
        "VALUES ('prov_1', 'mine', 'openai', 'api-key', 't0', 't0')"
    )
    db.close()
    return home


def _backups(home) -> list[int]:
    """The schema version of each whole copy made before migrating."""
    versions = []
    for folder in (home / "backups").glob("*"):
        assert not (folder / "state.db.partial").exists()
        copy = sqlite3.connect(folder / "state.db")
        versions += copy.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        copy.close()
    return versions


def test_three_processes_open_a_new_home_at_once(tmp_path):
    _open_at_once(tmp_path / "home")
    assert _backups(tmp_path / "home") == []  # nothing to keep of a new one


def test_three_processes_open_the_home_of_an_older_version_at_once(older_home):
    _open_at_once(older_home)
    assert _backups(older_home) == [OLDER]
    context = build_app_context(older_home)
    try:
        assert context.db.query_one("SELECT alias FROM providers")["alias"] == "mine"
    finally:
        context.close()


def test_one_that_dies_while_migrating_does_not_block_the_next(older_home):
    process = _start(older_home, HALTS_WHILE_MIGRATING)
    try:
        assert process.stdout.readline().strip() == "migrating", process.stderr.read()
        with pytest.raises(LockTimeoutError), file_lock(older_home / MIGRATION_LOCK, timeout=0):
            pass
    finally:
        process.kill()
        process.communicate(timeout=60)
    _open_at_once(older_home)
    assert _backups(older_home) == [OLDER]


def test_only_a_home_to_migrate_waits_for_who_is_migrating(older_home, tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    build_app_context(ready).close()
    monkeypatch.setattr(runner, "MIGRATION_LOCK_TIMEOUT_S", 0.1)
    held, done = threading.Event(), threading.Event()

    def migrating_elsewhere():
        with file_lock(ready / MIGRATION_LOCK), file_lock(older_home / MIGRATION_LOCK):
            held.set()
            done.wait(30)

    thread = threading.Thread(target=migrating_elsewhere)
    thread.start()
    try:
        assert held.wait(30)
        build_app_context(ready).close()
        with pytest.raises(LockTimeoutError, match="still updating the data") as error:
            build_app_context(older_home)
        assert str(older_home) in error.value.message and "Try again" in error.value.hint
    finally:
        done.set()
        thread.join(30)
    build_app_context(older_home).close()
