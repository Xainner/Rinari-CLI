"""Continue a conversation in another environment (plan «Entornos», E6b).

The owner started something long on the PC and leaves: the conversation goes
on in the server, with the one before as its history (section 8). The Engines
never talk to each other; the desktop app moves the package:

1. ``session.export`` with ``check`` says beforehand what travels and what does
   not (D21): the messages with their origin, the compacted summary, the
   checklist, the mode and the permission profile travel; grants, children and
   scheduled tasks stay. A running turn, an active goal, the project's repo and
   the model are said too. Without ``check`` it writes the package, a zip kept
   as the artifact ``exports/<export_id>.zip`` of the conversation, so a
   remote client takes it by the same way as any file.
2. ``session.import.check`` in the other environment says whether it has the
   project (same remote ``origin``, R5; same commit or another) and the model
   (same provider type, endpoint and account, R31), without creating anything.
3. ``session.import`` makes the conversation from the package. It gets its own
   ids (going back to where it came from must not collide with what is still
   there); the compacted summary keeps covering the same messages and the
   files keep belonging to it. The project stays when the repo is here, even
   at another commit; without the repo it goes on as a chat.
4. ``session.continued`` marks the one that stays: «siguió en …», and its goal
   pauses so both sides do not work on the same thing.

Retrying is safe at every step. A package carries a key made of where it comes
from, the conversation and its last message: the same state imported again,
from this package or from a new export after the app fell over, gives the
conversation already made (``session_imports``), so repeating the whole thing
only finishes the step that was missing. New messages make another key: that is
another «go on elsewhere». Packages do not pile up: the one that stays drops
its package when ``session.continued`` confirms, any package older than a day
goes at the next export, and ``discard`` lets the importer remove the copy it
was handed once it is in.

Presencia moves the same way (R24, D22): the app imports her conversation,
``presence.adopt`` makes it the Presencia there and only then
``presence.release`` lets her go here. The one that stops being Presencia, on
either side, becomes an ordinary chat (R29, M2).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rinari import presence
from rinari.context.compact_state import remap_compact_state
from rinari.engine_protocol import presence_travel
from rinari.engine_protocol.errors import INVALID_PARAMS, TURN_RUNNING, EngineProtocolError
from rinari.engine_protocol.snapshots import session_to_dict
from rinari.policy.engine import normalize_profile
from rinari.runtime.durable_history import whole_conversation
from rinari.runtime.turn_ends import EVENT_SESSION_IMPORTED, as_told, to_tell
from rinari.shared.clock import iso_utc, now_iso
from rinari.shared.copies import work_tree
from rinari.shared.errors import NotFoundError
from rinari.storage.records import SessionEventRecord, SessionMessageRecord

logger = logging.getLogger(__name__)

FORMAT = "rinari.session"
VERSION = 2
#: The artifact namespace of the packages; never part of a package itself.
EXPORT_NAMESPACE = "exports"
#: Goal states that keep working on their own: they pause when it goes on elsewhere.
WORKING_GOALS = ("pursuing", "waiting_limits")
#: A package nobody confirmed is dropped after this long.
STALE_EXPORT_S = 24 * 60 * 60
#: `sessions.lineage_kind` of an errand conversation (E6a): tied to the pair that asked.
_ERRAND = "errand"
#: The checklist states a conversation that is not running can be in.
_CHECKLIST_AT_REST = {"active": "open"}
_PREVIOUS = {"es": "Rinari (anterior)", "en": "Rinari (previous)"}


def repo_key(url: str | None) -> str | None:
    """A remote as the same repository wherever it is cloned: host and path."""
    if not url:
        return None
    text = url.strip()
    scp = re.match(r"^[\w.-]+@([^:/]+):(.+)$", text)
    if scp:
        host, path = scp.group(1), scp.group(2)
    else:
        text = re.sub(r"^[a-z+]+://", "", text, flags=re.IGNORECASE)
        text = text.split("@", 1)[-1]
        host, _, path = text.partition("/")
        host = host.split(":", 1)[0]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{host.lower()}/{path.lower()}" if host and path else None


def _same_endpoint(left: str | None, right: str | None) -> bool:
    return (left or "").strip().rstrip("/").lower() == (right or "").strip().rstrip("/").lower()


class Elsewhere:
    """``session.export`` / ``.import`` / ``.import.check`` / ``.continued`` and
    ``presence.adopt`` / ``.release``."""

    def __init__(
        self,
        services: Any,
        turns: Any,
        environment: Callable[[], dict[str, Any]],
        create_session: Callable[[dict[str, Any]], dict[str, Any]],
        presence_view: Callable[[], dict[str, Any]],
    ) -> None:
        self._services = services
        self._turns = turns
        self._environment = environment
        self._create_session = create_session
        self._presence_view = presence_view

    @property
    def _ctx(self) -> Any:
        return self._services.ctx

    def _store(self) -> Any:
        from rinari.artifacts.store import ArtifactStore

        return ArtifactStore(self._ctx)

    def _memory(self) -> Any:
        return getattr(self._services, "memory", None)

    def _here(self) -> dict[str, str]:
        described = self._environment() or {}
        return {"id": str(described.get("id") or ""), "name": str(described.get("name") or "")}

    # -- export ------------------------------------------------------------

    def export(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._services.sessions.show(_need_str(params, "session_id"))
        check_only = params.get("check", False)
        if not isinstance(check_only, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'check' must be a boolean.")
        check = self._check(record)
        if check_only:
            return {"check": check}
        if check["blocked"]:
            raise EngineProtocolError(
                "CONFLICT",
                "This conversation cannot continue in another environment: " + check["blocked"],
                details={"session_id": record.id, "reason": check["blocked"]},
            )
        if check["turn_running"]:
            raise EngineProtocolError(
                TURN_RUNNING,
                f"Session {record.id} has a running turn; let it end or stop it first.",
                details={"session_id": record.id},
            )
        export_id = self._ctx.ids.new("exp")
        store = self._store()
        with tempfile.TemporaryDirectory(prefix="rinari-export-") as work:
            target = Path(work) / f"{export_id}.zip"
            self._write_package(record, export_id, check, target)
            saved = store.create_from_file(
                record.id,
                EXPORT_NAMESPACE,
                f"{export_id}.zip",
                target,
                content_type="application/zip",
                summary="Package to continue this conversation in another environment",
                provenance="session.export",
            )
        # One package per conversation is enough: an earlier one is never needed again.
        for old in self._exports(record.id):
            if old.name != saved.name:
                store.remove(old.uri())
        self._drop_stale_exports(keep=saved.uri())
        path = store._storage_path(saved.storage_path)
        return {
            "check": check,
            "package": {
                "export_id": export_id,
                "uri": saved.uri(),
                "path": str(path),
                "size": saved.byte_count,
                "sha256": saved.sha256,
            },
        }

    def _drop_stale_exports(self, keep: str) -> None:
        """Packages of any conversation that nobody confirmed within a day."""
        cutoff = iso_utc(self._ctx.clock.now() - STALE_EXPORT_S)
        rows = self._ctx.db.query(
            "SELECT session_ref, namespace, name FROM artifacts "
            "WHERE namespace = ? AND created_at < ?",
            (EXPORT_NAMESPACE, cutoff),
        )
        store = self._store()
        for row in rows:
            uri = f"artifact://{row['session_ref']}/{row['namespace']}/{row['name']}"
            if uri != keep:
                with contextlib.suppress(Exception):
                    store.remove(uri)

    def _exports(self, session_id: str) -> list[Any]:
        return [
            artifact
            for artifact in self._store().list(session_id=session_id, limit=10_000)
            if artifact.namespace == EXPORT_NAMESPACE
        ]

    def _check(self, record: Any) -> dict[str, Any]:
        ctx = self._ctx
        messages, _ = whole_conversation(ctx, record)
        files = [a for a in self._store().list(session_id=record.id, limit=10_000)]
        files = [a for a in files if a.namespace != EXPORT_NAMESPACE]
        checklist = self._services_checklist().get(record.id)
        goal = self._goal(record.id)
        grants = ctx.db.query_one(
            "SELECT COUNT(*) AS n FROM session_approval_grants WHERE session_id = ?",
            (record.id,),
        )
        children = ctx.db.query_one(
            "SELECT COUNT(*) AS n FROM session_children WHERE parent_session_id = ?",
            (record.id,),
        )
        schedules = ctx.db.query_one(
            "SELECT COUNT(*) AS n FROM scheduled_tasks WHERE session_id = ?", (record.id,)
        )
        stays = {
            "grants": int(grants["n"]) if grants else 0,
            "children": int(children["n"]) if children else 0,
            "schedules": int(schedules["n"]) if schedules else 0,
        }
        blocked = ""
        if getattr(record, "agent_id", None):
            blocked = "a Rinari Agency conversation stays in its office"
        elif getattr(record, "lineage_kind", None) == _ERRAND:
            blocked = "an errand conversation stays tied to the one that asked for it"
        else:
            control = ctx.memory_repo.control(record.id)
            if (control is not None and control.get("mode") != "auto") or (
                ctx.memory_repo.suppressed_message_ids(record.id)
            ):
                blocked = "the owner took a memory privacy action on it"
        files_bytes = sum(int(a.byte_count or 0) for a in files)
        return {
            "session_id": record.id,
            "title": record.title,
            # What the package weighs at most (messages as written plus the files),
            # so a remote side can be told before an upload it would refuse.
            "package_bytes": files_bytes
            + sum(len(json.dumps(_message_out(m), ensure_ascii=False).encode()) for m in messages),
            "presence": presence.is_presence(record),
            "turn_running": self._turns.has_active_turn(record.id),
            "blocked": blocked,
            "travels": {
                "messages": len(messages),
                "files": len(files),
                "bytes": files_bytes,
                "compacted": bool(record.compact_state),
                "checklist": checklist is not None and checklist.state != "cleared",
                "mode": record.mode,
                "permission_profile": normalize_profile(record.permission_profile).value,
                # Her orders, inbox, «Hice sola», replies, diary and the memory
                # (living on the server, piece 5).
                "presence": (
                    presence_travel.counts(presence_travel.collect(ctx, self._memory()))
                    if presence.is_presence(record)
                    else None
                ),
            },
            "stays": stays,
            "goal": (
                {"objective": goal.objective, "state": goal.state}
                if goal is not None and goal.state in WORKING_GOALS
                else None
            ),
            "project": self._project_of(record),
            "model": self._model_of(record),
        }

    def _services_checklist(self) -> Any:
        from rinari.checklist.service import ChecklistService

        service = getattr(self._services, "checklist", None)
        return service if service is not None else ChecklistService(self._ctx)

    def _goal(self, session_id: str) -> Any:
        service = getattr(self._services, "goals", None)
        if service is None:
            return None
        try:
            return service.get(session_id)
        except Exception:
            return None

    def _project_of(self, record: Any) -> dict[str, Any] | None:
        if record.kind != "PROJECT" or not record.project_root_snapshot:
            return None
        from rinari.engine_protocol.repo import local_status
        from rinari.projects.git import git_state

        root = Path(record.project_root_snapshot)
        # What travels or stays is of the tree it works in: a child's own copy.
        status = local_status(work_tree(root, record.current_cwd) or root)
        state = git_state(Path(status["root"])) if status.get("available") else None
        return {
            "root": str(root),
            "name": root.name,
            "remote": status.get("remote_url"),
            "commit": state.head if state is not None and state.available else None,
            "branch": status.get("branch"),
            "dirty": bool(status.get("dirty")),
        }

    def _model_of(self, record: Any) -> dict[str, Any] | None:
        ctx = self._ctx
        provider = ctx.provider_repo.get(record.provider_id) if record.provider_id else None
        model = ctx.model_repo.get(record.model_id) if record.model_id else None
        if provider is None:
            return None
        from rinari.library.kinds import provider_key

        return {
            "type": provider.type,
            "endpoint": provider.endpoint,
            "account_hint": provider.account_hint,
            "auth_method": provider.auth_method,
            # G-3: the same provider in the shared library, account or not.
            "library_key": provider_key(provider),
            "provider": provider.alias,
            "model": model.provider_model_id if model is not None else None,
            "label": model.alias if model is not None else None,
        }

    def _write_package(
        self, record: Any, export_id: str, check: dict[str, Any], target: Path
    ) -> None:
        ctx = self._ctx
        store = self._store()
        files = [
            a
            for a in store.list(session_id=record.id, limit=10_000)
            if a.namespace != EXPORT_NAMESPACE
        ]
        checklist = self._services_checklist().get(record.id)
        messages, compact_state = whole_conversation(ctx, record)
        here = self._here()
        package = {
            "format": FORMAT,
            "version": VERSION,
            "export_id": export_id,
            "key": continue_key(here["id"], record.id, messages[-1].id if messages else None),
            "exported_at": now_iso(ctx.clock),
            "from": {"environment": here, "session_id": record.id},
            "session": {
                "kind": record.kind,
                "title": record.title,
                "mode": record.mode,
                # By the name it has now: the other one ignores a name it does not
                # know, and the conversation would go on there with more than it had.
                "permission_profile": normalize_profile(record.permission_profile).value,
                # G-2: it goes on in the same profile there, when that one exists.
                "rinari_profile_id": record.rinari_profile_id,
                "compact_state": compact_state,
                "active_skills": [list(pair) for pair in (record.active_skills or ())],
                "git_branch": record.git_branch,
                "soul_id": record.soul_id,
                "created_at": record.created_at,
                "presence": presence.is_presence(record),
                "ends": to_tell(ctx, record, messages),
            },
            "model": check["model"],
            "project": check["project"],
            "checklist": (
                {
                    "state": checklist.state,
                    "items": [dict(item) for item in checklist.items],
                    "explanation": checklist.explanation,
                }
                if checklist is not None and checklist.state != "cleared"
                else None
            ),
            "files": [
                {
                    "namespace": a.namespace,
                    "name": a.name,
                    "content_type": a.content_type,
                    "sha256": a.sha256,
                    "byte_count": a.byte_count,
                    "summary": a.summary,
                    "provenance": a.provenance,
                    "retention": a.retention,
                    "path": f"files/{a.namespace}/{a.name}",
                }
                for a in files
            ],
        }
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as package_zip:
            package_zip.writestr("package.json", json.dumps(package, ensure_ascii=False))
            with package_zip.open("messages.jsonl", "w") as out:
                for message in messages:
                    out.write(
                        (json.dumps(_message_out(message), ensure_ascii=False) + "\n").encode(
                            "utf-8"
                        )
                    )
            for artifact in files:
                source = store._storage_path(artifact.storage_path)
                if source.is_file():
                    package_zip.write(source, f"files/{artifact.namespace}/{artifact.name}")
            if presence.is_presence(record):
                package_zip.writestr(
                    presence_travel.STATE_FILE,
                    json.dumps(presence_travel.collect(ctx, self._memory()), ensure_ascii=False),
                )

    # -- import ------------------------------------------------------------

    def import_check(self, params: dict[str, Any]) -> dict[str, Any]:
        project = params.get("project")
        model = params.get("model")
        if project is not None and not isinstance(project, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'project' must be an object.")
        if model is not None and not isinstance(model, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'model' must be an object.")
        return {"project": self._find_project(project), "model": self._find_model(model)}

    def _find_project(self, wanted: dict[str, Any] | None) -> dict[str, Any] | None:
        """The project of this environment with the same remote, and whether it
        is at the same commit. None when the conversation had no project."""
        if not wanted:
            return None
        from rinari.engine_protocol.repo import local_status
        from rinari.projects.git import git_state

        key = repo_key(wanted.get("remote"))
        found: dict[str, Any] = {"found": False, "same_commit": False, "root": None}
        if key is None:
            return found
        for project in self._services.projects.list():
            root = Path(project.canonical_root)
            status = local_status(root)
            if repo_key(status.get("remote_url")) != key:
                continue
            state = git_state(Path(status["root"]))
            same = bool(state.available and state.head and state.head == wanted.get("commit"))
            candidate = {
                "found": True,
                "same_commit": same,
                "root": str(root),
                "project_id": project.id,
                "commit": state.head if state.available else None,
            }
            if same:
                return candidate
            if not found["found"]:
                found = candidate
        return found

    def _same_providers(self, wanted: dict[str, Any]) -> list[Any]:
        """The providers here that are the one the conversation used, best first.

        The library's key says it for sure (an account, or the provider the
        library brought or joined, K1). Without it, an older package: the same
        account, then the same type, endpoint and name, then the only one of that
        type at that endpoint (G-3)."""
        from rinari.library.kinds import find_provider

        enabled = self._services.providers.list(include_disabled=False)
        by_id = {provider.id: provider for provider in enabled}
        found: list[Any] = []

        def add(provider: Any) -> None:
            if provider is not None and provider.id in by_id and provider not in found:
                found.append(by_id[provider.id])

        if wanted.get("library_key"):
            add(find_provider(self._ctx, str(wanted["library_key"])))
        same_place = [
            provider
            for provider in enabled
            if provider.type == wanted.get("type")
            and _same_endpoint(provider.endpoint, wanted.get("endpoint"))
        ]
        if wanted.get("account_hint"):
            for provider in same_place:
                if provider.account_hint == wanted.get("account_hint"):
                    add(provider)
            return found
        for provider in same_place:
            if not provider.account_hint and provider.alias == wanted.get("provider"):
                add(provider)
        unnamed = [provider for provider in same_place if not provider.account_hint]
        if len(unnamed) == 1:
            add(unnamed[0])
        return found

    def _find_model(self, wanted: dict[str, Any] | None) -> dict[str, Any]:
        """The same provider and model here (R31), or the active one and why not."""
        ctx = self._ctx
        if wanted and wanted.get("model"):
            for provider in self._same_providers(wanted):
                model = ctx.model_repo.get_by_provider_model_id(provider.id, str(wanted["model"]))
                if model is not None:
                    return {
                        "kept": True,
                        # Only the same account may take the provider's own state.
                        "same_account": bool(
                            wanted.get("account_hint")
                            and provider.account_hint == wanted.get("account_hint")
                        ),
                        "provider_id": provider.id,
                        "model_id": model.id,
                        "provider": provider.alias,
                        "model": model.provider_model_id,
                    }
        reason = "no_model" if not wanted else "not_here"
        current = None
        with contextlib.suppress(Exception):
            current = self._services.providers.current()
        return {
            "kept": False,
            "reason": reason,
            "provider": getattr(getattr(current, "provider", None), "alias", None),
            "model": getattr(getattr(current, "model", None), "provider_model_id", None),
        }

    def import_(self, params: dict[str, Any]) -> dict[str, Any]:
        path = Path(_need_str(params, "path"))
        discard = params.get("discard", False)
        if not isinstance(discard, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'discard' must be a boolean.")
        if not path.is_file():
            raise EngineProtocolError(INVALID_PARAMS, f"No package at {path}")
        try:
            package_zip = zipfile.ZipFile(path)
        except zipfile.BadZipFile as exc:
            raise EngineProtocolError(INVALID_PARAMS, "Not a conversation package.") from exc
        with package_zip:
            package = _read_package(package_zip)
            key = _package_key(package)
            already = self._imported(key)
            if already is not None:
                # Brought again to be her here (a recovery from the same copy):
                # what arrived with her is kept aside again until she is adopted.
                if already.id != presence.session_id(self._ctx):
                    self._keep_presence_state(package_zip, package, already.id)
                result = {
                    "session": session_to_dict(already),
                    "created": False,
                    "model": self._find_model(package.get("model")),
                    "project": self._find_project(package.get("project")),
                }
            else:
                result = self._import(package_zip, package)
        if discard:
            # The caller's copy of the package, now inside: it is not kept twice.
            with contextlib.suppress(OSError):
                path.unlink()
        return result

    def _imported(self, key: str) -> Any:
        row = self._ctx.db.query_one(
            "SELECT session_id FROM session_imports WHERE import_key = ?", (key,)
        )
        if row is None:
            return None
        try:
            return self._services.sessions.show(row["session_id"])
        except NotFoundError:
            # The owner deleted what it made: importing again makes it again.
            self._ctx.db.execute("DELETE FROM session_imports WHERE import_key = ?", (key,))
            return None

    def _import(self, package_zip: zipfile.ZipFile, package: dict[str, Any]) -> dict[str, Any]:
        data = package.get("session") or {}
        source = package.get("from") or {}
        old_id = str(source.get("session_id") or "")
        project = self._find_project(package.get("project"))
        model = self._find_model(package.get("model"))
        # The repo is here: it goes on in that project even at another commit (the
        # owner wants to work in that repo; the check said so). No repo: a chat.
        in_project = bool(project and project.get("found"))
        chat: dict[str, Any] = {"chat": True, "title": data.get("title") or None}
        profile = data.get("rinari_profile_id")
        # G-2: it was born in the server's active profile and the app, filtering by
        # its own, never showed it. The library brings the profiles along.
        if isinstance(profile, str) and self._services.rinari_profiles.store.exists(profile):
            chat["rinari_profile_id"] = profile
        created = self._create_session(
            {"project_id": project["project_id"]} if in_project else chat
        )["session"]["id"]
        try:
            self._fill(package_zip, package, created, old_id, model, project)
        except Exception:
            # Half a conversation is worse than none: the next try starts clean.
            with contextlib.suppress(Exception):
                for artifact in self._store().list(session_id=created, limit=10_000):
                    self._store().remove(artifact.uri())
                self._services.sessions.delete(created)
            raise
        self._keep_presence_state(package_zip, package, created)
        record = self._services.sessions.show(created)
        return {
            "session": session_to_dict(record),
            "created": True,
            "model": model,
            "project": project,
        }

    def _keep_presence_state(
        self, package_zip: zipfile.ZipFile, package: dict[str, Any], session_id: str
    ) -> None:
        """Her state, when the package is Presencia's: it waits for ``presence.adopt``."""
        if not (package.get("session") or {}).get("presence"):
            return
        if presence_travel.STATE_FILE not in package_zip.namelist():
            return
        state = presence_travel.read_state(package_zip.read(presence_travel.STATE_FILE))
        if state is None:
            return
        old_id = str((package.get("from") or {}).get("session_id") or "")
        presence_travel.keep_arriving(self._ctx, session_id, {**state, "from_session_id": old_id})

    def _fill(
        self,
        package_zip: zipfile.ZipFile,
        package: dict[str, Any],
        session_id: str,
        old_id: str,
        model: dict[str, Any],
        project: dict[str, Any] | None,
    ) -> None:
        ctx = self._ctx
        store = self._store()
        data = package.get("session") or {}
        prefix_old = f"artifact://{old_id}/" if old_id else None
        prefix_new = f"artifact://{session_id}/"

        def rewrite(text: str) -> str:
            return text.replace(prefix_old, prefix_new) if prefix_old else text

        # Files first: the messages and the summary name them.
        with tempfile.TemporaryDirectory(prefix="rinari-import-") as work:
            for index, entry in enumerate(package.get("files") or []):
                namespace, name = str(entry.get("namespace")), str(entry.get("name"))
                member = str(entry.get("path") or f"files/{namespace}/{name}")
                try:
                    info = package_zip.getinfo(member)
                except KeyError:
                    continue  # a file gone before the export: its message says so
                temporary = Path(work) / f"{index}.part"
                with package_zip.open(info) as source, temporary.open("wb") as out:
                    shutil.copyfileobj(source, out, 1024 * 1024)
                digest = hashlib.sha256()
                with temporary.open("rb") as handle:
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(block)
                if entry.get("sha256") and digest.hexdigest() != entry["sha256"]:
                    raise EngineProtocolError(
                        INVALID_PARAMS, f"The package is damaged: {namespace}/{name}"
                    )
                store.create_from_file(
                    session_id,
                    namespace,
                    name,
                    temporary,
                    content_type=str(entry.get("content_type") or "application/octet-stream"),
                    summary=str(entry.get("summary") or ""),
                    provenance=str(entry.get("provenance") or ""),
                    retention=str(entry.get("retention") or "session"),
                )
        ids: dict[str, str] = {}
        turns: dict[str, str] = {}
        messages: list[SessionMessageRecord] = []
        with package_zip.open("messages.jsonl") as lines:
            for raw in lines:
                if not raw.strip():
                    continue
                item = json.loads(rewrite(raw.decode("utf-8")))
                new_id = ctx.ids.new("msg")
                if item.get("id"):
                    ids[str(item["id"])] = new_id
                if turn_id := str(item.get("turn_id") or ""):
                    turns.setdefault(turn_id, ctx.ids.new("turn"))
                messages.append(
                    SessionMessageRecord(
                        id=new_id,
                        session_id=session_id,
                        seq=0,
                        role=str(item.get("role") or "user"),
                        content=str(item.get("content") or ""),
                        tool_calls=item.get("tool_calls") or None,
                        tool_call_id=item.get("tool_call_id"),
                        name=item.get("name"),
                        created_at=str(item.get("created_at") or now_iso(ctx.clock)),
                        turn_id=turns.get(turn_id),
                        images=item.get("images") or None,
                        attachments=item.get("attachments") or None,
                        display_content=item.get("display_content"),
                        origin=item.get("origin") if isinstance(item.get("origin"), dict) else None,
                        # Provider-specific state only means something to the same account.
                        continuation=item.get("continuation")
                        if model.get("same_account")
                        else None,
                    )
                )
        record = self._services.sessions.show(session_id)
        skills = data.get("active_skills")
        changes: dict[str, Any] = {
            "title": data.get("title") or record.title,
            "compact_state": remap_compact_state(data.get("compact_state"), ids, rewrite),
            "active_skills": tuple(tuple(pair) for pair in skills) if skills else None,
        }
        if data.get("mode") in ("plan", "build", "review", "ask"):
            changes["mode"] = data["mode"]
        if data.get("permission_profile") in ("read-only", "workspace", "full-access"):
            changes["permission_profile"] = data["permission_profile"]
        if model.get("kept"):
            changes["provider_id"] = model["provider_id"]
            changes["model_id"] = model["model_id"]
        # The branch only says something where the repo is where it was.
        if project and project.get("same_commit") and data.get("git_branch"):
            changes["git_branch"] = data["git_branch"]
        soul = data.get("soul_id")
        if soul and self._soul_known(str(soul)):
            changes["soul_id"] = soul
        with ctx.db.transaction():
            if messages:
                ctx.message_repo.append_many(session_id, messages)
            ctx.event_repo.insert(
                SessionEventRecord(
                    id=ctx.ids.new("evt"),
                    session_id=session_id,
                    seq=ctx.event_repo.next_seq(session_id),
                    type=EVENT_SESSION_IMPORTED,
                    payload={"from": old_id, "ends": as_told(data.get("ends"), turns, messages)},
                    created_at=now_iso(ctx.clock),
                )
            )
            ctx.session_repo.update(dataclasses.replace(record, **changes))
            ctx.session_repo.set_continued_from(
                session_id,
                {
                    "environment": dict((package.get("from") or {}).get("environment") or {}),
                    "session_id": old_id,
                    "export_id": str(package["export_id"]),
                    "at": now_iso(ctx.clock),
                },
            )
            ctx.db.execute(
                "INSERT OR REPLACE INTO session_imports "
                "(import_key, export_id, session_id, imported_at) VALUES (?, ?, ?, ?)",
                (_package_key(package), str(package["export_id"]), session_id, now_iso(ctx.clock)),
            )
        checklist = package.get("checklist")
        if isinstance(checklist, dict) and checklist.get("items"):
            self._restore_checklist(session_id, checklist)

    def _soul_known(self, soul_id: str) -> bool:
        from rinari.soul.store import SoulStore

        with contextlib.suppress(Exception):
            return SoulStore(self._ctx.home).get(soul_id) is not None
        return False

    def _restore_checklist(self, session_id: str, checklist: dict[str, Any]) -> None:
        from rinari.checklist.service import ChecklistError, validate_items

        try:
            items, _ = validate_items(checklist.get("items"))
        except ChecklistError:
            return
        state = str(checklist.get("state") or "open")
        state = _CHECKLIST_AT_REST.get(state, state)
        service = self._services_checklist()
        service._write(
            session_id,
            None,
            service.get(session_id),
            state=state,
            items=items,
            explanation=str(checklist.get("explanation") or ""),
        )

    # -- the one that stays --------------------------------------------------

    def continued(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._services.sessions.show(_need_str(params, "session_id"))
        to = params.get("to")
        if (
            not isinstance(to, dict)
            or not isinstance(to.get("session_id"), str)
            or not isinstance(to.get("environment"), dict)
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'to' must be {environment: {id, name}, session_id}."
            )
        environment = to["environment"]
        self._ctx.session_repo.set_continued_to(
            record.id,
            {
                "environment": {
                    "id": str(environment.get("id") or ""),
                    "name": str(environment.get("name") or ""),
                },
                "session_id": to["session_id"],
                "at": now_iso(self._ctx.clock),
            },
        )
        paused = False
        goal = self._goal(record.id)
        if goal is not None and goal.state in WORKING_GOALS:
            with contextlib.suppress(Exception):
                self._services.goals.pause(record.id, "continued in another environment")
                paused = True
        store = self._store()
        for package in self._exports(record.id):
            store.remove(package.uri())
        return {
            "session": session_to_dict(self._services.sessions.show(record.id)),
            "goal_paused": paused,
        }

    # -- Presencia -----------------------------------------------------------

    def presence_adopt(self, params: dict[str, Any]) -> dict[str, Any]:
        """The conversation that arrived is Presencia here (D22: before the release there)."""
        ctx = self._ctx
        record = self._services.sessions.show(_need_str(params, "session_id"))
        language = _language(params)
        current = presence.session_id(ctx)
        previous = None
        if current and current != record.id:
            with contextlib.suppress(NotFoundError):
                before = self._services.sessions.show(current)
                if presence.is_presence(before):
                    previous = self._to_chat(before, language)
        ctx.session_repo.set_lineage(record.id, None, presence.LINEAGE_PRESENCE, None)
        if record.title != presence.TITLE:
            self._services.sessions.rename(record.id, presence.TITLE)
        presence.remember_session(ctx, record.id)
        presence.set_enabled(ctx, True)
        # What arrived with her (orders, inbox, «Hice sola», replies, diary,
        # settings, memory) takes effect now that she is the one here.
        presence_travel.apply_arriving(ctx, self._memory(), record.id)
        return {
            "presence": self._presence_view(),
            "previous": session_to_dict(previous) if previous is not None else None,
        }

    def presence_release(self, params: dict[str, Any]) -> dict[str, Any]:
        """Presencia went on elsewhere: hers here becomes a chat, and the mode goes off
        here so no new one is made in her place."""
        ctx = self._ctx
        language = _language(params)
        released = None
        current = presence.session_id(ctx)
        if current:
            with contextlib.suppress(NotFoundError):
                record = self._services.sessions.show(current)
                if presence.is_presence(record):
                    released = self._to_chat(record, language)
        presence.forget_session(ctx)
        presence.set_enabled(ctx, False)
        return {
            "presence": self._presence_view(),
            "released": session_to_dict(released) if released is not None else None,
        }

    def _to_chat(self, record: Any, language: str) -> Any:
        """R29: an ordinary chat, listed, that can be deleted, and says what it was."""
        self._ctx.session_repo.clear_lineage(record.id)
        return self._services.sessions.rename(record.id, _PREVIOUS[language])


def continue_key(environment_id: str, session_id: str, last_message_id: str | None) -> str:
    """The same conversation in the same state, wherever and however often it is exported."""
    return f"{environment_id or '-'}/{session_id}/{last_message_id or '-'}"


def _package_key(package: dict[str, Any]) -> str:
    return str(package.get("key") or package["export_id"])


def _language(params: dict[str, Any]) -> str:
    value = str((params or {}).get("language") or "en").lower()[:2]
    return value if value in _PREVIOUS else "en"


def _need_str(params: dict[str, Any], name: str) -> str:
    value = (params or {}).get(name)
    if not isinstance(value, str) or not value:
        raise EngineProtocolError(INVALID_PARAMS, f"Param '{name}' must be a non-empty string.")
    return value


def _message_out(message: Any) -> dict[str, Any]:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "tool_calls": [
            (
                {
                    "id": call.get("id", ""),
                    "name": call.get("name", ""),
                    "arguments": call.get("arguments") or {},
                }
                if isinstance(call, dict)
                else {"id": call.id, "name": call.name, "arguments": call.arguments}
            )
            for call in (message.tool_calls or ())
        ]
        or None,
        "tool_call_id": message.tool_call_id,
        "name": message.name,
        "created_at": message.created_at,
        "turn_id": message.turn_id,
        "images": message.images,
        "attachments": message.attachments,
        "display_content": message.display_content,
        "origin": message.origin,
        "continuation": message.continuation,
    }


def _read_package(package_zip: zipfile.ZipFile) -> dict[str, Any]:
    try:
        package = json.loads(package_zip.read("package.json").decode("utf-8"))
    except (KeyError, ValueError) as exc:
        raise EngineProtocolError(INVALID_PARAMS, "Not a conversation package.") from exc
    if not isinstance(package, dict) or package.get("format") != FORMAT:
        raise EngineProtocolError(INVALID_PARAMS, "Not a conversation package.")
    if package.get("version") != VERSION:
        raise EngineProtocolError(
            INVALID_PARAMS,
            f"This package is version {package.get('version')!r}; this Rinari reads {VERSION}.",
        )
    if not package.get("export_id") or "messages.jsonl" not in package_zip.namelist():
        raise EngineProtocolError(INVALID_PARAMS, "The package is incomplete.")
    return package


__all__ = ["EXPORT_NAMESPACE", "Elsewhere", "continue_key", "repo_key"]
