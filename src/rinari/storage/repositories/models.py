import json

from rinari.storage.db import Database
from rinari.storage.records import ModelRecord
from rinari.storage.repositories.model_catalog import catalog_changed


class ModelRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(self, rec: ModelRecord) -> None:
        self._db.execute(
            """
            INSERT INTO models (
                id, alias, provider_id, provider_model_id,
                settings_json, capabilities_json, availability, created_at, updated_at,
                origin, listed, listed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.id,
                rec.alias,
                rec.provider_id,
                rec.provider_model_id,
                json.dumps(rec.settings, sort_keys=True),
                json.dumps(rec.capabilities, sort_keys=True)
                if rec.capabilities is not None
                else None,
                rec.availability,
                rec.created_at,
                rec.updated_at,
                rec.origin,
                _tri(rec.listed),
                rec.listed_at,
            ),
        )
        catalog_changed(self._db)

    def get(self, model_id: str) -> ModelRecord | None:
        row = self._db.query_one("SELECT * FROM models WHERE id = ?", (model_id,))
        return _row_to_record(row) if row else None

    def get_by_alias(self, provider_id: str, alias: str) -> ModelRecord | None:
        row = self._db.query_one(
            "SELECT * FROM models WHERE provider_id = ? AND alias = ?",
            (provider_id, alias),
        )
        return _row_to_record(row) if row else None

    def get_by_provider_model_id(
        self, provider_id: str, provider_model_id: str
    ) -> ModelRecord | None:
        row = self._db.query_one(
            "SELECT * FROM models WHERE provider_id = ? AND provider_model_id = ?",
            (provider_id, provider_model_id),
        )
        return _row_to_record(row) if row else None

    def list(self, provider_id: str | None = None) -> list[ModelRecord]:
        if provider_id is None:
            rows = self._db.query("SELECT * FROM models ORDER BY updated_at DESC, alias")
        else:
            rows = self._db.query(
                "SELECT * FROM models WHERE provider_id = ? ORDER BY alias", (provider_id,)
            )
        return [_row_to_record(r) for r in rows]

    def update(self, rec: ModelRecord) -> None:
        with self._db.transaction():
            before = self.get(rec.id)
            self._db.execute(
                """
                UPDATE models SET
                    alias = ?, provider_model_id = ?, settings_json = ?,
                    capabilities_json = ?, availability = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    rec.alias,
                    rec.provider_model_id,
                    json.dumps(rec.settings, sort_keys=True),
                    json.dumps(rec.capabilities, sort_keys=True)
                    if rec.capabilities is not None
                    else None,
                    rec.availability,
                    rec.updated_at,
                    rec.id,
                ),
            )
            if before is not None and _shown(before) != _shown(rec):
                catalog_changed(self._db)

    def save_listing(self, rec: ModelRecord) -> None:
        """What a list of the provider said of a model. The owner's own words for
        it (alias, capabilities) are not touched, and the revision is the
        caller's: most lists only confirm what was there."""
        self._db.execute(
            """
            UPDATE models SET
                provider_model_id = ?, settings_json = ?, availability = ?, updated_at = ?,
                listed = ?, listed_at = ?, unlisted_at = ?
            WHERE id = ?
            """,
            (
                rec.provider_model_id,
                json.dumps(rec.settings, sort_keys=True),
                rec.availability,
                rec.updated_at,
                _tri(rec.listed),
                rec.listed_at,
                rec.unlisted_at,
                rec.id,
            ),
        )

    def note_check(
        self, model_id: str, *, kind: str, at: str, error: str | None = None, gone: bool = False
    ) -> None:
        """The last test or call that reached the provider, by kind and result.
        `gone`: the provider said it does not offer the model, which cancels
        that it ever answered."""
        self._db.execute(
            """
            UPDATE models SET
                check_kind = ?, check_at = ?, check_error = ?,
                answered_at = CASE WHEN ? IS NULL THEN ? WHEN ? THEN NULL ELSE answered_at END
            WHERE id = ?
            """,
            (kind, at, error, error, at, gone, model_id),
        )

    def save_test(self, model_id: str, found: dict) -> None:
        """What the last test found, thing by thing, with its date."""
        self._db.execute(
            "UPDATE models SET last_test_json = ? WHERE id = ?",
            (json.dumps(found, sort_keys=True), model_id),
        )

    def delete(self, model_id: str) -> bool:
        cursor = self._db.execute("DELETE FROM models WHERE id = ?", (model_id,))
        if cursor.rowcount > 0:
            catalog_changed(self._db)
        return cursor.rowcount > 0

    def delete_by_provider(self, provider_id: str) -> int:
        cursor = self._db.execute("DELETE FROM models WHERE provider_id = ?", (provider_id,))
        if cursor.rowcount > 0:
            catalog_changed(self._db)
        return cursor.rowcount


def _shown(rec: ModelRecord) -> tuple:
    """What a client shows of a model. The date of a list is not news."""
    settings = {k: v for k, v in (rec.settings or {}).items() if k != "discovered_at"}
    return rec.alias, rec.provider_model_id, settings, rec.capabilities, rec.availability


def _tri(value: bool | None) -> int | None:
    return None if value is None else int(value)


def _row_to_record(row: dict) -> ModelRecord:
    capabilities = row["capabilities_json"]
    return ModelRecord(
        id=row["id"],
        alias=row["alias"],
        provider_id=row["provider_id"],
        provider_model_id=row["provider_model_id"],
        settings=json.loads(row["settings_json"]) if row["settings_json"] else {},
        capabilities=json.loads(capabilities) if capabilities else None,
        availability=row["availability"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        origin=row["origin"],
        listed=None if row["listed"] is None else bool(row["listed"]),
        listed_at=row["listed_at"],
        unlisted_at=row["unlisted_at"],
        check_kind=row["check_kind"],
        check_at=row["check_at"],
        check_error=row["check_error"],
        answered_at=row["answered_at"],
        last_test=json.loads(row["last_test_json"]) if row["last_test_json"] else None,
    )
