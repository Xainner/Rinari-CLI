"""Provider Registry Service (docs/commands.md sections 13-15, 71).

Owns the active selection (config_values), credential references, and
adapter-backed health checks. Architectural invariant: switching the
active provider (`use`) never deletes providers, models, or credentials.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

from rinari.application.context import AppContext
from rinari.application.credentials import (
    CredentialStore,
    validate_env_name,
)
from rinari.application.model_selection import first_choice, selectable
from rinari.providers.adapters.base import ProviderHealth
from rinari.providers.registry import adapter_for, validate_provider_type
from rinari.shared.clock import now_iso
from rinari.shared.errors import (
    ConflictError,
    InvalidUsageError,
    NotFoundError,
    ProviderDisabledError,
)
from rinari.shared.locking import file_lock
from rinari.storage.records import (
    ConfigValue,
    ProviderCredentialRef,
    ProviderRecord,
)


@dataclass(frozen=True, slots=True)
class AddProviderInput:
    alias: str
    provider_type: str
    auth_method: str = "api-key"
    endpoint: str | None = None
    account_hint: str | None = None
    secret: str | None = None
    secret_env: str | None = None
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProviderSelection:
    provider: ProviderRecord
    model: Any | None  # ModelRecord | None (kept Any to avoid a hard import cycle)


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    source: str
    name: str
    detail: str
    provider_type: str
    endpoint: str | None = None


KEY_ACTIVE_PROVIDER = "active_provider"
KEY_ACTIVE_MODEL = "active_model"
#: Providers served by an external CLI (Claude Subscription) are opt-in:
#: off until the owner turns them on in Settings. Anthropic allows using a
#: plan through `claude -p` in third-party apps, but a public app offering
#: it by default is not settled, so nobody gets it without asking.
KEY_EXTERNAL_RUNTIMES = "providers.external_runtimes"

#: `details["credential"]` of the error for a provider with no key here.
MISSING_KEY = "missing"


def missing_key_error(record: ProviderRecord):
    """An AUTH failure that names the provider and says where its key is."""
    from rinari.providers.errors import ProviderError, ProviderErrorCode

    error = ProviderError(
        f"{record.alias} has no API key in this environment",
        code=ProviderErrorCode.AUTH,
        retryable=False,
        provider=record.alias,
        hint=(
            "Keys do not travel with your library: copy it from an environment where "
            "this provider is connected (Settings → Your library) or set it here with "
            f"`rinari providers auth {record.alias}`."
        ),
    )
    error.details["credential"] = MISSING_KEY
    error.details["provider_id"] = record.id
    error.details["provider_alias"] = record.alias
    return error


class ProviderService:
    def __init__(
        self,
        ctx: AppContext,
        http_client: httpx.Client | None = None,
        credentials: CredentialStore | None = None,
    ) -> None:
        self._ctx = ctx
        self._client = http_client
        self._credentials = credentials or CredentialStore(ctx.layout)

    def _now(self) -> str:
        return now_iso(self._ctx.clock)

    # -- lookup ---------------------------------------------------------

    def external_runtimes_enabled(self) -> bool:
        return self._ctx.config_repo.get(KEY_EXTERNAL_RUNTIMES) == "on"

    def set_external_runtimes_enabled(self, enabled: bool) -> bool:
        self._ctx.config_repo.set(
            ConfigValue(
                key=KEY_EXTERNAL_RUNTIMES,
                value="on" if enabled else "off",
                updated_at=self._now(),
            )
        )
        return enabled

    def list(self, *, include_disabled: bool = True) -> list[ProviderRecord]:
        records = self._ctx.provider_repo.list()
        return records if include_disabled else [r for r in records if r.enabled]

    def set_enabled(self, ref: str, enabled: bool) -> ProviderRecord:
        """Turn a provider on or off (plan 0.4.0 #97). Off, its models leave
        every picker and nothing calls it; the credential stays. Turning off
        the active provider leaves Rinari without one until another is used."""
        record = self.get(ref)
        if record.enabled != enabled:
            record.enabled = enabled
            record.updated_at = self._now()
            self._ctx.provider_repo.update(record)
        return record

    @staticmethod
    def ensure_enabled(record: ProviderRecord, model: str | None = None) -> None:
        if not record.enabled:
            raise ProviderDisabledError(record.id, record.alias, model)

    def get(self, ref: str) -> ProviderRecord:
        record = self._ctx.provider_repo.get(ref)
        if record is None:
            record = self._ctx.provider_repo.get_by_alias(ref)
        if record is None:
            known = [p.alias for p in self.list()]
            hint = f"Known providers: {', '.join(known)}." if known else "No providers saved yet."
            raise NotFoundError(f"Provider not found: {ref}", hint=hint)
        return record

    # -- lifecycle ------------------------------------------------------

    def _credential_lock(self) -> Any:
        """Exclusión con la limpieza del vault: un alta escribe la credencial
        dentro de su transacción y hasta el commit otra conexión no ve la fila.
        """
        lock_path = getattr(self._credentials, "lock_path", None)
        if lock_path is None:
            return contextlib.nullcontext()
        return file_lock(lock_path)

    def add(self, input: AddProviderInput) -> ProviderRecord:
        with self._credential_lock():
            return self._add(input)

    def _add(self, input: AddProviderInput) -> ProviderRecord:
        if input.auth_method == "external-cli" and not self.external_runtimes_enabled():
            raise InvalidUsageError(
                "Claude Subscription is turned off",
                hint="Turn it on in Settings > Providers (experimental).",
            )
        validate_provider_type(
            input.provider_type, input.auth_method, input.settings.get("protocol")
        )
        if self._ctx.provider_repo.get_by_alias(input.alias) is not None:
            raise ConflictError(
                f"Provider alias already exists: {input.alias}",
                hint="Use another alias or `rinari providers rename`.",
            )
        if (
            input.secret is None
            and input.secret_env is None
            and input.auth_method not in ("none", "oauth", "external-cli")
        ):
            raise InvalidUsageError(
                "A credential is required",
                hint="Pass --api-key <value> or --api-key-env <VAR>, or use --no-auth.",
            )
        if input.secret is not None and input.secret_env is not None:
            raise InvalidUsageError("Use either --api-key or --api-key-env, not both")
        # An external runtime owns its own authentication: a credential here
        # would be stored for nothing and would suggest Rinari holds the
        # account (plan sections 27, 28).
        if input.auth_method == "external-cli" and (
            input.secret is not None or input.secret_env is not None
        ):
            raise InvalidUsageError(
                "This provider does not take a credential",
                hint="Authentication belongs to the external CLI.",
            )
        # F1: validate the env NAME before any write. A rejected reference is
        # never persisted and never echoed back (it may hold a pasted key).
        if input.secret_env is not None:
            validate_env_name(input.secret_env)
        # F5: a provider without any usable base URL would persist fine and
        # then fail on every call; reject it up front.
        if input.provider_type == "custom" and not (input.endpoint or "").strip():
            raise InvalidUsageError(
                "A custom provider requires an endpoint",
                hint="Pass --endpoint https://host/v1 (or a base_url setting).",
            )

        now = self._now()
        record = ProviderRecord(
            id=self._ctx.ids.new("prov"),
            alias=input.alias,
            type=input.provider_type,
            auth_method=input.auth_method,
            account_hint=input.account_hint,
            endpoint=input.endpoint,
            settings=dict(input.settings),
            default_model_id=None,
            last_used_model_id=None,
            status_connected=None,
            status_checked_at=None,
            created_at=now,
            updated_at=now,
        )
        with self._ctx.db.transaction():
            self._ctx.provider_repo.insert(record)
            if record.auth_method == "oauth":
                from rinari.providers.catalog import product_for

                if (
                    product_for(record) not in ("chatgpt", "github-copilot")
                    or input.secret
                    or input.secret_env
                ):
                    raise InvalidUsageError(
                        "Use interactive login with a supported subscription endpoint."
                    )
            if record.auth_method == "external-cli":
                from rinari.providers.catalog import product_for

                if product_for(record) != "claude-subscription":
                    raise InvalidUsageError(
                        "Unsupported external CLI provider.",
                        hint="Add it from the Claude Subscription catalog entry.",
                    )
                from rinari.providers.claude_cli import is_claude_binary

                override = (record.settings or {}).get("command_path")
                if override is not None and not (
                    isinstance(override, str) and is_claude_binary(override)
                ):
                    raise InvalidUsageError(
                        "command_path must point at the Claude Code CLI",
                        hint="Expected an existing file named claude, claude.exe or claude.cmd.",
                    )
                # Prove the transport is usable before saving the provider,
                # without spending an inference call. A provider that cannot
                # be shown to run on a subscription is never created: a saved
                # one that merely looks connected is how API billing sneaks in.
                adapter_for(record).require_subscription()
            if record.auth_method not in ("none", "oauth", "external-cli"):
                if input.secret is not None:
                    secret_ref = self._credentials.store_provider_secret(record.id, input.secret)
                else:
                    secret_ref = f"env://{input.secret_env}"
                self._ctx.provider_repo.set_credential(
                    ProviderCredentialRef(
                        provider_id=record.id,
                        secret_ref=secret_ref,
                        method=record.auth_method,
                        updated_at=now,
                    )
                )
            if self._ctx.config_repo.get(KEY_ACTIVE_PROVIDER) is None:
                self._ctx.config_repo.set(
                    ConfigValue(key=KEY_ACTIVE_PROVIDER, value=record.id, updated_at=now)
                )
        return record

    def rename(self, ref: str, new_alias: str) -> ProviderRecord:
        record = self.get(ref)
        if new_alias == record.alias:
            return record
        if self._ctx.provider_repo.get_by_alias(new_alias) is not None:
            raise ConflictError(f"Provider alias already exists: {new_alias}")
        with self._ctx.db.transaction():
            record.alias = new_alias
            record.updated_at = self._now()
            self._ctx.provider_repo.update(record)
        return record

    def update(
        self,
        ref: str,
        *,
        endpoint: str | None = None,
        settings: dict[str, Any] | None = None,
        account_hint: str | None = None,
    ) -> ProviderRecord:
        """Edit connection fields in place (endpoint/settings/hint).

        Renames and credential rotation stay in `rename`/`set_auth`.
        Changing the endpoint invalidates the last health check.
        """
        record = self.get(ref)
        changed = False
        if record.auth_method == "external-cli":
            # Endpoint and transport are what make the record this product
            # (`product_for` needs all three signals): editing them would
            # quietly turn it into a different provider.
            if endpoint is not None and endpoint.strip() != (record.endpoint or ""):
                raise InvalidUsageError("This provider's endpoint cannot be changed")
            if settings is not None and (
                settings.get("transport") != (record.settings or {}).get("transport")
                or settings.get("product_id") != (record.settings or {}).get("product_id")
            ):
                raise InvalidUsageError("This provider's transport cannot be changed")
        if endpoint is not None:
            if not endpoint.strip():
                raise InvalidUsageError("Endpoint must be a non-empty string")
            record.endpoint = endpoint.strip()
            record.status_connected = None
            record.status_checked_at = None
            changed = True
        if settings is not None:
            if not isinstance(settings, dict):
                raise InvalidUsageError("Settings must be an object")
            # F5: the same registry rules as creation apply on edit; an
            # unknown adapter protocol must not be persisted via update.
            validate_provider_type(
                record.type,
                record.auth_method,
                settings.get("protocol", record.settings.get("protocol")),
            )
            record.settings = dict(settings)
            changed = True
        if account_hint is not None:
            if not isinstance(account_hint, str):
                raise InvalidUsageError("Account hint must be a string")
            record.account_hint = account_hint
            changed = True
        if changed:
            record.updated_at = self._now()
            self._ctx.provider_repo.update(record)
        return record

    def apply_update(
        self,
        ref: str,
        *,
        new_alias: str | None = None,
        endpoint: str | None = None,
        settings: dict[str, Any] | None = None,
        account_hint: str | None = None,
        secret: str | None = None,
        secret_env: str | None = None,
    ) -> ProviderRecord:
        """Atomic combined edit (F4/F5): validate everything, then apply.

        Absent fields mean "leave unchanged"; a rename, a credential source
        change and connection fields are validated as one operation so a
        rejected update leaves no partial changes (alias, credential or
        settings already mutated) behind. Credential storage lives outside
        SQL, so the credential path reuses the rotation-safe `set_auth`
        ordering: write the new value first, retire the old one only after
        the record update commits.
        """
        record = self.get(ref)
        if new_alias is not None:
            new_alias = new_alias.strip()
            if not new_alias:
                raise InvalidUsageError("Alias must be a non-empty string")
        if secret is not None and secret_env is not None:
            raise InvalidUsageError("Use either --api-key or --api-key-env, not both")
        if secret_env is not None:
            # F1/F2: a malformed env reference must be rejected before any
            # state (or secret) changes, keeping the previous credential.
            validate_env_name(secret_env)
        if (
            secret is None
            and secret_env is None
            and new_alias is None
            and endpoint is None
            and settings is None
            and account_hint is None
        ):
            raise InvalidUsageError(
                "Nothing to update: pass alias, endpoint, settings, account_hint, "
                "secret or secret_env."
            )

        # -- validation phase (no writes) --------------------------------
        if settings is not None:
            if not isinstance(settings, dict):
                raise InvalidUsageError("Settings must be an object")
            validate_provider_type(
                record.type,
                record.auth_method,
                settings.get("protocol", record.settings.get("protocol")),
            )
        if (
            new_alias is not None
            and new_alias != record.alias
            and self._ctx.provider_repo.get_by_alias(new_alias) is not None
        ):
            raise ConflictError(f"Provider alias already exists: {new_alias}")
        if endpoint is not None and not endpoint.strip():
            raise InvalidUsageError("Endpoint must be a non-empty string")

        # -- apply phase --------------------------------------------------
        now = self._now()
        previous_ref: str | None = None
        staged_ref: str | None = None
        with self._credential_lock():
            existing = self._ctx.provider_repo.get_credential(record.id)
            previous_ref = existing.secret_ref if existing is not None else None
            try:
                # Rotation protocol (review P1): stage the new value under a
                # FRESH reference *before* any destructive step. The previous
                # resolvable value is never overwritten, so neither an SQL
                # failure, a failed cleanup nor a process kill can lose the
                # currently confirmed credential.
                if secret is not None:
                    staged_ref = self._stage_candidate(record.id, secret)
                with self._ctx.db.transaction():
                    if staged_ref is not None or secret_env is not None:
                        secret_ref = staged_ref if staged_ref is not None else f"env://{secret_env}"
                        self._ctx.provider_repo.set_credential(
                            ProviderCredentialRef(
                                provider_id=record.id,
                                secret_ref=secret_ref,
                                method="api-key",
                                updated_at=now,
                            )
                        )
                        record.auth_method = "api-key"
                        record.status_connected = None
                        record.status_checked_at = None
                    if new_alias is not None:
                        record.alias = new_alias
                    if endpoint is not None:
                        record.endpoint = endpoint.strip()
                        record.status_connected = None
                        record.status_checked_at = None
                    if settings is not None:
                        record.settings = dict(settings)
                    if account_hint is not None:
                        record.account_hint = account_hint
                    record.updated_at = now
                    if staged_ref is not None:
                        self._ctx.provider_repo.remove_pending_credential_cleanup(staged_ref)
                    self._ctx.provider_repo.update(record)
                    # Pending row inside the same transaction: a crash before
                    # or after the commit leaves the old reference tracked.
                    if previous_ref is not None and previous_ref != (
                        staged_ref or f"env://{secret_env}"
                    ):
                        self._ctx.provider_repo.add_pending_credential_cleanup(
                            record.id, previous_ref, now
                        )
            except Exception:
                # SQL rolled back (or staging failed): the confirmed record
                # still points at the previous reference, which was never
                # modified. Only the fresh candidate needs cleanup, and its
                # failure is recorded, never fatal.
                if staged_ref is not None:
                    with contextlib.suppress(Exception):
                        self._retire_previous_reference(record.id, staged_ref, "", now)
                raise
        # Retire the previous secret only after the new state committed and
        # only if the reference actually changed (rotation-safe ordering). A
        # crash from here on leaves the previous copy as a resolvable orphan
        # until `rinari secrets cleanup` removes it — never a lost key. A
        # FAILED delete never propagates: the update is already confirmed;
        # the old reference is recorded as pending cleanup instead.
        if secret is not None or secret_env is not None:
            current = self._ctx.provider_repo.get_credential(record.id)
            if previous_ref is not None and current is not None:
                self._retire_previous_reference(record.id, previous_ref, current.secret_ref, now)
        return record

    def remove(
        self, ref: str, switch_to: str | None = None, keep_credentials: bool = False
    ) -> ProviderRecord:
        with self._credential_lock():
            return self._remove(ref, switch_to=switch_to, keep_credentials=keep_credentials)

    def _remove(
        self, ref: str, switch_to: str | None = None, keep_credentials: bool = False
    ) -> ProviderRecord:
        record = self.get(ref)
        active_id = self._ctx.config_repo.get(KEY_ACTIVE_PROVIDER)
        was_active = active_id == record.id
        others = [p for p in self._ctx.provider_repo.list() if p.id != record.id]
        # The only provider can go (plan 0.4.0 #19): Rinari is left without
        # one and the app opens the setup assistant. With others, which one
        # takes over is still the owner's choice.
        if was_active and switch_to is None and others:
            raise InvalidUsageError(
                f"Provider {record.alias!r} is active. Select another provider first.",
                hint=f"rinari providers remove {record.alias} --switch-to <alias>",
            )
        target = self.get(switch_to) if switch_to is not None else None

        credential = self._ctx.provider_repo.get_credential(record.id)
        with self._ctx.db.transaction():
            self._ctx.model_repo.delete_by_provider(record.id)
            if was_active:
                now = self._now()
                if target is not None:
                    fallback = self.default_model(target)
                    self._ctx.config_repo.set(
                        ConfigValue(key=KEY_ACTIVE_PROVIDER, value=target.id, updated_at=now)
                    )
                    if fallback is not None:
                        self._ctx.config_repo.set(
                            ConfigValue(key=KEY_ACTIVE_MODEL, value=fallback.id, updated_at=now)
                        )
                    else:
                        self._ctx.config_repo.delete(KEY_ACTIVE_MODEL)
                else:
                    self._ctx.config_repo.delete(KEY_ACTIVE_PROVIDER)
                    self._ctx.config_repo.delete(KEY_ACTIVE_MODEL)
            if keep_credentials and credential is not None:
                # La retención se registra en su propia tabla: la metadata se
                # borra en cascada con el proveedor y no sirve para esto.
                self._ctx.provider_repo.retain_credential(credential, retained_at=self._now())
            self._forget_library_keys(record.id)
            self._ctx.provider_repo.delete(record.id)
        if credential is not None and not keep_credentials:
            self._credentials.delete(credential.secret_ref)
        return record

    def _forget_library_keys(self, provider_id: str) -> None:
        """The library keys it answered to (K1) go with it."""
        from rinari.library.kinds import KEY_PROVIDER_LIBRARY_KEYS, joined_keys

        joined = joined_keys(self._ctx)
        left = {key: pid for key, pid in joined.items() if pid != provider_id}
        if left != joined:
            self._ctx.config_repo.set_json(KEY_PROVIDER_LIBRARY_KEYS, left, self._now())

    def _stage_candidate(self, provider_id: str, secret: str) -> str:
        def record_candidate(ref):
            with self._ctx.db.transaction():
                self._ctx.provider_repo.add_pending_credential_cleanup(
                    provider_id, ref, self._now()
                )

        return self._credentials.stage_unique_provider_secret(
            provider_id, secret, before_write=record_candidate
        )

    def _retire_previous_reference(
        self,
        provider_id: str,
        previous_ref: str,
        current_ref: str,
        now: str,
    ) -> bool:
        """Post-commit attempt to delete the replaced credential reference.

        Review rework: the pending row is registered INSIDE the rotation
        transaction (see _set_auth_locked/apply_update), so a crash between
        commit and this call still leaves the old reference tracked. This
        method only tries to complete the work: when the store delete
        succeeds — or the value is already gone — the pending row is
        removed. Any other failure keeps the row for a later attempt and
        never raises: the update is confirmed, cleanup failure must not
        report the whole operation as failed.
        """
        if previous_ref == current_ref:
            return True
        try:
            self._credentials.delete(previous_ref)
            if self._credentials.exists(previous_ref):
                return False
            with self._ctx.db.transaction():
                self._ctx.provider_repo.remove_pending_credential_cleanup(previous_ref)
        except Exception:
            return False  # pending row stays; a later run retries it
        return True

    def run_pending_credential_cleanup(self, *, lock_timeout: float = 5.0) -> int:
        """Sweep pending rows: delete the store value, retire the row.

        Idempotent: a missing store value completes the cleanup (the delete
        already happened); a store ACCESS error keeps the row for retry.
        Runs best-effort after rotations and is exposed via
        `rinari secrets cleanup`; never raises for individual entries.
        """
        completed = 0
        with file_lock(self._ctx.layout.credentials_lock, timeout=lock_timeout):
            protected = {
                row["secret_ref"]
                for row in self._ctx.db.query(
                    "SELECT secret_ref FROM provider_credentials_metadata "
                    "UNION SELECT secret_ref FROM retained_credentials"
                )
            }
            for entry in self._ctx.provider_repo.list_pending_credential_cleanup():
                secret_ref = entry["secret_ref"]
                if secret_ref in protected:
                    continue
                if self._retire_previous_reference(
                    entry["provider_id"], secret_ref, "", self._now()
                ):
                    completed += 1
        return completed

    def set_auth(
        self, ref: str, secret: str | None = None, secret_env: str | None = None
    ) -> ProviderRecord:
        record = self.get(ref)
        if self.get(ref).auth_method == "external-cli":
            raise InvalidUsageError(
                "This provider does not take a credential",
                hint="Authentication belongs to the external CLI.",
            )
        if (secret is None) == (secret_env is None):
            raise InvalidUsageError("Pass exactly one of --api-key or --api-key-env")
        # F2: validate the new source structurally *before* touching state.
        # A malformed env reference must not retire the previous credential.
        if secret_env is not None:
            validate_env_name(secret_env)
        with self._credential_lock():
            return self._set_auth_locked(record, secret, secret_env, self._now())

    def _set_auth_locked(
        self,
        record: ProviderRecord,
        secret: str | None,
        secret_env: str | None,
        now: str,
        auth_method: str = "api-key",
        renewed: bool = False,
    ) -> ProviderRecord:
        existing = self._ctx.provider_repo.get_credential(record.id)
        previous_ref = existing.secret_ref if existing is not None else None
        staged_ref: str | None = None
        try:
            # Rotation protocol (review P1): stage the new value under a
            # FRESH reference *before* any destructive step; see apply_update.
            if secret is not None:
                staged_ref = self._stage_candidate(record.id, secret)
            with self._ctx.db.transaction():
                if staged_ref is not None or secret_env is not None:
                    secret_ref = staged_ref if staged_ref is not None else f"env://{secret_env}"
                    self._ctx.provider_repo.set_credential(
                        ProviderCredentialRef(
                            provider_id=record.id,
                            secret_ref=secret_ref,
                            method=auth_method,
                            updated_at=now,
                        ),
                        same_account=renewed,
                    )
                    record.auth_method = auth_method
                    if not renewed:
                        record.status_connected = None
                        record.status_checked_at = None
                    record.updated_at = now
                    if staged_ref is not None:
                        self._ctx.provider_repo.remove_pending_credential_cleanup(staged_ref)
                    self._ctx.provider_repo.update(record)
                # The pending row is part of the same transaction: a crash
                # before or after the commit leaves the old reference tracked
                # exactly once (review: coordination, not suppression).
                if previous_ref is not None and previous_ref != (
                    staged_ref or f"env://{secret_env}"
                ):
                    self._ctx.provider_repo.add_pending_credential_cleanup(
                        record.id, previous_ref, now
                    )
        except Exception:
            # SQL rolled back (or staging failed): the confirmed record still
            # points at the untouched previous reference. Only the candidate
            # needs cleanup; its failure is never fatal.
            if staged_ref is not None:
                with contextlib.suppress(Exception):
                    self._retire_previous_reference(record.id, staged_ref, "", now)
            raise
        # Retire the previous reference only after the new state committed.
        # Never raises (review P1): a failed delete records the old reference
        # as pending cleanup instead of failing a confirmed rotation.
        if previous_ref is not None:
            current = self._ctx.provider_repo.get_credential(record.id)
            if current is not None:
                self._retire_previous_reference(record.id, previous_ref, current.secret_ref, now)
        return record

    def logout(self, ref: str) -> ProviderRecord:
        record = self.get(ref)
        credential = self._ctx.provider_repo.get_credential(record.id)
        with self._ctx.db.transaction():
            if credential is not None:
                self._credentials.delete(credential.secret_ref)
                self._ctx.provider_repo.delete_credential(record.id)
            record.status_connected = False
            record.updated_at = self._now()
            self._ctx.provider_repo.update(record)
        return record

    def login(self, ref: str) -> ProviderRecord:
        record = self.get(ref)
        try:
            result = adapter_for(record, self._client).login()
        except NotImplementedError:
            raise InvalidUsageError(
                f"Provider type {record.type!r} does not support interactive login yet",
                hint=(
                    f"Use `rinari providers auth {record.alias} --api-key <value>` or "
                    f"--api-key-env <VAR> instead."
                ),
            ) from None
        if not result.connected:
            raise InvalidUsageError(
                f"Login failed for {record.alias!r}: {result.detail or 'see provider'}"
            )
        with self._ctx.db.transaction():
            record.status_connected = True
            record.status_checked_at = self._now()
            self._ctx.provider_repo.update(record)
        return record

    # -- active selection ------------------------------------------------

    def use(self, ref: str) -> ProviderSelection:
        record = self.get(ref)
        self.ensure_enabled(record)
        model = self.default_model(record)
        now = self._now()
        with self._ctx.db.transaction():
            self._ctx.config_repo.set(
                ConfigValue(key=KEY_ACTIVE_PROVIDER, value=record.id, updated_at=now)
            )
            if model is not None:
                self._ctx.config_repo.set(
                    ConfigValue(key=KEY_ACTIVE_MODEL, value=model.id, updated_at=now)
                )
            else:
                self._ctx.config_repo.delete(KEY_ACTIVE_MODEL)
        return ProviderSelection(provider=record, model=model)

    def current(self) -> ProviderSelection | None:
        provider_id = self._ctx.config_repo.get(KEY_ACTIVE_PROVIDER)
        if provider_id is None:
            return None
        provider = self._ctx.provider_repo.get(provider_id)
        if provider is None or not provider.enabled:
            return None
        model_id = self._ctx.config_repo.get(KEY_ACTIVE_MODEL)
        model = self._ctx.model_repo.get(model_id) if model_id else None
        if model is None or not self._still_a_choice(model, provider):
            # Resolution order (commands.md #20): explicit active model, then the
            # provider's own default / last-used model. `models add` sets the
            # provider default, so a fresh provider+model pair is immediately usable.
            model = self.default_model(provider)
        return ProviderSelection(provider=provider, model=model)

    # -- adapter-backed operations ---------------------------------------

    def model_alias(self, model_id: str | None) -> str | None:
        if model_id is None:
            return None
        model = self._ctx.model_repo.get(model_id)
        return model.alias if model is not None else None

    def default_model(self, record: ProviderRecord):
        """The model new work on this provider starts with, or None.

        One the provider stopped offering gives way without being forgotten:
        what the owner chose stays written, and counts again if it comes back."""
        for model_id in (record.default_model_id, record.last_used_model_id):
            candidate = self._ctx.model_repo.get(model_id) if model_id else None
            if candidate is not None and self._still_a_choice(candidate, record):
                return candidate
        return first_choice(self._ctx, record)

    def _still_a_choice(self, model, provider: ProviderRecord) -> bool:
        return model.provider_id == provider.id and selectable(self._ctx, model, provider)

    def credential_ref(self, record: ProviderRecord) -> str | None:
        credential = self._ctx.provider_repo.get_credential(record.id)
        return credential.secret_ref if credential else None

    def resolve_secret(self, record: ProviderRecord) -> str | None:
        # Never fabricate an empty-string credential for a transport that
        # authenticates itself: None is the honest answer.
        if record.auth_method == "external-cli":
            return None
        if record.auth_method == "oauth":
            from rinari.providers.auth import token_for

            return token_for(self, record)
        ref = self.credential_ref(record)
        if ref is None:
            return None
        return self._credentials.resolve(ref)

    def missing_key(self, record: ProviderRecord) -> bool:
        """An API-key provider with no key in this environment.

        Creating one always asks for its key, so this is a provider that came
        from your library: keys do not travel with it (E7c)."""
        return record.auth_method == "api-key" and self.credential_ref(record) is None

    def secret_for_call(self, record: ProviderRecord) -> str | None:
        """The secret for a request to the provider.

        A provider with no key here fails before anything goes out, saying so,
        instead of reaching the provider without its key and getting a bare 401."""
        if self.missing_key(record):
            raise missing_key_error(record)
        return self.resolve_secret(record)

    def set_oauth(self, ref, bundle, *, renewed=False):
        """Keep a sign-in. `renewed`: a new token of the one already in use, which
        says nothing new about the account, its models or its connection."""
        import json

        record = self.get(ref)
        if record.auth_method != "oauth":
            raise InvalidUsageError("Provider is not configured for subscription login.")
        with self._credential_lock():
            return self._set_auth_locked(
                record,
                json.dumps(bundle),
                None,
                self._now(),
                auth_method="oauth",
                renewed=renewed,
            )

    def test(self, ref: str) -> ProviderHealth:
        generation = self._ctx.catalog_repo.state(self.get(ref).id).generation
        record = self.get(ref)
        if self.missing_key(record):
            health = ProviderHealth(connected=False, detail=missing_key_error(record).message)
        else:
            adapter = adapter_for(record, self._client)
            health = adapter.health(self.resolve_secret(record), record.endpoint)
        with self._ctx.db.transaction():
            # Read again: writing back the one from before the question undid
            # whatever the owner changed while the provider was answering.
            current = self._ctx.provider_repo.get(record.id)
            if (
                current is not None
                and self._ctx.catalog_repo.state(record.id).generation == generation
            ):
                current.status_connected = health.connected
                current.status_checked_at = self._now()
                self._ctx.provider_repo.update(current)
        return health

    def discover(self) -> list[DiscoveryCandidate]:
        candidates: list[DiscoveryCandidate] = []
        for name, url, probe in (
            ("ollama", "http://127.0.0.1:11434", "/api/tags"),
            ("lmstudio", "http://127.0.0.1:1234", "/v1/models"),
        ):
            try:
                response = self._http().get(f"{url}{probe}", timeout=2.0)
                if response.status_code == 200:
                    candidates.append(
                        DiscoveryCandidate(
                            source="local-endpoint",
                            name=name,
                            detail=f"reachable at {url}",
                            provider_type="custom",
                            endpoint=f"{url}/v1",
                        )
                    )
            except httpx.HTTPError:
                continue
        for var, provider_type in (
            ("OPENAI_API_KEY", "openai"),
            ("ANTHROPIC_API_KEY", "anthropic"),
        ):
            if os.environ.get(var):
                candidates.append(
                    DiscoveryCandidate(
                        source="environment",
                        name=var,
                        detail="credential reference available in the environment",
                        provider_type=provider_type,
                    )
                )
        return candidates

    def _http(self) -> httpx.Client:
        if self._client is None:
            from rinari.net import client as net_client

            self._client = net_client(self._ctx.home, timeout=10.0)
        return self._client
