from __future__ import annotations

import json

from rinari.storage.db import Database
from rinari.storage.records import ProviderCredentialRef, ProviderRecord
from rinari.storage.repositories.model_catalog import catalog_changed, new_setup

#: Settings about how a call is made. Any other may change where the provider
#: is or which account it uses, and then its list of models is another one.
_CALL_SETTINGS = frozenset(
    {"generation", "stream_read_timeout_s", "stream_timeouts", "vision_limits"}
)


class ProviderRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(self, rec: ProviderRecord) -> None:
        self._db.execute(
            """
            INSERT INTO providers (
                id, alias, type, auth_method, account_hint, endpoint,
                settings_json, default_model_id, last_used_model_id,
                status_connected, status_checked_at, created_at, updated_at, enabled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.id,
                rec.alias,
                rec.type,
                rec.auth_method,
                rec.account_hint,
                rec.endpoint,
                _dumps(rec.settings),
                rec.default_model_id,
                rec.last_used_model_id,
                _tri(rec.status_connected),
                rec.status_checked_at,
                rec.created_at,
                rec.updated_at,
                int(rec.enabled),
            ),
        )
        catalog_changed(self._db)

    def get(self, provider_id: str) -> ProviderRecord | None:
        row = self._db.query_one("SELECT * FROM providers WHERE id = ?", (provider_id,))
        return _row_to_record(row) if row else None

    def get_by_alias(self, alias: str) -> ProviderRecord | None:
        row = self._db.query_one("SELECT * FROM providers WHERE alias = ?", (alias,))
        return _row_to_record(row) if row else None

    def list(self) -> list[ProviderRecord]:
        rows = self._db.query("SELECT * FROM providers ORDER BY created_at, alias")
        return [_row_to_record(r) for r in rows]

    def update(self, rec: ProviderRecord) -> None:
        with self._db.transaction():
            before = self.get(rec.id)
            self._db.execute(
                """
                UPDATE providers SET
                    alias = ?, type = ?, auth_method = ?, account_hint = ?, endpoint = ?,
                    settings_json = ?, default_model_id = ?, last_used_model_id = ?,
                    status_connected = ?, status_checked_at = ?, updated_at = ?, enabled = ?
                WHERE id = ?
                """,
                (
                    rec.alias,
                    rec.type,
                    rec.auth_method,
                    rec.account_hint,
                    rec.endpoint,
                    _dumps(rec.settings),
                    rec.default_model_id,
                    rec.last_used_model_id,
                    _tri(rec.status_connected),
                    rec.status_checked_at,
                    rec.updated_at,
                    int(rec.enabled),
                    rec.id,
                ),
            )
            if before is None:
                return
            # Here and not in each service: the library and a sign-in write
            # these fields too, and a missed one would leave the old list.
            moved = _destination(before) != _destination(rec)
            if moved or before.enabled != rec.enabled:
                new_setup(self._db, rec.id, same_account=not moved)
            if _shown(before) != _shown(rec):
                catalog_changed(self._db)

    def delete(self, provider_id: str) -> bool:
        cursor = self._db.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
        if cursor.rowcount > 0:
            catalog_changed(self._db)
        return cursor.rowcount > 0

    def set_credential(self, ref: ProviderCredentialRef, *, same_account: bool = False) -> None:
        """`same_account`: a new token of the sign-in already in use."""
        self._db.execute(
            """
            INSERT INTO provider_credentials_metadata (provider_id, secret_ref, method, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                secret_ref = excluded.secret_ref,
                method = excluded.method,
                updated_at = excluded.updated_at
            """,
            (ref.provider_id, ref.secret_ref, ref.method, ref.updated_at),
        )
        if not same_account:
            new_setup(self._db, ref.provider_id, same_account=False)

    def get_credential(self, provider_id: str) -> ProviderCredentialRef | None:
        row = self._db.query_one(
            "SELECT * FROM provider_credentials_metadata WHERE provider_id = ?",
            (provider_id,),
        )
        if not row:
            return None
        return ProviderCredentialRef(
            provider_id=row["provider_id"],
            secret_ref=row["secret_ref"],
            method=row["method"],
            updated_at=row["updated_at"],
        )

    def retain_credential(self, ref: ProviderCredentialRef, retained_at: str) -> None:
        """Record that a credential was kept on purpose after removing its provider.

        Uses its own table on purpose: `provider_credentials_metadata` is
        cascade-deleted with the provider row, so retention cannot live there.
        """
        self._db.execute(
            """
            INSERT INTO retained_credentials (provider_id, secret_ref, method, retained_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                secret_ref = excluded.secret_ref,
                method = excluded.method,
                retained_at = excluded.retained_at
            """,
            (ref.provider_id, ref.secret_ref, ref.method, retained_at),
        )

    def list_retained_credential_ids(self) -> list[str]:
        """Credential ids kept on purpose after the provider was removed."""
        rows = self._db.query("SELECT provider_id FROM retained_credentials")
        return [row["provider_id"] for row in rows]

    def get_retained_credential(self, provider_id: str) -> ProviderCredentialRef | None:
        row = self._db.query_one(
            "SELECT * FROM retained_credentials WHERE provider_id = ?", (provider_id,)
        )
        if not row:
            return None
        return ProviderCredentialRef(
            provider_id=row["provider_id"],
            secret_ref=row["secret_ref"],
            method=row["method"],
            updated_at=row["retained_at"],
        )

    def credential_exists(self, provider_id: str) -> bool:
        row = self._db.query_one("SELECT 1 FROM providers WHERE id = ?", (provider_id,))
        return row is not None

    # -- pending credential cleanup (rotation leftovers, per reference) ----

    def add_pending_credential_cleanup(self, provider_id: str, secret_ref: str, at: str) -> None:
        """Track a replaced credential reference that still needs a store delete."""
        self._db.execute(
            """
            INSERT INTO pending_credential_cleanup (provider_id, secret_ref, requested_at)
            VALUES (?, ?, ?)
            ON CONFLICT(secret_ref) DO NOTHING
            """,
            (provider_id, secret_ref, at),
        )

    def list_pending_credential_cleanup(self) -> list[dict[str, str]]:
        rows = self._db.query(
            "SELECT provider_id, secret_ref, requested_at FROM pending_credential_cleanup"
        )
        return [
            {
                "provider_id": row["provider_id"],
                "secret_ref": row["secret_ref"],
                "requested_at": row["requested_at"],
            }
            for row in rows
        ]

    def remove_pending_credential_cleanup(self, secret_ref: str) -> bool:
        cursor = self._db.execute(
            "DELETE FROM pending_credential_cleanup WHERE secret_ref = ?", (secret_ref,)
        )
        return cursor.rowcount > 0

    def delete_credential(self, provider_id: str) -> bool:
        cursor = self._db.execute(
            "DELETE FROM provider_credentials_metadata WHERE provider_id = ?",
            (provider_id,),
        )
        if cursor.rowcount > 0:
            # Signed out: the last list stands until another account comes in.
            new_setup(self._db, provider_id, same_account=True)
            catalog_changed(self._db)
        return cursor.rowcount > 0


def _destination(rec: ProviderRecord) -> tuple:
    """What decides which list of models this is."""
    settings = {k: v for k, v in (rec.settings or {}).items() if k not in _CALL_SETTINGS}
    return rec.type, rec.auth_method, rec.endpoint or "", settings


def _shown(rec: ProviderRecord) -> tuple:
    """What a client shows of a provider, dates and last use aside."""
    return (
        rec.alias,
        rec.type,
        rec.auth_method,
        rec.account_hint,
        rec.endpoint,
        rec.settings,
        rec.default_model_id,
        rec.status_connected,
        rec.enabled,
    )


def _dumps(value: dict) -> str:
    return json.dumps(value, sort_keys=True)


def _loads(value: str) -> dict:
    return json.loads(value) if value else {}


def _tri(value: bool | None) -> int | None:
    return None if value is None else int(value)


def _untri(value: int | None) -> bool | None:
    return None if value is None else bool(value)


def _row_to_record(row: dict) -> ProviderRecord:
    return ProviderRecord(
        id=row["id"],
        alias=row["alias"],
        type=row["type"],
        auth_method=row["auth_method"],
        account_hint=row["account_hint"],
        endpoint=row["endpoint"],
        settings=_loads(row["settings_json"]),
        default_model_id=row["default_model_id"],
        last_used_model_id=row["last_used_model_id"],
        status_connected=_untri(row["status_connected"]),
        status_checked_at=row["status_checked_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        enabled=bool(row["enabled"]),
    )
