"""The pieces of the owner's library, kind by kind (plan «Entornos», sections 4 and 15).

Each kind reads what this environment has (a snapshot: key → fingerprint and
value) and writes what another environment sent. Nothing hooks the places
that write: the snapshot is compared with what was last synced (D24).

What a kind writes must read back with the same fingerprint, or the change
would bounce between environments. So a fingerprint leaves out what each
environment keeps as its own (a provider's alias, a memory's dates), and the
sync records the fingerprint read back after applying.

Kinds that are one value (the active soul, the intensity, ``RINARI.md``, the
preferences) always have their key, with ``None`` meaning «not set»: a
factory value is never written as one somebody chose (R17, M1, R30).

What is of the place never travels: skills of a project (they go with git),
memory of a chat, agent or team, providers and remote connectors that point
at the machine itself (``localhost``, ``127.0.0.0/8``, ``::1``), local
connectors (programs), the Claude Subscription provider (its binary is of the
machine) and every secret. Definitions carry references, never values: a
reference to an environment variable travels as it is.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import re
import shutil
import stat
import time
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar
from urllib.parse import urlsplit

from rinari.library.hashing import tree_files, tree_hash, value_hash

logger = logging.getLogger(__name__)

#: A skill bigger than this does not travel (D25): the library says so.
MAX_SKILL_BYTES = 20 * 1024 * 1024
#: A skill deleted from another environment waits here this long (D24 rule 4).
TRASH_DAYS = 30
TRASH_DIR = ".trash"
INCOMING_DIR = ".incoming"
#: A skill stepping aside while its new version takes its place.
_OLD_SUFFIX = ".old"
#: The origin the skills service gives a repo's own skill (`.rinari/skills`).
PROJECT_ORIGIN = "project"
#: Preferences that are the owner's everywhere (D28); the rest is of each place.
CONFIG_PREFERENCES = ("permissions.profile", "permissions.ask_new_destinations")
STORED_PREFERENCES = ("skills.auto_learn",)
#: Memory places that are the owner's (section 4); chat, agent and team stay.
SHARED_MEMORY_PLACES = ("general", "profile")
#: A project memory kept for a repo this environment does not have yet.
REPO_ROOT_PREFIX = "repo:"
_SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Unreadable(Exception):
    """A store could not be read whole: the kind is skipped in this pass."""


class SkipPiece(Exception):
    """This piece cannot be written here now; it is tried again later."""


@dataclass(slots=True)
class Piece:
    key: str
    hash: str
    value: Any = None
    label: str = ""
    size: int = 0
    too_big: bool = False


@dataclass(slots=True)
class LibraryEnv:
    services: Any
    describe: Callable[[], dict[str, Any]]

    @property
    def ctx(self) -> Any:
        return self.services.ctx

    @property
    def home(self) -> Path:
        return Path(self.services.ctx.home)

    def here(self) -> dict[str, str]:
        described = self.describe() or {}
        return {"id": str(described.get("id") or ""), "name": str(described.get("name") or "")}

    def now(self) -> str:
        from rinari.shared.clock import now_iso

        return now_iso(self.ctx.clock)


def is_loopback(url: str | None) -> bool:
    """Whether an address points at the machine itself: then it is of the place."""
    if not url:
        return False
    text = url.strip()
    host = urlsplit(text if "://" in text else f"//{text}").hostname
    if not host:
        return False
    host = host.strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def env_slug(name: str) -> str:
    """An environment's name as part of a name: lowercase, no spaces."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:32] or "env"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


class Kind:
    name: ClassVar[str] = ""
    #: Lower first: what others name (souls, providers) before what names them.
    order: ClassVar[int] = 50
    #: One value with a «not set» state.
    single: ClassVar[bool] = False
    #: Its content travels as a file (D25).
    file: ClassVar[bool] = False

    def __init__(self, env: LibraryEnv) -> None:
        self.env = env

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        """``(pieces, keys that could not be read)``. Raises Unreadable."""
        raise NotImplementedError

    def apply(
        self,
        key: str,
        value: Any,
        *,
        origin: dict[str, str] | None = None,
        path: Path | None = None,
        expected: str | None = None,
    ) -> None:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def refuses(self, key: str, value: Any) -> bool:
        """The hub refuses this incoming value outright (a forgotten memory)."""
        return False

    def begin(self) -> None:
        """Before a batch of writes: drop what was cached."""


# -- souls ----------------------------------------------------------------------


class SoulKind(Kind):
    name = "soul"
    order = 10

    def _dir(self) -> Path:
        return self.env.home / "souls"

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        import tomllib

        from rinari.shared.errors import InvalidUsageError
        from rinari.soul.store import validate_soul_id

        pieces: dict[str, Piece] = {}
        unknown: set[str] = set()
        base = self._dir()
        try:
            entries = sorted(base.iterdir()) if base.is_dir() else []
        except OSError as exc:
            raise Unreadable(str(exc)) from exc
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                validate_soul_id(entry.name)
            except InvalidUsageError:
                continue
            meta, identity = entry / "soul.toml", entry / "identity.md"
            if not meta.is_file() or not identity.is_file():
                continue
            try:
                value = {
                    "toml": meta.read_text(encoding="utf-8"),
                    "identity": identity.read_text(encoding="utf-8"),
                }
            except (OSError, UnicodeError):
                unknown.add(entry.name)
                continue
            label = entry.name
            with contextlib.suppress(Exception):
                label = str(tomllib.loads(value["toml"]).get("name") or entry.name)
            pieces[entry.name] = Piece(entry.name, value_hash(value), value, label)
        return pieces, unknown

    def apply(self, key, value, **_: Any) -> None:
        from rinari.soul.store import validate_identity, validate_soul_id

        validate_soul_id(key)
        if not isinstance(value, dict) or not all(
            isinstance(value.get(part), str) for part in ("toml", "identity")
        ):
            raise ValueError("a soul needs its soul.toml and identity.md")
        validate_identity(value["identity"])
        directory = self._dir() / key
        _write_text(directory / "soul.toml", value["toml"])
        _write_text(directory / "identity.md", value["identity"])

    def delete(self, key: str) -> None:
        from rinari.soul.store import validate_soul_id

        validate_soul_id(key)
        directory = self._dir() / key
        for part in ("identity.md", "soul.toml"):
            (directory / part).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            directory.rmdir()


class ActiveSoulKind(Kind):
    name = "active_soul"
    order = 40
    single = True
    KEY = "active_soul"

    def _store(self) -> Any:
        from rinari.soul.store import SoulStore

        return SoulStore(self.env.home)

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        value = self._store().active_id()
        return {self.KEY: Piece(self.KEY, value_hash(value), value, value or "")}, set()

    def apply(self, key, value, **_: Any) -> None:
        from rinari.shared.errors import NotFoundError

        store = self._store()
        if value is None:
            (self.env.home / "active_soul").unlink(missing_ok=True)
            return
        try:
            store.activate(str(value))
        except NotFoundError as exc:
            # Its soul has not arrived yet: tried again with the next sync.
            raise SkipPiece(f"soul {value!r} is not here yet") from exc


class IntensityKind(Kind):
    name = "soul_intensity"
    order = 40
    single = True
    KEY = "soul_intensity"

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        from rinari.soul.store import SoulStore

        store = SoulStore(self.env.home)
        value = (
            store.character_intensity()
            if (self.env.home / "soul_settings.toml").is_file()
            else None
        )
        return {self.KEY: Piece(self.KEY, value_hash(value), value, value or "")}, set()

    def apply(self, key, value, **_: Any) -> None:
        from rinari.soul.store import SoulStore

        if value is None:
            (self.env.home / "soul_settings.toml").unlink(missing_ok=True)
            return
        SoulStore(self.env.home).set_character_intensity(value)


class InstructionsKind(Kind):
    """``~/.rinari/RINARI.md``: the owner's instructions for every project."""

    name = "instructions"
    order = 40
    single = True
    KEY = "RINARI.md"

    def _path(self) -> Path:
        return self.env.home / "RINARI.md"

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        path = self._path()
        try:
            value = path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeError) as exc:
            raise Unreadable(str(exc)) from exc
        return {self.KEY: Piece(self.KEY, value_hash(value), value, "RINARI.md")}, set()

    def apply(self, key, value, **_: Any) -> None:
        if value is None:
            self._path().unlink(missing_ok=True)
            return
        if not isinstance(value, str):
            raise ValueError("RINARI.md is text")
        _write_text(self._path(), value)


class PreferenceKind(Kind):
    """The default permission profile, «ask new destinations» and «learn skills»."""

    name = "preference"
    order = 40
    single = True

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        from rinari.application.config.writer import read_user_data
        from rinari.shared.errors import ConfigurationError

        try:
            data = read_user_data(self.env.ctx.layout)
        except (OSError, ConfigurationError) as exc:
            raise Unreadable(str(exc)) from exc
        pieces: dict[str, Piece] = {}
        for key in CONFIG_PREFERENCES:
            value = _walk(data, key)
            pieces[key] = Piece(key, value_hash(value), value, key)
        for key in STORED_PREFERENCES:
            value = self.env.ctx.config_repo.get(key)
            pieces[key] = Piece(key, value_hash(value), value, key)
        return pieces, set()

    def apply(self, key, value, **_: Any) -> None:
        if key in STORED_PREFERENCES:
            self._apply_stored(key, value)
            return
        if key not in CONFIG_PREFERENCES:
            raise ValueError(f"not a shared preference: {key}")
        from rinari.application.config.loader import EffectiveConfig, load_effective_config
        from rinari.application.config.writer import (
            read_user_data,
            set_dotted,
            unset_dotted,
            write_user_data,
        )

        ctx = self.env.ctx
        data = read_user_data(ctx.layout)
        data = unset_dotted(data, key)[0] if value is None else set_dotted(data, key, value)
        write_user_data(ctx.layout, data)
        project = [layer for layer in ctx.config.layers if layer.name == "project"]
        ctx.config = EffectiveConfig([*load_effective_config(ctx.layout).layers, *project])

    def _apply_stored(self, key: str, value: Any) -> None:
        repo = self.env.ctx.config_repo
        if value is None:
            repo.delete(key)
            return
        if key == "skills.auto_learn":
            self.env.services.skills.set_auto_learn(str(value))
            return
        from rinari.storage.records import ConfigValue

        repo.set(ConfigValue(key=key, value=value, updated_at=self.env.now()))


def _walk(data: dict[str, Any], dotted: str) -> Any:
    cursor: Any = data
    for part in dotted.split("."):
        if not isinstance(cursor, dict) or part not in cursor:
            return None
        cursor = cursor[part]
    return cursor


# -- providers and remote connectors ---------------------------------------------


def _endpoint(value: str | None) -> str:
    return (value or "").strip().rstrip("/").lower()


def provider_key(record: Any) -> str:
    """The same provider in every environment (R31): type, endpoint and account.

    Without an account hint two accounts of the same type would look the same,
    so the provider is its own id, kept when it travels."""
    if record.account_hint:
        return f"acct:{record.type}|{_endpoint(record.endpoint)}|{record.account_hint}"
    return f"id:{record.id}"


#: The other library keys a provider answers to (K1): `{key: provider id}`.
KEY_PROVIDER_LIBRARY_KEYS = "library.provider_keys"


def joined_keys(ctx: Any) -> dict[str, str]:
    raw = ctx.config_repo.get_json(KEY_PROVIDER_LIBRARY_KEYS)
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def provider_keys(record: Any, joined: dict[str, str]) -> list[str]:
    """Every library key this provider answers to, its own first."""
    own = provider_key(record)
    return [own, *sorted(k for k, pid in joined.items() if pid == record.id and k != own)]


def find_provider(ctx: Any, key: str) -> Any:
    """The provider here that answers to a library key, if any."""
    target = joined_keys(ctx).get(key)
    if target:
        record = ctx.provider_repo.get(target)
        if record is not None:
            return record
    for record in ctx.provider_repo.list():
        if provider_key(record) == key:
            return record
    return None


def same_provider(record: Any, value: dict[str, Any]) -> bool:
    """K1: a provider two environments already had, under the same name.

    Same type, sign-in, endpoint and alias, and no account on either side (with
    one, the account is the key already). Each environment keeps its own key, so
    joining them moves no secret."""
    return (
        record.type == value.get("type")
        and (record.auth_method or "api-key") == (value.get("auth_method") or "api-key")
        and _endpoint(record.endpoint) == _endpoint(value.get("endpoint"))
        and not record.account_hint
        and not value.get("account_hint")
        and record.alias == str(value.get("alias") or "")
    )


class ProviderKind(Kind):
    name = "provider"
    order = 10
    #: Each environment names it its own way: not part of the fingerprint.
    LOCAL = ("alias",)

    def _shared(self, record: Any) -> bool:
        return record.auth_method != "external-cli" and not is_loopback(record.endpoint)

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        ctx = self.env.ctx
        self._fold_copies()
        joined = joined_keys(ctx)
        pieces: dict[str, Piece] = {}
        for record in ctx.provider_repo.list():
            if not self._shared(record):
                continue
            models = ctx.model_repo.list(record.id)
            default = next((m for m in models if m.id == record.default_model_id), None)
            credential = ctx.provider_repo.get_credential(record.id)
            env_ref = (
                credential.secret_ref[len("env://") :]
                if credential is not None and credential.secret_ref.startswith("env://")
                else None
            )
            value = {
                "alias": record.alias,
                "type": record.type,
                "auth_method": record.auth_method,
                "endpoint": record.endpoint,
                "account_hint": record.account_hint,
                "settings": dict(record.settings or {}),
                "enabled": bool(record.enabled),
                "models": sorted(
                    ({"model": m.provider_model_id, "alias": m.alias} for m in models),
                    key=lambda item: item["model"],
                ),
                "default_model": default.provider_model_id if default is not None else None,
                "credential_env": env_ref,
            }
            hashed = {k: v for k, v in value.items() if k not in self.LOCAL}
            hashed["models"] = [item["model"] for item in value["models"]]
            fingerprint = value_hash(hashed)
            # A joined provider answers to each key: none of them looks deleted.
            for key in provider_keys(record, joined):
                pieces[key] = Piece(key, fingerprint, value, record.alias)
        return pieces, set()

    def _find(self, key: str) -> Any:
        return find_provider(self.env.ctx, key)

    def _join(self, key: str, record: Any, now: str) -> None:
        joined = joined_keys(self.env.ctx)
        joined[key] = record.id
        self.env.ctx.config_repo.set_json(KEY_PROVIDER_LIBRARY_KEYS, joined, now)

    def _fold_copies(self) -> None:
        """K1: a copy made before 0.4.6 joins the provider it copied.

        A provider two environments already had arrived as a copy with the other
        environment's name as a suffix («opencode-go-saturno»), without its key.
        It folds into the one here: that one answers to the copy's library key,
        so nothing is deleted anywhere, and what pointed at the copy (its models,
        conversations, the active provider and the model roles) points at it."""
        ctx = self.env.ctx
        records = [r for r in ctx.provider_repo.list() if self._shared(r)]
        # The names of the environments this one synced with: a copy carries one.
        slugs = {
            env_slug(row["name"])
            for row in ctx.db.query("SELECT name FROM library_scopes WHERE name IS NOT NULL")
            if row["name"]
        }
        if not slugs or len(records) < 2:
            return
        for copy in records:
            if ctx.provider_repo.get_credential(copy.id) is not None or copy.account_hint:
                continue
            keeper = next(
                (
                    r
                    for r in records
                    if r.id != copy.id
                    and _suffixed(copy.alias, r.alias, slugs)
                    and same_provider(r, {**self._as_value(copy), "alias": r.alias})
                ),
                None,
            )
            if keeper is not None:
                self._fold(copy, keeper)

    @staticmethod
    def _as_value(record: Any) -> dict[str, Any]:
        return {
            "type": record.type,
            "auth_method": record.auth_method,
            "endpoint": record.endpoint,
            "account_hint": record.account_hint,
        }

    def _fold(self, copy: Any, keeper: Any) -> None:
        from rinari.application.provider_service import KEY_ACTIVE_MODEL, KEY_ACTIVE_PROVIDER
        from rinari.models.roles import KEY_AUXILIARY, KEY_FALLBACK
        from rinari.storage.records import ConfigValue

        ctx = self.env.ctx
        now = self.env.now()
        have = {m.provider_model_id: m for m in ctx.model_repo.list(keeper.id)}
        moved: dict[str, str] = {}
        with ctx.db.transaction():
            for model in ctx.model_repo.list(copy.id):
                same = have.get(model.provider_model_id)
                if same is not None:
                    moved[model.id] = same.id
                    continue
                alias = model.alias
                if ctx.model_repo.get_by_alias(keeper.id, alias) is not None:
                    alias = model.provider_model_id
                ctx.db.execute(
                    "UPDATE models SET provider_id = ?, alias = ?, updated_at = ? WHERE id = ?",
                    (keeper.id, alias, now, model.id),
                )
                have[model.provider_model_id] = model
            ctx.db.execute(
                "UPDATE sessions SET provider_id = ? WHERE provider_id = ?",
                (keeper.id, copy.id),
            )
            for table in ("session_resumes",):
                ctx.db.execute(
                    f"UPDATE {table} SET provider_id = ? WHERE provider_id = ?",
                    (keeper.id, copy.id),
                )
            for old, new in moved.items():
                ctx.db.execute("UPDATE sessions SET model_id = ? WHERE model_id = ?", (new, old))
                # Scheduled tasks and Agency agents name a model by its id too.
                for table in ("scheduled_tasks", "agency_agents"):
                    ctx.db.execute(f"UPDATE {table} SET model = ? WHERE model = ?", (new, old))
            for key in (KEY_ACTIVE_MODEL, KEY_FALLBACK, KEY_AUXILIARY):
                if ctx.config_repo.get(key) in moved:
                    value = moved[ctx.config_repo.get(key)]
                    ctx.config_repo.set(ConfigValue(key=key, value=value, updated_at=now))
            if ctx.config_repo.get(KEY_ACTIVE_PROVIDER) == copy.id:
                ctx.config_repo.set(
                    ConfigValue(key=KEY_ACTIVE_PROVIDER, value=keeper.id, updated_at=now)
                )
            joined = joined_keys(ctx)
            for key, pid in list(joined.items()):
                if pid == copy.id:
                    joined[key] = keeper.id
            joined[provider_key(copy)] = keeper.id
            ctx.config_repo.set_json(KEY_PROVIDER_LIBRARY_KEYS, joined, now)
            for old in moved:
                ctx.model_repo.delete(old)
            ctx.provider_repo.delete(copy.id)
        logger.info("library: %s folded into %s (K1)", copy.alias, keeper.alias)

    def _free_alias(self, wanted: str, origin: dict[str, str] | None) -> str:
        repo = self.env.ctx.provider_repo
        if repo.get_by_alias(wanted) is None:
            return wanted
        base = f"{wanted}-{env_slug((origin or {}).get('name', ''))}"
        candidate, number = base, 2
        while repo.get_by_alias(candidate) is not None:
            candidate, number = f"{base}-{number}", number + 1
        return candidate

    def apply(self, key, value, *, origin=None, **_: Any) -> None:
        from rinari.application.model_catalog import hidden_models
        from rinari.providers.registry import validate_provider_type
        from rinari.storage.records import ModelRecord, ProviderCredentialRef, ProviderRecord

        ctx = self.env.ctx
        if not isinstance(value, dict) or not value.get("type"):
            raise ValueError("a provider needs its type")
        settings = dict(value.get("settings") or {})
        if is_loopback(value.get("endpoint")) or value.get("auth_method") == "external-cli":
            return  # of the place where it was made
        validate_provider_type(value["type"], value.get("auth_method"), settings.get("protocol"))
        now = self.env.now()
        record = self._find(key)
        joining = False
        if record is None:
            # K1: the one here with the same name joins it instead of a copy.
            record = next(
                (
                    r
                    for r in ctx.provider_repo.list()
                    if self._shared(r) and same_provider(r, value)
                ),
                None,
            )
            joining = record is not None
        with ctx.db.transaction():
            if joining:
                self._join(key, record, now)
            if record is None:
                wanted_id = key[3:] if key.startswith("id:") else None
                record = ProviderRecord(
                    id=wanted_id
                    if wanted_id and ctx.provider_repo.get(wanted_id) is None
                    else ctx.ids.new("prov"),
                    alias=self._free_alias(str(value.get("alias") or value["type"]), origin),
                    type=value["type"],
                    auth_method=value.get("auth_method") or "api-key",
                    account_hint=value.get("account_hint"),
                    endpoint=value.get("endpoint"),
                    settings=settings,
                    default_model_id=None,
                    last_used_model_id=None,
                    status_connected=None,
                    status_checked_at=None,
                    created_at=now,
                    updated_at=now,
                    enabled=bool(value.get("enabled", True)),
                )
                ctx.provider_repo.insert(record)
            else:
                record.endpoint = value.get("endpoint")
                record.settings = settings
                # On or off stays as this environment has it (K1): only a
                # provider that arrives new takes it from where it was made.
                record.updated_at = now
                ctx.provider_repo.update(record)
            # Its models join the ones here: removing one here is not a reason
            # to lose it everywhere.
            have = {m.provider_model_id: m for m in ctx.model_repo.list(record.id)}
            hidden = hidden_models(ctx, record.id)  # Taken out here, it stays out.
            for item in value.get("models") or []:
                model_id = str(item.get("model") or "")
                if not model_id or model_id in have or model_id in hidden:
                    continue
                alias = str(item.get("alias") or model_id)
                if ctx.model_repo.get_by_alias(record.id, alias) is not None:
                    alias = model_id
                model = ModelRecord(
                    id=ctx.ids.new("mdl"),
                    alias=alias,
                    provider_id=record.id,
                    provider_model_id=model_id,
                    settings={},
                    capabilities=None,
                    availability="unknown",
                    created_at=now,
                    updated_at=now,
                )
                ctx.model_repo.insert(model)
                have[model_id] = model
            default = have.get(str(value.get("default_model") or ""))
            if default is not None and record.default_model_id is None:
                record.default_model_id = default.id
                ctx.provider_repo.update(record)
            env_ref = value.get("credential_env")
            if (
                isinstance(env_ref, str)
                and env_ref
                and ctx.provider_repo.get_credential(record.id) is None
            ):
                from rinari.application.credentials import validate_env_name

                validate_env_name(env_ref)
                ctx.provider_repo.set_credential(
                    ProviderCredentialRef(
                        provider_id=record.id,
                        secret_ref=f"env://{env_ref}",
                        method=record.auth_method,
                        updated_at=now,
                    )
                )

    def delete(self, key: str) -> None:
        record = self._find(key)
        if record is None:
            return
        providers = self.env.services.providers
        from rinari.application.provider_service import KEY_ACTIVE_PROVIDER

        switch_to = None
        if self.env.ctx.config_repo.get(KEY_ACTIVE_PROVIDER) == record.id:
            others = [p for p in providers.list(include_disabled=False) if p.id != record.id]
            switch_to = others[0].id if others else None
        # The key, if this environment had one, stays retained (section 6).
        providers.remove(record.id, switch_to=switch_to, keep_credentials=True)


def _suffixed(alias: str, base: str, slugs: set[str]) -> bool:
    """`alias` is `base` plus an environment's name, as a copy was named (R31)."""
    for slug in slugs:
        stem = f"{base}-{slug}"
        if alias == stem or re.fullmatch(re.escape(stem) + r"-\d+", alias):
            return True
    return False


def _strip_owned(value: Any) -> Any:
    """A connector's config without the secrets of this machine."""
    from rinari.mcp.config import is_owned_ref

    if isinstance(value, dict):
        return {k: _strip_owned(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_owned(v) for v in value]
    if isinstance(value, str) and is_owned_ref(value):
        return None
    return value


def _restore_owned(incoming: Any, local: Any) -> Any:
    """What arrived, with this machine's secrets where it has none."""
    from rinari.mcp.config import is_owned_ref

    if isinstance(incoming, dict) and isinstance(local, dict):
        return {k: _restore_owned(v, local.get(k)) for k, v in incoming.items()}
    if incoming is None and isinstance(local, str) and is_owned_ref(local):
        return local
    return incoming


class McpRemoteKind(Kind):
    """A remote connector (MCP over http), without its secrets."""

    name = "mcp_remote"
    order = 10

    @staticmethod
    def _shared(row: dict[str, Any]) -> bool:
        return (
            row.get("transport") == "http"
            and row.get("scope") == "global"
            and not (row.get("owner") or "")
            and not is_loopback(row.get("url"))
        )

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        from rinari.mcp.config import stored_config

        pieces: dict[str, Piece] = {}
        for row in self.env.ctx.mcp_server_repo.list("global"):
            if not self._shared(row):
                continue
            value = {"url": row.get("url") or "", "config": _strip_owned(stored_config(row))}
            pieces[row["name"]] = Piece(row["name"], value_hash(value), value, row["name"])
        return pieces, set()

    def apply(self, key, value, **_: Any) -> None:
        from rinari.mcp.config import stored_config

        if not isinstance(value, dict) or not isinstance(value.get("config"), dict):
            raise ValueError("a connector needs its config")
        if is_loopback(value.get("url")):
            return
        ctx = self.env.ctx
        existing = ctx.mcp_server_repo.find(key, "global")
        if existing is not None and not self._shared(existing):
            # A program or an agent's account with that name lives here.
            logger.info("library: connector %s is local here; the remote one is not added", key)
            return
        config = _restore_owned(
            value["config"], stored_config(existing) if existing is not None else {}
        )
        ctx.mcp_server_repo.add(
            existing["id"] if existing is not None else ctx.ids.new("mcp"),
            name=key,
            transport="http",
            url=str(value.get("url") or ""),
            scope="global",
            enabled=bool(existing.get("enabled", 1)) if existing is not None else True,
            config_json=json.dumps(config, sort_keys=True),
            created_at=self.env.now(),
        )
        restart = getattr(self.env.services.mcp, "_restart", None)
        if callable(restart):
            with contextlib.suppress(Exception):
                restart(key)

    def delete(self, key: str) -> None:
        row = self.env.ctx.mcp_server_repo.find(key, "global")
        if row is not None and self._shared(row):
            self.env.services.mcp.remove(key, "global")


# -- skills ------------------------------------------------------------------------


def _safe_member(name: str) -> PurePosixPath | None:
    """A member of a skill package inside its folder, or None."""
    if not name or name.endswith("/"):
        return None
    if "\\" in name or ":" in name or name.startswith("/"):
        raise ValueError(f"unsafe path in the package: {name!r}")
    path = PurePosixPath(name)
    if any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"unsafe path in the package: {name!r}")
    return path


class SkillKind(Kind):
    """A skill of the owner's (``~/.rinari/skills``): its whole folder."""

    name = "skill"
    order = 20
    file = True

    def __init__(self, env: LibraryEnv) -> None:
        super().__init__(env)
        # folder -> (what its files look like on disk, fingerprint, size): a
        # folder whose files did not change is not read again.
        self._cache: dict[str, tuple[str, str, int]] = {}

    def _fingerprint(self, folder: Path) -> tuple[str, int]:
        listing = hashlib.sha256()
        for relative, path in tree_files(folder):
            info = path.stat()
            listing.update(f"{relative}|{info.st_size}|{info.st_mtime_ns};".encode())
        signature = listing.hexdigest()
        cached = self._cache.get(str(folder))
        if cached is not None and cached[0] == signature:
            return cached[1], cached[2]
        fingerprint, size = tree_hash(folder)
        self._cache[str(folder)] = (signature, fingerprint, size)
        return fingerprint, size

    def _base(self) -> Path:
        return Path(self.env.services.skills.user_skills_dir())

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        base = self._base()
        pieces: dict[str, Piece] = {}
        unknown: set[str] = set()
        self._recover()
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name) if base.is_dir() else []
        except OSError as exc:
            raise Unreadable(str(exc)) from exc
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith(".") or entry.is_symlink():
                continue
            if not _SKILL_NAME.match(entry.name):
                continue
            try:
                fingerprint, size = self._fingerprint(entry)
            except OSError:
                unknown.add(entry.name)
                continue
            pieces[entry.name] = Piece(
                entry.name,
                fingerprint,
                None,
                entry.name,
                size=size,
                too_big=size > MAX_SKILL_BYTES,
            )
        return pieces, unknown

    def pack(self, key: str, target: Path) -> tuple[str, int]:
        """Write the skill as a zip; returns its fingerprint and size."""
        folder = self._base() / key
        if not _SKILL_NAME.match(key) or not folder.is_dir():
            raise FileNotFoundError(key)
        fingerprint, size = tree_hash(folder)
        if size > MAX_SKILL_BYTES:
            raise ValueError(f"skill {key} is too big to sync ({size} bytes)")
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for relative, path in tree_files(folder):
                package.write(path, relative)
        return fingerprint, size

    def _incoming(self) -> Path:
        folder = self._base() / INCOMING_DIR
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def unpack(self, path: Path, expected: str | None) -> Path:
        """The package in a folder apart, checked against its fingerprint."""
        work = self._incoming() / uuid.uuid4().hex
        work.mkdir()
        try:
            total = 0
            with zipfile.ZipFile(path) as package:
                for member in package.infolist():
                    relative = _safe_member(member.filename)
                    if relative is None:
                        continue
                    if stat.S_ISLNK(member.external_attr >> 16):
                        raise ValueError(f"a link in the package: {member.filename!r}")
                    total += member.file_size
                    if total > MAX_SKILL_BYTES:
                        raise ValueError("the skill package is too big")
                    target = work.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(member) as source, target.open("wb") as out:
                        shutil.copyfileobj(source, out)
            fingerprint, _size = tree_hash(work)
            if expected is not None and fingerprint != expected:
                raise ValueError("the skill package does not match its fingerprint")
            return work
        except Exception:
            shutil.rmtree(work, ignore_errors=True)
            raise

    def apply(self, key, value, *, path=None, expected=None, **_: Any) -> None:
        if not _SKILL_NAME.match(key):
            raise ValueError(f"not a skill name: {key!r}")
        if path is None:
            raise SkipPiece("the skill's package has not arrived")
        ready = self.unpack(Path(path), expected)
        self._swap(key, ready)

    def _swap(self, key: str, ready: Path) -> None:
        """Replace the skill with the unpacked folder at once.

        The old folder steps aside as ``<name>~<id>.old`` first: if the process
        is cut between the two moves, the next read puts it back (`_recover`)
        instead of taking the missing skill for a deletion."""
        target = self._base() / key
        old = None
        if target.exists():
            old = self._incoming() / f"{key}~{uuid.uuid4().hex}{_OLD_SUFFIX}"
            target.replace(old)
        try:
            ready.replace(target)
        except OSError:
            if old is not None:
                old.replace(target)
            raise
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)

    def _recover(self) -> None:
        """What a cut halfway left behind (the library's lock is held here).

        A skill that stepped aside and whose new folder never arrived goes back
        in its place; a folder half unpacked is thrown away."""
        incoming = self._base() / INCOMING_DIR
        if not incoming.is_dir():
            return
        for entry in sorted(incoming.iterdir(), key=lambda p: p.name):
            key = entry.name.partition("~")[0]
            target = self._base() / key
            if (
                entry.name.endswith(_OLD_SUFFIX)
                and _SKILL_NAME.match(key)
                and entry.is_dir()
                and not target.exists()
            ):
                try:
                    entry.replace(target)
                    logger.info("library: skill %s was put back after a cut halfway", key)
                    continue
                except OSError:
                    logger.exception("library: skill %s could not be put back", key)
                    continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    entry.unlink()

    def delete(self, key: str) -> None:
        """To the trash for 30 days: a deletion by mistake can be undone."""
        if not _SKILL_NAME.match(key):
            return
        folder = self._base() / key
        if folder.is_dir():
            trash = self._base() / TRASH_DIR
            trash.mkdir(parents=True, exist_ok=True)
            folder.replace(trash / f"{key}~{int(time.time())}")
        self.purge_trash()

    def purge_trash(self) -> None:
        trash = self._base() / TRASH_DIR
        if not trash.is_dir():
            return
        cutoff = time.time() - TRASH_DAYS * 24 * 3600
        for entry in trash.iterdir():
            stamp = entry.name.rpartition("~")[2]
            when = int(stamp) if stamp.isdigit() else entry.stat().st_mtime
            if when < cutoff:
                shutil.rmtree(entry, ignore_errors=True)

    def trash(self) -> list[dict[str, Any]]:
        folder = self._base() / TRASH_DIR
        if not folder.is_dir():
            return []
        items = []
        for entry in sorted(folder.iterdir(), key=lambda p: p.name):
            name, _, stamp = entry.name.rpartition("~")
            if not entry.is_dir() or not stamp.isdigit():
                continue
            items.append(
                {
                    "id": entry.name,
                    "name": name,
                    "deleted_at": int(stamp),
                    # Round 0.4.5: keeping the other version of a conflict sets this
                    # one aside under the same name, which is still installed.
                    "replaced": (self._base() / name).is_dir(),
                }
            )
        return items

    def restore(self, trash_id: str) -> str:
        """Back where it was; a version set aside comes back as a copy, off."""
        folder = self._base() / TRASH_DIR / trash_id
        name, _, stamp = trash_id.rpartition("~")
        if "/" in trash_id or "\\" in trash_id or not stamp.isdigit() or not folder.is_dir():
            raise FileNotFoundError(trash_id)
        target = self._base() / name
        if not target.exists():
            folder.replace(target)
            return name
        copy = self.free_name(f"{name}-previous")
        skill_md = folder / "SKILL.md"
        if skill_md.is_file():
            fields, body = _skill_fields(skill_md)
            _write_skill(skill_md, {**dict(fields), "name": copy}, body)
        folder.replace(self._base() / copy)
        self.env.ctx.skill_repo.upsert(copy, enabled=False, updated_at=self.env.now())
        return copy

    def free_name(self, wanted: str) -> str:
        base = self._base()
        candidate, number = wanted, 2
        while (base / candidate).exists():
            candidate, number = f"{wanted}-{number}", number + 1
        return candidate

    def conflict_copy(self, key: str, path: Path, expected: str | None, origin: dict) -> str:
        """The version that arrived, kept as ``<name>-<environment>`` and off (D27)."""
        name = self.free_name(f"{key}-{env_slug(origin.get('name', ''))}")
        ready = self.unpack(Path(path), expected)
        try:
            mark_copy(ready / "SKILL.md", name, key, origin.get("name", ""))
        except Exception:
            shutil.rmtree(ready, ignore_errors=True)
            raise
        self._swap(name, ready)
        self.env.ctx.skill_repo.upsert(name, enabled=False, updated_at=self.env.now())
        return name


CONFLICT_OF = "rinari-conflict-of"
CONFLICT_FROM = "rinari-conflict-from"


def _skill_fields(skill_md: Path) -> tuple[dict, str]:
    from rinari.skills.frontmatter import read_frontmatter

    return read_frontmatter(skill_md.read_text(encoding="utf-8"))


def _write_skill(skill_md: Path, fields: dict, body: str) -> None:
    import yaml

    block = yaml.safe_dump(fields, sort_keys=False, allow_unicode=True)
    skill_md.write_text(f"---\n{block}---\n\n{body}", encoding="utf-8")


def mark_copy(skill_md: Path, name: str, of: str, source: str) -> None:
    """Rename a conflict copy and say which skill it is a version of."""
    fields, body = _skill_fields(skill_md) if skill_md.is_file() else ({}, "")
    fields = dict(fields)
    fields["name"] = name
    metadata = (
        dict(fields.get("metadata") or {}) if isinstance(fields.get("metadata"), dict) else {}
    )
    metadata[CONFLICT_OF] = of
    metadata[CONFLICT_FROM] = source
    fields["metadata"] = metadata
    _write_skill(skill_md, fields, body)


def conflict_of(folder: Path) -> dict[str, str] | None:
    try:
        fields, _body = _skill_fields(folder / "SKILL.md")
    except (OSError, UnicodeError):
        return None
    metadata = fields.get("metadata") if isinstance(fields.get("metadata"), dict) else {}
    of = metadata.get(CONFLICT_OF)
    if not of:
        return None
    return {"of": str(of), "from": str(metadata.get(CONFLICT_FROM) or "")}


def unmark_copy(skill_md: Path, name: str) -> None:
    fields, body = _skill_fields(skill_md)
    fields = dict(fields)
    fields["name"] = name
    metadata = (
        dict(fields.get("metadata") or {}) if isinstance(fields.get("metadata"), dict) else {}
    )
    metadata.pop(CONFLICT_OF, None)
    metadata.pop(CONFLICT_FROM, None)
    if metadata:
        fields["metadata"] = metadata
    else:
        fields.pop("metadata", None)
    _write_skill(skill_md, fields, body)


class SkillStateKind(Kind):
    """A skill turned on or off, by name, apart from its folder (D28): for the
    owner's skills and for the ones Rinari brings. An environment without that
    skill keeps the switch without using it.

    The switch of a project's skill (``.rinari/skills`` of a repo) never
    travels: it belongs to that place, and by name it would mix with a skill
    of the same name in another repo or with one of the owner's."""

    name = "skill_state"
    order = 30

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        pieces: dict[str, Piece] = {}
        for row in self.env.ctx.skill_repo.list():
            if (row.get("status") or "active") != "active":
                continue
            if row.get("origin") == PROJECT_ORIGIN:
                continue
            value = bool(row.get("enabled", 1))
            pieces[row["name"]] = Piece(row["name"], value_hash(value), value, row["name"])
        return pieces, set()

    def apply(self, key, value, **_: Any) -> None:
        repo = self.env.ctx.skill_repo
        existing = repo.get(key)
        if (existing or {}).get("origin") == PROJECT_ORIGIN:
            # Here that name is a project's skill: its switch is this place's.
            return
        origin = (existing or {}).get("origin")
        if not origin:
            entry = next(
                (row for row in self.env.services.skills.library() if row["name"] == key), None
            )
            origin = (entry or {}).get("origin") or "installed"
        repo.upsert(key, origin=origin, enabled=bool(value), updated_at=self.env.now())

    def delete(self, key: str) -> None:
        repo = self.env.ctx.skill_repo
        existing = repo.get(key)
        if existing is not None and existing.get("origin") != PROJECT_ORIGIN:
            repo.upsert(key, enabled=True, updated_at=self.env.now())


# -- memory ------------------------------------------------------------------------


def _memory_text_key(*parts: str) -> str:
    from rinari.memory.service import _fold, _normalize_text

    *prefix, text = parts
    folded = _fold(_normalize_text(text))
    return hashlib.sha256("|".join([*prefix, folded]).encode("utf-8")).hexdigest()[:32]


def _confidence(value: Any) -> float:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return 1.0


class MemoryKind(Kind):
    """What Rinari remembers about the owner («Sobre ti», preferences, facts)."""

    name = "memory"
    order = 20

    def __init__(self, env: LibraryEnv) -> None:
        super().__init__(env)
        self._index: dict[str, dict] | None = None

    @property
    def _repo(self) -> Any:
        return self.env.services.memory.repo

    @staticmethod
    def key_of(row: dict) -> str:
        return _memory_text_key(
            row.get("place") or "general", row.get("place_ref") or "", row["text"]
        )

    def _rows(self) -> dict[str, dict]:
        rows: dict[str, dict] = {}
        for row in self._repo.user_live():
            if (row.get("place") or "general") not in SHARED_MEMORY_PLACES:
                continue
            rows.setdefault(self.key_of(row), row)
        return rows

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        pieces: dict[str, Piece] = {}
        for key, row in self._rows().items():
            value = {
                "place": row.get("place") or "general",
                "place_ref": row.get("place_ref"),
                "kind": row["kind"],
                "topic": row["topic"],
                "text": row["text"],
                "confidence": _confidence(row.get("confidence", 1.0)),
                "provenance": row.get("provenance") or "",
                "created_at": row.get("created_at"),
            }
            hashed = {k: value[k] for k in ("kind", "topic", "text", "confidence")}
            pieces[key] = Piece(key, value_hash(hashed), value, row["topic"])
        return pieces, set()

    def begin(self) -> None:
        self._index = None

    def _find(self, key: str) -> dict | None:
        if self._index is None:
            self._index = self._rows()
        return self._index.get(key)

    def refuses(self, key: str, value: Any) -> bool:
        from rinari.memory.service import _suppression_hashes

        if not isinstance(value, dict) or not isinstance(value.get("text"), str):
            return False
        _, text_hash = _suppression_hashes(str(value.get("topic") or ""), value["text"])
        return self._repo.suppression_exists(text_hash)

    def apply(self, key, value, **_: Any) -> None:
        if not isinstance(value, dict) or not value.get("text") or not value.get("topic"):
            raise ValueError("a memory needs its topic and text")
        if (value.get("place") or "general") not in SHARED_MEMORY_PLACES:
            return
        if self.refuses(key, value):
            return  # forgotten here: forgetting always wins
        now = self.env.now()
        fields = {
            "kind": value.get("kind") or "fact",
            "topic": value["topic"],
            "text": value["text"],
            "confidence": _confidence(value.get("confidence", 1.0)),
        }
        existing = self._find(key)
        if existing is not None:
            self._repo.user_update(existing["id"], fields, now)
            self._index = None
            return
        row = {
            **fields,
            "id": self.env.ctx.ids.new("mem-user"),
            "provenance": value.get("provenance") or "library",
            "created_at": value.get("created_at") or now,
            "updated_at": now,
            "place": value.get("place") or "general",
            "place_ref": value.get("place_ref"),
        }
        self._repo.user_insert(row)
        self._index = None

    def delete(self, key: str) -> None:
        existing = self._find(key)
        if existing is not None:
            self._repo.user_delete(existing["id"])
            self._index = None


class MemoryForgetKind(Kind):
    """What the owner told Rinari to forget: it stays forgotten everywhere."""

    name = "memory_forget"
    order = 30

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        pieces: dict[str, Piece] = {}
        rows = self.env.ctx.db.query(
            "SELECT topic_hash, text_hash FROM memory_suppressions ORDER BY text_hash"
        )
        for row in rows:
            value = {"topic_hash": row["topic_hash"], "text_hash": row["text_hash"]}
            pieces[row["text_hash"]] = Piece(row["text_hash"], value_hash(value), value, "")
        return pieces, set()

    def apply(self, key, value, **_: Any) -> None:
        from rinari.memory.service import _suppression_hashes

        if not isinstance(value, dict) or not all(
            isinstance(value.get(part), str) and len(value[part]) == 64
            for part in ("topic_hash", "text_hash")
        ):
            raise ValueError("a forgotten memory needs its two hashes")
        repo = self.env.services.memory.repo
        repo.suppression_insert(
            topic_hash=value["topic_hash"], text_hash=value["text_hash"], created_at=self.env.now()
        )
        for row in repo.user_live():
            if _suppression_hashes(row["topic"], row["text"])[1] == value["text_hash"]:
                repo.user_delete(row["id"])
        repo.ledger_advance()

    def delete(self, key: str) -> None:
        """Forgetting is never undone by a sync."""


class ProjectMemoryKind(Kind):
    """What Rinari learned of a repo, shared by its remote (R5)."""

    name = "project_memory"
    order = 20

    def __init__(self, env: LibraryEnv) -> None:
        super().__init__(env)
        self._index: dict[str, dict] | None = None
        self._repos: dict[str, str | None] = {}

    @property
    def _repo(self) -> Any:
        return self.env.services.memory.repo

    def repo_of(self, root: str) -> str | None:
        if root.startswith(REPO_ROOT_PREFIX):
            return root[len(REPO_ROOT_PREFIX) :] or None
        if root not in self._repos:
            self._repos[root] = root_repo_key(Path(root))
        return self._repos[root]

    def _rows(self) -> dict[str, dict]:
        rows: dict[str, dict] = {}
        for row in self._repo.project_all_live():
            repo = self.repo_of(row["project_root"])
            if repo is None:
                continue  # a project without a remote stays in its environment
            rows.setdefault(_memory_text_key(repo, row["text"]), {**row, "_repo": repo})
        return rows

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        self._repos = {}
        here = self.env.here()
        pieces: dict[str, Piece] = {}
        for key, row in self._rows().items():
            origin = _origin(row.get("origin_environment_json")) or here
            value = {
                "repo": row["_repo"],
                "kind": row["kind"],
                "topic": row["topic"],
                "text": row["text"],
                "confidence": _confidence(row.get("confidence", 1.0)),
                "provenance": row.get("provenance") or "",
                "created_at": row.get("created_at"),
                "origin": origin,
            }
            hashed = {k: value[k] for k in ("repo", "kind", "topic", "text", "confidence")}
            pieces[key] = Piece(key, value_hash(hashed), value, row["topic"])
        return pieces, set()

    def begin(self) -> None:
        self._index = None
        self._repos = {}

    def _find(self, key: str) -> dict | None:
        if self._index is None:
            self._index = self._rows()
        return self._index.get(key)

    def apply(self, key, value, *, origin=None, **_: Any) -> None:
        if not isinstance(value, dict) or not value.get("repo") or not value.get("text"):
            raise ValueError("a project memory needs its repo and text")
        now = self.env.now()
        fields = {
            "kind": value.get("kind") or "fact",
            "topic": value.get("topic") or "fact",
            "text": value["text"],
            "confidence": _confidence(value.get("confidence", 1.0)),
        }
        existing = self._find(key)
        if existing is not None:
            self._repo.project_update(existing["project_root"], existing["id"], fields, now)
            self._index = None
            return
        learned = value.get("origin") if isinstance(value.get("origin"), dict) else origin
        here = self.env.here()
        if isinstance(learned, dict) and learned.get("id") == here["id"]:
            learned = None
        root = self._root_for(str(value["repo"]))
        memory_id = self.env.ctx.ids.new("mem-project")
        self._repo.project_insert(
            {
                **fields,
                "id": memory_id,
                "project_root": root,
                "provenance": value.get("provenance") or "library",
                "created_at": value.get("created_at") or now,
                "updated_at": now,
            }
        )
        if learned:
            self.env.ctx.db.execute(
                "UPDATE project_memory SET origin_environment_json = ? WHERE id = ?",
                (
                    json.dumps(
                        {
                            "id": str(learned.get("id") or ""),
                            "name": str(learned.get("name") or ""),
                        },
                        ensure_ascii=False,
                    ),
                    memory_id,
                ),
            )
        self._index = None

    def _root_for(self, repo: str) -> str:
        for project in self.env.services.projects.list():
            root = str(project.canonical_root)
            if self.repo_of(root) == repo:
                return root
        return f"{REPO_ROOT_PREFIX}{repo}"

    def delete(self, key: str) -> None:
        existing = self._find(key)
        if existing is not None:
            self._repo.project_delete(existing["project_root"], existing["id"])
            self._index = None


def _origin(raw: Any) -> dict[str, str] | None:
    if not raw:
        return None
    with contextlib.suppress(TypeError, ValueError):
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("id"):
            return {"id": str(data["id"]), "name": str(data.get("name") or "")}
    return None


def root_repo_key(root: Path) -> str | None:
    """The remote ``origin`` of a project folder as a repo key (R5), or None:
    a fork has another remote, and a repo without ``origin`` stays here."""
    from rinari.engine_protocol.elsewhere import repo_key
    from rinari.engine_protocol.repo import _git, safe_remote

    if not root.is_dir():
        return None
    try:
        return repo_key(safe_remote(_git(root, "remote", "get-url", "origin")))
    except Exception:  # git missing or the folder gone: of its environment
        return None


def adopt_project_memory(db: Any, root: Path) -> int:
    """A project just added here takes the memory its repo already had (R5)."""
    key = root_repo_key(root)
    if key is None:
        return 0
    cursor = db.execute(
        "UPDATE project_memory SET project_root = ? WHERE project_root = ?",
        (str(root), f"{REPO_ROOT_PREFIX}{key}"),
    )
    return cursor.rowcount or 0


# -- profiles ------------------------------------------------------------------------


class ProfileKind(Kind):
    """A Rinari profile: its soul and the model of each agent.

    Models travel as the provider and the model's real name (R31), never as a
    local id: a model not here stays written as it came (``model_from``) and
    the agent uses the active one, without creating anything."""

    name = "profile"
    order = 50
    SLOTS = ("model", "fallback")

    def _store(self) -> Any:
        from rinari.profiles.bundles import ProfileBundleStore

        return ProfileBundleStore(self.env.home)

    def _ref_of(self, alias: str) -> dict[str, Any] | None:
        ctx = self.env.ctx
        try:
            model = self.env.services.models.resolve(alias)
        except Exception:
            return None
        provider = ctx.provider_repo.get(model.provider_id)
        if provider is None:
            return None
        return {
            "type": provider.type,
            "endpoint": provider.endpoint,
            "account_hint": provider.account_hint,
            "provider_id": provider.id,
            "model": model.provider_model_id,
        }

    def portable(self, agents: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for agent, entry in sorted(agents.items()):
            if not isinstance(entry, dict):
                continue
            item = {
                k: v
                for k, v in entry.items()
                if k not in self.SLOTS and not k.endswith("_from") and not k.endswith("_ref")
            }
            for slot in self.SLOTS:
                ref = None
                if isinstance(entry.get(slot), str) and entry[slot]:
                    ref = self._ref_of(entry[slot])
                elif isinstance(entry.get(f"{slot}_from"), dict):
                    ref = dict(entry[f"{slot}_from"])
                if ref:
                    item[f"{slot}_ref"] = ref
            out[agent] = item
        return out

    @staticmethod
    def _hashed(value: dict[str, Any]) -> dict[str, Any]:
        agents = {}
        for agent, entry in (value.get("agents") or {}).items():
            agents[agent] = {
                k: (
                    {kk: vv for kk, vv in v.items() if kk != "provider_id"}
                    if k.endswith("_ref")
                    else v
                )
                for k, v in entry.items()
            }
        return {**value, "agents": agents}

    def read(self) -> tuple[dict[str, Piece], set[str]]:
        import tomllib

        from rinari.shared.errors import InvalidUsageError

        store = self._store()
        folder = self.env.home / "profile_bundles"
        pieces: dict[str, Piece] = {}
        unknown: set[str] = set()
        try:
            paths = sorted(folder.glob("*.toml")) if folder.is_dir() else []
        except OSError as exc:
            raise Unreadable(str(exc)) from exc
        for path in paths:
            try:
                bundle = store._read(path)
            except (OSError, UnicodeError, tomllib.TOMLDecodeError, InvalidUsageError):
                unknown.add(path.stem)
                continue
            value = {
                "name": bundle.name,
                "description": bundle.description,
                "soul_id": bundle.soul_id,
                "agents": self.portable(bundle.agents),
            }
            pieces[bundle.id] = Piece(
                bundle.id, value_hash(self._hashed(value)), value, bundle.name
            )
        return pieces, unknown

    def _resolve(self, ref: dict[str, Any]) -> str | None:
        """The model here that is that one: same provider by id, or by type,
        endpoint and account (R31), and the same real model name."""
        ctx = self.env.ctx
        wanted = str(ref.get("model") or "")
        if not wanted:
            return None
        candidates = []
        provider = (
            ctx.provider_repo.get(str(ref.get("provider_id") or ""))
            if ref.get("provider_id")
            else None
        )
        if provider is not None and provider.type == ref.get("type"):
            candidates.append(provider)
        hint = ref.get("account_hint")
        if hint:
            endpoint = (ref.get("endpoint") or "").strip().rstrip("/").lower()
            for record in ctx.provider_repo.list():
                if (
                    record.type == ref.get("type")
                    and (record.endpoint or "").strip().rstrip("/").lower() == endpoint
                    and record.account_hint == hint
                ):
                    candidates.append(record)
        for record in candidates:
            model = ctx.model_repo.get_by_provider_model_id(record.id, wanted)
            if model is not None:
                return model.alias
        return None

    def apply(self, key, value, **_: Any) -> None:
        from rinari.profiles.bundles import PROFILE_ID_RE, ProfileBundle, _validate_bundle

        if not PROFILE_ID_RE.match(key or "") or not isinstance(value, dict):
            raise ValueError(f"not a profile: {key!r}")
        name = str(value.get("name") or key)
        description = str(value.get("description") or "")
        _validate_bundle(key, name, description)
        agents: dict[str, dict[str, Any]] = {}
        for agent, entry in (value.get("agents") or {}).items():
            if not isinstance(entry, dict):
                continue
            local = {k: v for k, v in entry.items() if not k.endswith("_ref")}
            for slot in self.SLOTS:
                ref = entry.get(f"{slot}_ref")
                if not isinstance(ref, dict):
                    continue
                alias = self._resolve(ref)
                if alias is not None:
                    local[slot] = alias
                else:
                    local[f"{slot}_from"] = {k: v for k, v in ref.items() if v is not None}
            agents[str(agent)] = local
        soul_id = value.get("soul_id")
        self._store()._write(
            ProfileBundle(
                id=key,
                name=name,
                description=description,
                soul_id=str(soul_id) if soul_id else None,
                agents=agents,
            )
        )

    def delete(self, key: str) -> None:
        from rinari.profiles.bundles import DEFAULT_PROFILE_ID

        store = self._store()
        if key == DEFAULT_PROFILE_ID:
            store._path(key).unlink(missing_ok=True)  # back to the built-in one
            return
        with contextlib.suppress(Exception):
            store.remove(key)


KINDS: tuple[type[Kind], ...] = (
    SoulKind,
    ProviderKind,
    McpRemoteKind,
    SkillKind,
    MemoryKind,
    ProjectMemoryKind,
    SkillStateKind,
    MemoryForgetKind,
    ActiveSoulKind,
    IntensityKind,
    InstructionsKind,
    PreferenceKind,
    ProfileKind,
)


__all__ = [
    "KINDS",
    "MAX_SKILL_BYTES",
    "REPO_ROOT_PREFIX",
    "Kind",
    "LibraryEnv",
    "Piece",
    "SkipPiece",
    "Unreadable",
    "adopt_project_memory",
    "conflict_of",
    "env_slug",
    "is_loopback",
    "provider_key",
    "unmark_copy",
]
