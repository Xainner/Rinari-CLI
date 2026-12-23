import sqlite3
from pathlib import Path

import pytest

from rinari.shared.clock import FakeClock
from rinari.shared.errors import ConfigurationError
from rinari.storage.db import Database
from rinari.storage.migrations import MigrationRunner
from rinari.storage.migrations.runner import REUSE_BACKUP_WITHIN_S, SUPERSEDED

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_0001 = REPO_ROOT / "src/rinari/storage/migrations/0001_initial.sql"

TABLES_AFTER_MIGRATIONS = {
    "schema_migrations",
    "document_revisions",
    "document_jobs",
    "document_datasets",
    "worktree_branches",
    "skill_records",
    "scheduled_tasks",
    "scheduled_runs",
    "scheduled_results",
    "scheduled_deliveries",
    "providers",
    "provider_credentials_metadata",
    "retained_credentials",
    "models",
    "provider_catalogs",
    "model_catalog_revision",
    "projects",
    "sessions",
    "session_events",
    "session_checklists",
    "session_approval_grants",
    "session_children",
    "chat_watches",
    "presence_orders",
    "conversation_calls",
    "conversation_fragments",
    "conversation_delegations",
    "presence_inbox",
    "presence_messages",
    "presence_diary",
    "presence_actions",
    "session_goals",
    "session_imports",
    "library_items",
    "library_scopes",
    "session_resumes",
    "followup_suggestions",
    "errands_out",
    "errands_in",
    "project_folders",
    "session_messages",
    "worktree_baselines",
    "trust_entries",
    "config_values",
    "repo_index_files",
    "repo_index_symbols",
    "repo_index_references",
    "repo_index_test_map",
    "repo_index_meta",
    "tasks",
    "validation_records",
    "checkpoints",
    "checkpoint_files",
    "artifacts",
    "user_memory",
    "project_memory",
    "episodic_memory",
    "pattern_memory",
    "memory_suppressions",
    "memory_sources",
    "memory_source_suppressions",
    "memory_conversation_controls",
    "memory_candidates",
    "memory_privacy_ledger",
    "memory_record_suppressions",
    "context_pins",
    "network_rules",
    "network_events",
    "plugins",
    "mcp_servers",
    "mcp_project_offers",
    "agency_agents",
    "agency_queue",
    "agency_flows",
    "agency_flow_runs",
    "agency_teams",
    "agency_posts",
    "agency_office_messages",
    "agency_errands",
    "agency_waits",
    "api_specs",
    "hooks",
    "turn_changesets",
    "turn_changed_files",
    "turn_change_undo_operations",
    "pending_credential_cleanup",
}


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "state.db")
    yield database
    database.close()


def _table_names(db: Database) -> set[str]:
    rows = db.query(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    return {row["name"] for row in rows}


def test_migrate_fresh_database_applies_all(db):
    applied = MigrationRunner(db, FakeClock()).migrate()
    assert applied == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
        29,
        30,
        31,
        32,
        33,
        34,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
        68,
        69,
        70,
        71,
        72,
        73,
        74,
        75,
        76,
        77,
        78,
        79,
        80,
        81,
        82,
        83,
        84,
        86,
        88,
        89,
        91,
        92,
    ]
    assert _table_names(db) == TABLES_AFTER_MIGRATIONS


def test_migrate_is_idempotent(db):
    runner = MigrationRunner(db, FakeClock())
    runner.migrate()
    assert runner.migrate() == []
    assert runner.current_version() == 92


def _previous_home_migrations(tmp_path: Path, upto: int) -> Path:
    """Bundled migrations 0001..upto, as an install that predates the rest."""
    custom = tmp_path / "migrations"
    custom.mkdir()
    for source in sorted(BUNDLED_0001.parent.glob("*.sql")):
        if int(source.name[:4]) <= upto:
            (custom / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return custom


def test_peer_origin_migration_keeps_previous_messages(db, tmp_path):
    """0032 runs over a home written before peer messaging existed: rows keep
    their content and read back with no origin; new rows round-trip theirs."""
    from rinari.storage.records import SessionMessageRecord
    from rinari.storage.repositories.sessions import SessionMessageRepository

    previous = _previous_home_migrations(tmp_path, upto=31)
    runner = MigrationRunner(db, FakeClock(), directory=previous)
    runner.migrate()
    assert runner.current_version() == 31
    columns = {row["name"] for row in db.query("PRAGMA table_info(session_messages)")}
    assert "origin_json" not in columns
    db.execute(
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "state, created_at, updated_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ses_old", "CHAT", "/w", "/w", "prov", "mdl", "active", "t0", "t0", "t0"),
    )
    db.execute(
        "INSERT INTO session_messages (id, session_id, seq, role, content, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("msg_old", "ses_old", 1, "user", "antes de peers", "t0"),
    )

    applied = MigrationRunner(db, FakeClock()).migrate()
    # 0032 es la primera que le falta a ese home; las posteriores se aplican
    # detrás. Se calcula desde las migraciones incluidas para que añadir una
    # nueva no rompa una prueba cuyo objeto es 0032.
    after_31 = sorted(
        int(source.name[:4])
        for source in BUNDLED_0001.parent.glob("*.sql")
        if int(source.name[:4]) > 31
    )
    assert applied == after_31
    assert applied[0] == 32
    columns = {row["name"] for row in db.query("PRAGMA table_info(session_messages)")}
    assert "origin_json" in columns

    repo = SessionMessageRepository(db)
    old = repo.list("ses_old")
    assert [m.id for m in old] == ["msg_old"]
    assert old[0].content == "antes de peers"
    assert old[0].origin is None

    origin = {"kind": "peer", "source_session_id": "ses_b", "hop": 1}
    repo.append_many(
        "ses_old",
        [
            SessionMessageRecord(
                id="msg_new", session_id="ses_old", seq=0, role="user", origin=origin
            )
        ],
    )
    listed = repo.list("ses_old")
    assert [m.id for m in listed] == ["msg_old", "msg_new"]
    assert listed[0].origin is None
    assert listed[1].origin == origin


def test_migrations_are_replayed_from_on_disk(db, tmp_path):
    # Simulate an install that only saw 0001, then a code update exposing 0002.
    custom = tmp_path / "migrations"
    custom.mkdir()
    (custom / "0001_initial.sql").write_text(
        BUNDLED_0001.read_text(encoding="utf-8"), encoding="utf-8"
    )
    MigrationRunner(db, FakeClock(), directory=custom).migrate()

    (custom / "0002_add_note.sql").write_text(
        "CREATE TABLE note_test (id TEXT PRIMARY KEY)", encoding="utf-8"
    )
    applied = MigrationRunner(db, FakeClock(), directory=custom).migrate()
    assert applied == [2]
    assert "note_test" in _table_names(db)


def test_failed_migration_rolls_back_atomically(db, tmp_path):
    custom = tmp_path / "migrations"
    custom.mkdir()
    (custom / "0001_initial.sql").write_text(
        BUNDLED_0001.read_text(encoding="utf-8"), encoding="utf-8"
    )

    (custom / "0002_bad.sql").write_text(
        "CREATE TABLE half_baked (id TEXT PRIMARY KEY);\nCREATE TABLE broken (no_close_paren;",
        encoding="utf-8",
    )
    runner = MigrationRunner(db, FakeClock(), directory=custom)

    with pytest.raises(sqlite3.OperationalError):
        runner.migrate()

    assert "half_baked" not in _table_names(db)
    assert "broken" not in _table_names(db)
    assert runner.current_version() == 1


def test_verify_raises_when_db_version_not_in_supported_set(db, tmp_path):
    custom = tmp_path / "migrations"
    custom.mkdir()
    (custom / "0001_initial.sql").write_text(
        "CREATE TABLE old_probe (id TEXT PRIMARY KEY)", encoding="utf-8"
    )
    runner = MigrationRunner(db, FakeClock(), directory=custom)
    runner.migrate()
    # Database now claims version 1, but a "newer" migration set only has 0002+
    custom2 = tmp_path / "migrations2"
    custom2.mkdir()
    (custom2 / "0002_only.sql").write_text(
        "CREATE TABLE newer (id TEXT PRIMARY KEY)", encoding="utf-8"
    )
    runner2 = MigrationRunner(db, FakeClock(), directory=custom2)
    # Version 1 is not in the newer set: verify() must object.
    with pytest.raises(ConfigurationError):
        runner2.verify()


# -- migrations that two branches numbered alike ---------------------------------


def _home_with(tmp_path: Path, extra: dict[str, str]) -> Path:
    """0001..0034 plus other migrations, as another build would have shipped them."""
    custom = _previous_home_migrations(tmp_path, upto=34)
    for name, sql in extra.items():
        (custom / name).write_text(sql, encoding="utf-8")
    return custom


def test_a_home_migrated_by_the_voice_branch_gets_the_missing_migrations(db, tmp_path):
    """The owner's home had 0035_voice..0037_voice_context: the pins, skill
    records and schedules (now 0038..0040) must still be applied."""
    voice = _home_with(
        tmp_path,
        {
            "0035_voice.sql": "CREATE TABLE voice_probe (id TEXT)",
            "0036_turn_steering.sql": "CREATE TABLE steering_probe (id TEXT)",
            "0037_voice_context.sql": "CREATE TABLE voice_context_probe (id TEXT)",
        },
    )
    MigrationRunner(db, FakeClock(), directory=voice).migrate()
    applied = MigrationRunner(db, FakeClock()).migrate()
    assert applied == [
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
        68,
        69,
        70,
        71,
        72,
        73,
        74,
        75,
        76,
        77,
        78,
        79,
        80,
        81,
        82,
        83,
        84,
        86,
        88,
        89,
        91,
        92,
    ]
    columns = {row["name"] for row in db.query("PRAGMA table_info(sessions)")}
    assert "pinned_at" in columns
    assert {"skill_records", "scheduled_tasks", "scheduled_runs"} <= _table_names(db)


def test_a_home_that_applied_the_old_numbers_is_not_migrated_twice(db, tmp_path):
    migrations = BUNDLED_0001.parent
    old = _home_with(
        tmp_path,
        {
            f"{old_name}.sql": (migrations / f"{new_name}.sql").read_text(encoding="utf-8")
            for new_name, old_name in SUPERSEDED.items()
        },
    )
    MigrationRunner(db, FakeClock(), directory=old).migrate()
    runner = MigrationRunner(db, FakeClock())
    # No duplicate pinned_at column and nothing re-run: only what came after.
    assert runner.migrate() == [
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
        68,
        69,
        70,
        71,
        72,
        73,
        74,
        75,
        76,
        77,
        78,
        79,
        80,
        81,
        82,
        83,
        84,
        86,
        88,
        89,
        91,
        92,
    ]
    recorded = {row["version"]: row["name"] for row in db.query("SELECT * FROM schema_migrations")}
    assert recorded[38] == "0038_session_pins" and recorded[40] == "0040_scheduled_tasks"
    # The old numbers are free again for the migrations that own them.
    assert not {35, 36, 37} & set(recorded)


def test_a_version_applied_under_another_name_stops_with_a_clear_error(db, tmp_path):
    other = _home_with(tmp_path, {"0038_something_else.sql": "CREATE TABLE other_probe (id TEXT)"})
    MigrationRunner(db, FakeClock(), directory=other).migrate()
    with pytest.raises(ConfigurationError, match="0038_something_else"):
        MigrationRunner(db, FakeClock()).migrate()


def test_stored_runtime_notes_are_marked_as_harness_not_as_the_owner(db, tmp_path):
    """0041: loop-detector and governor notes stored as plain user messages
    get origin kind "harness"; what the owner wrote is left alone."""
    from rinari.storage.repositories.sessions import SessionMessageRepository

    runner = MigrationRunner(db, FakeClock(), directory=_previous_home_migrations(tmp_path, 40))
    runner.migrate()
    db.execute(
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "state, created_at, updated_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ses_h", "CHAT", "/w", "/w", "prov", "mdl", "active", "t0", "t0", "t0"),
    )
    rows = [
        ("m1", 1, "Arregla el total"),
        ("m2", 2, "[harness loop-detector] repeated-rewrites: src/order.js returned ..."),
        ("m3", 3, "[runtime governor] Consolidate the evidence already gathered."),
        ("m4", 4, "Runtime: delegated work has returned. Treat the following results ..."),
        ("m5", 5, "¿Qué hace [harness loop-detector]?"),
    ]
    for message_id, seq, content in rows:
        db.execute(
            "INSERT INTO session_messages (id, session_id, seq, role, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, "ses_h", seq, "user", content, "t0"),
        )

    assert MigrationRunner(db, FakeClock()).migrate() == [
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
        68,
        69,
        70,
        71,
        72,
        73,
        74,
        75,
        76,
        77,
        78,
        79,
        80,
        81,
        82,
        83,
        84,
        86,
        88,
        89,
        91,
        92,
    ]
    origins = {m.id: m.origin for m in SessionMessageRepository(db).list("ses_h")}
    assert origins == {
        "m1": None,
        "m2": {"kind": "harness", "source": "loop-detector"},
        "m3": {"kind": "harness", "source": "governor"},
        "m4": {"kind": "harness", "source": "subagents"},
        "m5": None,
    }


def test_new_migrations_on_an_existing_home_back_it_up_first(db, tmp_path):
    custom = tmp_path / "migrations"
    custom.mkdir()
    (custom / "0001_initial.sql").write_text(
        BUNDLED_0001.read_text(encoding="utf-8"), encoding="utf-8"
    )
    backups = tmp_path / "backups"
    policies = tmp_path / "policies"
    policies.mkdir()
    (policies / "approval_grants.json").write_text("{}", encoding="utf-8")
    fresh = MigrationRunner(db, FakeClock(), directory=custom, backup_root=backups)
    fresh.migrate()
    # A brand-new home has nothing to keep.
    assert fresh.last_backup is None
    assert not backups.exists()

    (custom / "0002_add_note.sql").write_text(
        "CREATE TABLE note_test (id TEXT PRIMARY KEY)", encoding="utf-8"
    )
    runner = MigrationRunner(
        db, FakeClock(), directory=custom, backup_root=backups, backup_extra=(policies,)
    )
    assert runner.migrate() == [2]
    folder = runner.last_backup
    assert folder is not None and folder.parent == backups
    assert folder.name.startswith("antes-de-migrar-0001-a-0002-")
    # The copy is the database as it was before 0002, with the policies.
    copy = sqlite3.connect(folder / "state.db")
    try:
        rows = copy.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in rows}
    finally:
        copy.close()
    assert "note_test" not in tables
    assert (folder / "policies" / "approval_grants.json").read_text(encoding="utf-8") == "{}"

    # Nothing pending: no new backup.
    again = MigrationRunner(db, FakeClock(), directory=custom, backup_root=backups)
    assert again.migrate() == []
    assert again.last_backup is None


def test_a_migration_cut_short_reuses_its_backup_on_the_next_start(db, tmp_path):
    """27-oct: the desktop restarted an Engine stuck migrating every 45 s and
    each start copied the whole database again (30 copies in half an hour)."""
    custom = tmp_path / "migrations"
    custom.mkdir()
    (custom / "0001_initial.sql").write_text(
        BUNDLED_0001.read_text(encoding="utf-8"), encoding="utf-8"
    )
    MigrationRunner(db, FakeClock(), directory=custom).migrate()
    # A migration that never finishes: here it fails, the database stays at 0001.
    (custom / "0002_slow.sql").write_text("SELECT * FROM no_such_table", encoding="utf-8")
    backups = tmp_path / "backups"
    clock = FakeClock()

    first = MigrationRunner(db, clock, directory=custom, backup_root=backups)
    with pytest.raises(sqlite3.OperationalError):
        first.migrate()
    clock.advance(45)
    second = MigrationRunner(db, clock, directory=custom, backup_root=backups)
    with pytest.raises(sqlite3.OperationalError):
        second.migrate()
    assert second.last_backup == first.last_backup
    assert len(list(backups.iterdir())) == 1

    # A copy cut halfway (no state.db yet) is never the one reused.
    clock.advance(60)
    cut = backups / "antes-de-migrar-0001-a-0002-20991231-235959"
    cut.mkdir()
    (cut / "state.db.partial").write_bytes(b"")
    third = MigrationRunner(db, clock, directory=custom, backup_root=backups)
    with pytest.raises(sqlite3.OperationalError):
        third.migrate()
    assert third.last_backup == first.last_backup

    # A day later the database may have changed: a fresh copy.
    clock.advance(REUSE_BACKUP_WITHIN_S)
    later = MigrationRunner(db, clock, directory=custom, backup_root=backups)
    with pytest.raises(sqlite3.OperationalError):
        later.migrate()
    assert later.last_backup not in (None, first.last_backup)
    assert (later.last_backup / "state.db").is_file()
    assert not (later.last_backup / "state.db.partial").exists()


def test_0057_stays_linear_on_a_turn_with_many_chunks(db, tmp_path):
    """27-oct: matching each chunk against every event of its turn took minutes
    on a turn with tens of thousands of chunks."""
    import json as _json
    import time

    custom = _previous_home_migrations(tmp_path, 56)
    MigrationRunner(db, FakeClock(), directory=custom).migrate()
    db.execute(
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "state, created_at, updated_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ses_d", "CHAT", "/w", "/w", "prov", "mdl", "active", "t0", "t0", "t0"),
    )
    rows = []
    for call in range(40):
        for _ in range(500):
            rows.append(("tool.output.delta", _json.dumps({"tool_call_id": f"c{call}"})))
        rows.append(("tool.completed", _json.dumps({"tool_call_id": f"c{call}"})))
    with db.transaction():
        db.connection.executemany(
            "INSERT INTO session_events (id, session_id, seq, type, payload_json, "
            "created_at, turn_id) VALUES (?, 'ses_d', ?, ?, ?, 'x', 'turn-1')",
            [(f"e{seq}", seq, kind, payload) for seq, (kind, payload) in enumerate(rows, 1)],
        )
    started = time.perf_counter()
    MigrationRunner(db, FakeClock()).migrate()
    # The old query took ~20 s on this turn; the linear one well under a second.
    assert time.perf_counter() - started < 2.0
    left = db.query_one("SELECT COUNT(*) AS n FROM session_events")
    assert left is not None and left["n"] == 40


def test_lineage_is_filled_for_forks_notes_and_scheduled_runs(db, tmp_path):
    """0053 (plan 0.4.0 #40): old forks, accepted notes and scheduled runs get their lineage."""
    from rinari.storage.repositories.sessions import SessionRepository

    MigrationRunner(db, FakeClock(), directory=_previous_home_migrations(tmp_path, 52)).migrate()
    insert = (
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "state, created_at, updated_at, last_active_at, forked_from) "
        "VALUES (?, 'CHAT', '/w', '/w', 'prov', 'mdl', 'active', 't0', 't0', 't0', ?)"
    )
    for session_id, forked_from in (
        ("ses_mother", None),
        ("ses_fork", "ses_mother"),
        ("ses_note", None),
        ("ses_run", None),
        ("ses_plain", None),
    ):
        db.execute(insert, (session_id, forked_from))
    db.execute(
        "INSERT INTO followup_suggestions (id, session_id, title, prompt, normalized_key, "
        "status, accepted_session_id, created_at, resolved_at) "
        "VALUES ('fs_1', 'ses_mother', 'Pruebas', 'Escribe pruebas', 'k', 'accepted', "
        "'ses_note', 't0', 't1')"
    )
    db.execute(
        "INSERT INTO scheduled_tasks (id, name, kind, schedule_json, prompt, mode, "
        "skills_json, grants_json, enabled, created_at, updated_at) "
        "VALUES ('tsk_1', 'Resumen', 'agent', '{}', 'Resume el día', 'build', '[]', '[]', 1, 0, 0)"
    )
    db.execute(
        "INSERT INTO scheduled_runs (id, task_id, status, trigger, session_id) "
        "VALUES ('run_1', 'tsk_1', 'done', 'schedule', 'ses_run')"
    )

    assert MigrationRunner(db, FakeClock()).migrate() == [*range(53, 85), 86, 88, 89, 91, 92]
    repo = SessionRepository(db)
    fork, note, run, plain = (repo.get(i) for i in ("ses_fork", "ses_note", "ses_run", "ses_plain"))
    assert (fork.parent_session_id, fork.lineage_kind) == ("ses_mother", "fork")
    assert (note.parent_session_id, note.lineage_kind) == ("ses_mother", "note")
    assert note.brief == {"title": "Pruebas", "request": "Escribe pruebas", "suggestion_id": "fs_1"}
    assert (run.parent_session_id, run.lineage_kind) == (None, "schedule")
    assert run.brief["task_id"] == "tsk_1" and run.brief["title"] == "Resumen"
    assert (plain.parent_session_id, plain.lineage_kind, plain.brief) == (None, None, None)


def test_0057_drops_the_chunks_of_ended_tools_only(db, tmp_path):
    """#91: chunks of a tool that ended go; a tool cut mid-run keeps its own."""
    import json as _json

    custom = _previous_home_migrations(tmp_path, 56)
    MigrationRunner(db, FakeClock(), directory=custom).migrate()
    db.execute(
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "state, created_at, updated_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ses_d", "CHAT", "/w", "/w", "prov", "mdl", "active", "t0", "t0", "t0"),
    )
    rows = [
        ("e1", 1, "tool.output.delta", {"tool_call_id": "done"}),
        ("e2", 2, "tool.output.delta", {"tool_call_id": "done"}),
        ("e3", 3, "tool.completed", {"tool_call_id": "done"}),
        ("e4", 4, "tool.output.delta", {"tool_call_id": "cut"}),
    ]
    for event_id, seq, kind, payload in rows:
        db.execute(
            "INSERT INTO session_events (id, session_id, seq, type, payload_json, "
            "created_at, turn_id) VALUES (?, 'ses_d', ?, ?, ?, 'x', 'turn-1')",
            (event_id, seq, kind, _json.dumps(payload)),
        )
    MigrationRunner(db, FakeClock()).migrate()
    left = [row["id"] for row in db.query("SELECT id FROM session_events ORDER BY seq")]
    assert left == ["e3", "e4"]


def test_what_finished_before_the_read_marks_counts_as_read(db, tmp_path):
    """0074 (plan «Entornos», D13): every conversation is born read, once."""
    previous = _previous_home_migrations(tmp_path, upto=73)
    MigrationRunner(db, FakeClock(), directory=previous).migrate()
    for sid in ("ses_events", "ses_empty"):
        db.execute(
            "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
            "state, created_at, updated_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, "CHAT", "/w", "/w", "prov", "mdl", "active", "t0", "t0", "t0"),
        )
    for seq, kind in ((1, "turn.started"), (2, "turn.completed"), (3, "usage.updated")):
        db.execute(
            "INSERT INTO session_events (id, session_id, seq, type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"evt_{seq}", "ses_events", seq, kind, "{}", "t0"),
        )
    (tmp_path / "to74").mkdir()
    upto74 = _previous_home_migrations(tmp_path / "to74", upto=74)
    assert MigrationRunner(db, FakeClock(), directory=upto74).migrate() == [74]
    rows = {
        row["id"]: (row["read_seq"], row["result_seq"], row["read_at"])
        for row in db.query("SELECT id, read_seq, result_seq, read_at FROM sessions")
    }
    assert rows == {"ses_events": (3, 3, None), "ses_empty": (0, 0, None)}


def test_errands_between_environments_have_their_two_tables(db):
    """0075 (plan «Entornos», E6a): errands asked from here and errands done here."""
    MigrationRunner(db, FakeClock()).migrate()
    out = {row["name"] for row in db.query("PRAGMA table_info(errands_out)")}
    inn = {row["name"] for row in db.query("PRAGMA table_info(errands_in)")}
    assert {"errand_id", "session_id", "environment_id", "chain", "reported", "state"} <= out
    assert {"errand_id", "source_environment_id", "source_session_id", "session_id"} <= inn


def test_a_conversation_continued_elsewhere_keeps_where_it_came_from(db):
    """0076 (plan «Entornos», E6b): where a conversation came from and went on."""
    MigrationRunner(db, FakeClock()).migrate()
    columns = {row["name"] for row in db.query("PRAGMA table_info(sessions)")}
    assert {"continued_from_json", "continued_to_json"} <= columns
    imports = {row["name"] for row in db.query("PRAGMA table_info(session_imports)")}
    assert imports == {"import_key", "export_id", "session_id", "imported_at"}


def test_the_library_keeps_what_it_shares_and_where_it_came_from(db):
    """0077 (plan «Entornos», E7b): the library shared between environments."""
    MigrationRunner(db, FakeClock()).migrate()
    items = {row["name"] for row in db.query("PRAGMA table_info(library_items)")}
    assert items == {
        "scope",
        "kind",
        "key",
        "hash",
        "revision",
        "deleted",
        "origin_environment",
        "updated_at",
    }
    scopes = {row["name"] for row in db.query("PRAGMA table_info(library_scopes)")}
    assert scopes == {"scope", "revision", "peers", "name", "kinds_json", "synced_at"}
    memory = {row["name"] for row in db.query("PRAGMA table_info(project_memory)")}
    assert "origin_environment_json" in memory


def test_scheduled_runs_from_before_say_which_ends_were_a_problem(db, tmp_path):
    """0088 (0.4.6): a rule whose result never reached its office was «completed»."""
    from rinari.storage.repositories.schedules import ScheduleRepository

    MigrationRunner(db, FakeClock(), directory=_previous_home_migrations(tmp_path, 83)).migrate()
    ends = {
        "run_ok": ("completed", None),
        "run_failed": ("failed", "exit code 3"),
        "run_blocked": ("blocked", "nobody answered in time"),
        "run_lost": ("completed", "not delivered: its team no longer exists"),
        "run_said": ("completed", "not delivered: posted, but not woken: ana (unknown_name)"),
        "run_late": ("skipped", "missed"),
        "run_open": ("running", None),
    }
    for run_id, (status, reason) in ends.items():
        db.execute(
            "INSERT INTO scheduled_runs (id, task_id, status, trigger, reason) "
            "VALUES (?, 'sch_1', ?, 'schedule', ?)",
            (run_id, status, reason),
        )
    MigrationRunner(db, FakeClock()).migrate()
    runs = {run["id"]: run for run in ScheduleRepository(db).runs("sch_1")}
    assert {run_id for run_id, run in runs.items() if run["problem"]} == {
        "run_failed",
        "run_blocked",
        "run_lost",
    }
    # What each run said stays as it was, and what it did not write down is not known (0089).
    assert {run_id: (run["status"], run["reason"]) for run_id, run in runs.items()} == ends
    assert all(run["record"] is None for run in runs.values())
    # Nobody knows whether the owner saw them, and only the one skipped as missed was.
    assert not any(run["unseen"] for run in runs.values())
    assert {run_id for run_id, run in runs.items() if run["missed"]} == {"run_late"}


def test_a_task_saved_as_on_without_a_next_date_is_off(db, tmp_path):
    """0088 (0.4.6): a cron for 31 February looked on and never ran."""
    from rinari.storage.repositories.schedules import ScheduleRepository

    MigrationRunner(db, FakeClock(), directory=_previous_home_migrations(tmp_path, 83)).migrate()
    for task_id, expr, next_run_at in (
        ("sch_never", "0 9 31 2 *", None),
        ("sch_ok", "0 9 * * *", 9),
    ):
        db.execute(
            "INSERT INTO scheduled_tasks (id, name, kind, schedule_json, prompt, enabled, "
            "next_run_at, created_at, updated_at) VALUES (?, ?, 'reminder', ?, 'Hola', 1, ?, 0, 0)",
            (task_id, task_id, f'{{"kind": "cron", "expr": "{expr}"}}', next_run_at),
        )
    MigrationRunner(db, FakeClock()).migrate()
    tasks = {task["id"]: task["enabled"] for task in ScheduleRepository(db).list()}
    assert tasks == {"sch_never": False, "sch_ok": True}
