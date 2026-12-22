"""Schema upgrade tests (Fase 8 hardening): a database migrated to an older
version must upgrade to the latest in place, preserving user data
(providers, models, sessions, events) per AGENTS.md section 35.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rinari.shared.clock import FakeClock
from rinari.shared.errors import ConfigurationError
from rinari.storage.db import Database
from rinari.storage.migrations.runner import MigrationRunner, discover_migrations

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "src" / "rinari" / "storage" / "migrations"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "state.db"


def _clock() -> FakeClock:
    return FakeClock(start=1_700_000_000.0, step=1.0)


def _stage_migrations(tmp_path: Path, cutoff: int) -> Path:
    staged = tmp_path / f"migrations_upto_{cutoff}"
    staged.mkdir()
    for migration in discover_migrations():
        if migration.version <= cutoff:
            shutil.copy(migration.path, staged / migration.path.name)
    return staged


def test_upgrade_preserves_data(db_path, tmp_path):
    """Migrate to 0004, seed data, then upgrade to latest: data survives."""
    clock = _clock()
    cutoff = 4  # 0001..0004 (providers, models, sessions, events, trust)
    staged = _stage_migrations(tmp_path, cutoff)

    db = Database(db_path)
    MigrationRunner(db, clock, directory=staged).migrate()
    assert MigrationRunner(db, clock, directory=staged).current_version() == cutoff

    now = "2024-01-01T00:00:00+00:00"
    db.execute(
        "INSERT INTO providers (id, alias, type, auth_method, created_at, updated_at) "
        "VALUES ('prov_1', 'openai-fake', 'openai', 'api-key', ?, ?)",
        (now, now),
    )
    db.execute(
        "INSERT INTO models (id, alias, provider_id, provider_model_id, created_at, updated_at) "
        "VALUES ('mdl_1', 'gpt-fake', 'prov_1', 'gpt-fake-1', ?, ?)",
        (now, now),
    )
    db.execute(
        "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
        "created_at, updated_at, last_active_at) VALUES ('ses_1', 'CHAT', '/tmp', '/tmp', "
        "'prov_1', 'mdl_1', ?, ?, ?)",
        (now, now, now),
    )
    db.execute(
        "INSERT INTO session_events (id, session_id, seq, type, created_at) "
        "VALUES ('evt_1', 'ses_1', 1, 'SessionStarted', ?)",
        (now,),
    )
    db.close()

    # Upgrade across all remaining migrations.
    db2 = Database(db_path)
    latest = max(m.version for m in discover_migrations())
    runner2 = MigrationRunner(db2, clock)
    applied = runner2.migrate()
    # 0035..0037 belong to another branch (voice): the numbering has a gap.
    assert applied == [m.version for m in discover_migrations() if m.version > cutoff]
    assert runner2.current_version() == latest
    runner2.verify()

    provider = db2.query_one("SELECT alias FROM providers WHERE id = 'prov_1'")
    assert provider["alias"] == "openai-fake"
    model = db2.query_one("SELECT alias FROM models WHERE id = 'mdl_1'")
    assert model["alias"] == "gpt-fake"
    session = db2.query_one("SELECT kind, provider_id FROM sessions WHERE id = 'ses_1'")
    assert session["kind"] == "CHAT"
    assert session["provider_id"] == "prov_1"
    event = db2.query_one("SELECT type FROM session_events WHERE id = 'evt_1'")
    assert event["type"] == "SessionStarted"
    db2.close()


def test_a_saved_model_keeps_what_is_known_of_it_and_nothing_is_made_up(db_path, tmp_path):
    """0086: who saved a model was never noted, so it stays unknown. A model
    marked gone is not taken as gone until a whole list says so."""
    from rinari.storage.repositories.model_catalog import ModelCatalogRepository
    from rinari.storage.repositories.models import ModelRepository

    db = Database(db_path)
    MigrationRunner(db, _clock(), directory=_stage_migrations(tmp_path, 83)).migrate()
    now = "2026-01-01T00:00:00+00:00"
    db.execute(
        "INSERT INTO providers (id, alias, type, auth_method, created_at, updated_at) "
        "VALUES ('prov_1', 'demo', 'custom', 'api-key', ?, ?)",
        (now, now),
    )
    seen = '{"discovered_at": "2026-02-02T00:00:00+00:00", "discovered_capabilities": {}}'
    for model_id, settings, availability in (
        ("announced", seen, "available"),
        ("gone", seen, "unavailable"),
        ("by_hand", "{}", "unknown"),
        ("broken", "not json", "available"),
    ):
        db.execute(
            "INSERT INTO models (id, alias, provider_id, provider_model_id, settings_json, "
            "availability, created_at, updated_at) VALUES (?, ?, 'prov_1', ?, ?, ?, ?, ?)",
            (model_id, model_id, model_id, settings, availability, now, now),
        )
    MigrationRunner(db, _clock()).migrate()

    db.execute("UPDATE models SET settings_json = '{}' WHERE id = 'broken'")
    models = {model.id: model for model in ModelRepository(db).list("prov_1")}
    assert {model.origin for model in models.values()} == {None}
    assert {model.listed for model in models.values()} == {None}
    assert {model.unlisted_at for model in models.values()} == {None}
    assert {model.answered_at for model in models.values()} == {None}
    assert models["announced"].listed_at == "2026-02-02T00:00:00+00:00"
    assert models["gone"].listed_at == "2026-02-02T00:00:00+00:00"
    assert models["by_hand"].listed_at is None and models["broken"].listed_at is None
    assert {i: m.availability for i, m in models.items()} == {
        "announced": "available",
        "gone": "unavailable",
        "by_hand": "unknown",
        "broken": "available",
    }
    state = ModelCatalogRepository(db).state("prov_1")
    assert state.generation == 0 and state.complete_at is None
    db.close()


def test_upgrade_idempotent(db_path):
    """Migrating twice applies nothing the second time."""
    clock = _clock()
    db = Database(db_path)
    first = MigrationRunner(db, clock).migrate()
    assert len(first) == len(discover_migrations())
    assert MigrationRunner(db, clock).migrate() == []
    db.close()


def test_schema_version_table_tracks_names(db_path):
    clock = _clock()
    db = Database(db_path)
    MigrationRunner(db, clock).migrate()
    rows = db.query("SELECT version, name FROM schema_migrations ORDER BY version")
    migrations = sorted(discover_migrations(), key=lambda m: m.version)
    assert [r["version"] for r in rows] == [m.version for m in migrations]
    assert [r["name"] for r in rows] == [m.name for m in migrations]
    db.close()


def test_newer_schema_than_supported_rejected(db_path, tmp_path):
    """A database migrated by a future version is rejected on verify()."""
    clock = _clock()
    future = tmp_path / "migrations_future"
    future.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0001_initial.sql", future / "0001_initial.sql")
    (future / "9999_future.sql").write_text(
        "CREATE TABLE future_table (id TEXT PRIMARY KEY)", encoding="utf-8"
    )
    db = Database(db_path)
    MigrationRunner(db, clock, directory=future).migrate()
    db.close()

    db2 = Database(db_path)
    with pytest.raises(ConfigurationError):
        MigrationRunner(db2, clock).verify()
    db2.close()


def test_existing_memories_start_as_used_at_their_last_change(db_path, tmp_path):
    """Plan 0.4.0 #75: after the upgrade an old memory is not «sin usar hace
    tiempo» just because nobody tracked its use before 0060."""
    clock = _clock()
    staged = _stage_migrations(tmp_path, 59)
    db = Database(db_path)
    MigrationRunner(db, clock, directory=staged).migrate()
    changed = "2026-10-01T00:00:00+00:00"
    db.execute(
        "INSERT INTO user_memory (id, kind, topic, text, provenance, confidence, "
        "created_at, updated_at) VALUES ('mem_u', 'preference', 't', 'x', 'user', 1.0, ?, ?)",
        ("2026-01-01T00:00:00+00:00", changed),
    )
    db.execute(
        "INSERT INTO project_memory (id, project_root, kind, topic, text, provenance, "
        "confidence, created_at, updated_at) "
        "VALUES ('mem_p', '/p', 'convention', 't', 'x', 'user', 1.0, ?, ?)",
        ("2026-01-01T00:00:00+00:00", changed),
    )
    MigrationRunner(db, clock).migrate()
    for table, memory_id in (("user_memory", "mem_u"), ("project_memory", "mem_p")):
        row = db.query_one(f"SELECT last_used_at FROM {table} WHERE id = ?", (memory_id,))
        assert row["last_used_at"] == changed


def test_a_running_flow_run_keeps_its_flow_from_the_upgrade_on(db_path, tmp_path):
    """0.4.6: a run in progress when the Engine updates takes its flow as it is then,
    approvals unchanged, and a later edit of the flow does not reach it."""
    import json

    from rinari.storage.repositories.agency import TeamRepository

    clock = _clock()
    staged = _stage_migrations(tmp_path, 82)
    db = Database(db_path)
    MigrationRunner(db, clock, directory=staged).migrate()
    steps = [{"name": "Uno", "agents": ["agt_1"], "instructions": "", "approval": "auto"}]
    db.execute(
        "INSERT INTO agency_flows (id, team_id, name, description, steps_json, created_at, "
        "updated_at) VALUES ('flow_1', 'team_1', 'Pieza', 'Algo', ?, 1, 1)",
        (json.dumps(steps),),
    )
    for run_id, status in (("run_live", "running"), ("run_done", "done")):
        db.execute(
            "INSERT INTO agency_flow_runs (id, flow_id, team_id, status, chain_id, created_at, "
            "updated_at) VALUES (?, 'flow_1', 'team_1', ?, 'chain_1', 1, 1)",
            (run_id, status),
        )
    MigrationRunner(db, clock).migrate()
    repo = TeamRepository(db)
    live = repo.flow_run("run_live")
    assert live["definition"] == {"name": "Pieza", "description": "Algo", "steps": steps}
    assert repo.flow_run("run_done")["definition"] is None
    db.execute("UPDATE agency_flows SET steps_json = '[]' WHERE id = 'flow_1'")
    assert repo.flow_run("run_live")["definition"]["steps"] == steps
