"""What each provider's list of models said, kept apart from its settings (0.4.6)."""

from __future__ import annotations

from dataclasses import dataclass

from rinari.storage.db import Database


@dataclass(frozen=True, slots=True)
class CatalogState:
    """What is known of one provider's list, for the provider as it is set up now."""

    #: Goes up when the destination, the account or the credential change. It
    #: tells one setup from another without saying anything of either.
    generation: int = 0
    #: Queries are numbered as they go out: the last one, and the last one
    #: whose answer counted.
    asked: int = 0
    applied: int = 0
    #: The last query, whatever came of it.
    checked_at: str | None = None
    #: The list in use: when it was read and how much of the whole it was.
    answered_at: str | None = None
    coverage: str | None = None
    complete_at: str | None = None
    #: The kind of the last failure, None after a good answer.
    error: str | None = None


class ModelCatalogRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def state(self, provider_id: str) -> CatalogState:
        row = self._db.query_one(
            "SELECT * FROM provider_catalogs WHERE provider_id = ?", (provider_id,)
        )
        if row is None:
            return CatalogState()
        return CatalogState(
            generation=row["generation"],
            asked=row["asked"],
            applied=row["applied"],
            checked_at=row["checked_at"],
            answered_at=row["answered_at"],
            coverage=row["coverage"],
            complete_at=row["complete_at"],
            error=row["error"],
        )

    def next_query(self, provider_id: str) -> int:
        """The number of a query about to go out."""
        with self._db.transaction():
            self._db.execute(
                """
                INSERT INTO provider_catalogs (provider_id, asked) VALUES (?, 1)
                ON CONFLICT(provider_id) DO UPDATE SET asked = asked + 1
                """,
                (provider_id,),
            )
            row = self._db.query_one(
                "SELECT asked FROM provider_catalogs WHERE provider_id = ?", (provider_id,)
            )
        return int(row["asked"])

    def note_answer(self, provider_id: str, query: int, *, at: str, coverage: str) -> None:
        self._db.execute(
            """
            UPDATE provider_catalogs
               SET applied = ?, checked_at = ?, answered_at = ?, coverage = ?, error = NULL,
                   complete_at = CASE WHEN ? = 'complete' THEN ? ELSE complete_at END
             WHERE provider_id = ?
            """,
            (query, at, at, coverage, coverage, at, provider_id),
        )

    def note_failure(self, provider_id: str, query: int, *, at: str, error: str) -> None:
        """The last good list stands. Only that it could not be read again is new."""
        self._db.execute(
            "UPDATE provider_catalogs SET checked_at = ?, error = ? "
            "WHERE provider_id = ? AND applied < ?",
            (at, error, provider_id, query),
        )

    def revision(self) -> int:
        row = self._db.query_one("SELECT revision FROM model_catalog_revision WHERE id = 1")
        return int(row["revision"])

    def changed(self) -> int:
        """Something a client shows changed: the new revision."""
        with self._db.transaction():
            catalog_changed(self._db)
            return self.revision()


def catalog_changed(db: Database) -> None:
    db.execute("UPDATE model_catalog_revision SET revision = revision + 1 WHERE id = 1")


def new_setup(db: Database, provider_id: str, *, same_account: bool) -> None:
    """The provider is set up another way: whatever was asked before is not about it.

    With another destination, account or credential, what the old list said goes
    too: which models are gone is settled again by the next whole list, and
    their last tests were made somewhere else."""
    with db.transaction():
        db.execute(
            """
            INSERT INTO provider_catalogs (provider_id, generation) VALUES (?, 1)
            ON CONFLICT(provider_id) DO UPDATE SET generation = generation + 1
            """,
            (provider_id,),
        )
        if same_account:
            return
        db.execute(
            "UPDATE provider_catalogs SET checked_at = NULL, answered_at = NULL, "
            "coverage = NULL, complete_at = NULL, error = NULL WHERE provider_id = ?",
            (provider_id,),
        )
        db.execute(
            "UPDATE models SET listed = NULL, unlisted_at = NULL, check_kind = NULL, "
            "check_at = NULL, check_error = NULL, answered_at = NULL, last_test_json = NULL, "
            "availability = CASE availability WHEN 'available' THEN 'unknown' "
            "ELSE availability END WHERE provider_id = ?",
            (provider_id,),
        )
        catalog_changed(db)
