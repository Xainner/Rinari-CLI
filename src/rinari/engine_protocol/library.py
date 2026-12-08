"""Your library over the protocol (plan «Entornos», E7b, section 15).

The Gateway leads the sync, like the errands, and keeps nothing (D29). With
the hub ``H`` (its own Engine) and an environment ``E``, one cycle is:

1. ``E: library.outbox {hub}`` — what changed in ``E`` (``more`` says there is
   another batch). A skill's content is not in it: ``E: library.pack`` writes
   it as an artifact, the Gateway takes it to ``H`` and passes its path as
   ``file`` (D25).
2. ``H: library.accept {from, first, changes}`` — the hub's decision for each
   change. ``need_file`` asks for a skill's package before deciding.
3. ``E: library.acknowledge {hub, results}``.
4. ``H: library.changes {seen, for, kinds}`` — what ``E`` has not seen.
5. ``E: library.apply {hub, revision, changes, kinds, complete}`` — ``need``
   lists the skills whose package must come first (``H: library.pack``, the
   Gateway uploads it to ``E`` and calls again with ``file``).

``library.changed`` says that something in the library may have changed: after
a method that writes it, after a turn that may have written it (a cheap check
of sizes and dates, never contents) and after the hub took changes. The
Gateway groups them (5 seconds) and also syncs every 15 minutes, which picks
up what was edited by hand in the files.

``library.view`` is «Tu biblioteca» in the app; ``instructions.global.get`` and
``.set`` edit ``~/.rinari/RINARI.md``, which had no method before.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.engine_protocol.messages import event
from rinari.library import LibraryError, LibrarySync
from rinari.library.sync import LIBRARY_VERSION

logger = logging.getLogger(__name__)

#: Methods that may write a piece of the library: after them the Engine looks.
WRITERS = (
    "advanced.settings.set",
    "instructions.global.set",
    "mcp.catalog.add",
    "mcp.create",
    "mcp.update",
    "mcp.remove",
    "mcp.import.apply",
    "mcp.tools.set",
    "mcp.tools.set_default",
    "mcp.content_trust.set",
    "memory.about.set",
    "memory.candidate.resolve",
    "memory.forget",
    "memory.import",
    "memory.ledger.import",
    "memory.move",
    "memory.remember",
    "memory.update",
    "model.add",
    "model.alias",
    "model.refresh",
    "model.remove",
    "model.unhide",
    "profile_bundle.create",
    "profile_bundle.update",
    "profile_bundle.remove",
    "project.add",
    "project.create",
    "project.delete",
    "project.remove",
    "project.update",
    "provider.create",
    "provider.update",
    "provider.remove",
    "provider.settings.set",
    "skill.disable",
    "skill.enable",
    "skill.pending.approve",
    "skill.remove",
    "skill.revert",
    "skill.settings.set",
    "skill.write",
    "soul.activate",
    "soul.create",
    "soul.import",
    "soul.remove",
    "soul.settings.set",
    "soul.update",
)
#: Events after which something of the library may have been written.
_LOOK_AFTER = (
    "turn.completed",
    "turn.failed",
    "turn.cancelled",
    "turn.stopped",
    "skill.job.completed",
    "skill.learned",
)
#: The check waits this long, so a burst of writes is looked at once.
_SETTLE_S = 1.0

_CODES = {"INVALID_PARAMS": INVALID_PARAMS, "NOT_FOUND": "NOT_FOUND"}


def _error(exc: LibraryError) -> EngineProtocolError:
    return EngineProtocolError(_CODES.get(exc.code, exc.code), exc.message)


def _place(params: dict[str, Any], name: str) -> dict[str, str]:
    value = params.get(name)
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        raise EngineProtocolError(INVALID_PARAMS, f"Param '{name}' must be {{id, name}}.")
    return {"id": value["id"], "name": str(value.get("name") or "")}


def _list(params: dict[str, Any], name: str, required: bool = True) -> list[Any]:
    value = params.get(name)
    if value is None and not required:
        return []
    if not isinstance(value, list):
        raise EngineProtocolError(INVALID_PARAMS, f"Param '{name}' must be a list.")
    return value


def _kinds(params: dict[str, Any]) -> list[str] | None:
    value = params.get("kinds")
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(k, str) for k in value):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'kinds' must be a list of strings.")
    return value


class LibraryMethods:
    def __init__(
        self,
        services: Any,
        describe: Callable[[], dict[str, Any]],
        emit: Callable[[dict[str, Any]], None],
    ) -> None:
        self._services = services
        self._describe = describe
        self._emit = emit
        self.sync = LibrarySync(services, describe)
        self._lock = threading.Lock()
        #: A look is already waiting: one per burst of changes.
        self._waiting = False
        self._closed = False
        self._stop = threading.Event()
        self._last: str | None = None

    def register(self, dispatcher: Any) -> None:
        dispatcher.register("library.status", self.status)
        dispatcher.register("library.view", self.view)
        dispatcher.register("library.outbox", self.outbox)
        dispatcher.register("library.pack", self.pack)
        dispatcher.register("library.pack.drop", self.pack_drop)
        dispatcher.register("library.accept", self.accept)
        dispatcher.register("library.acknowledge", self.acknowledge)
        dispatcher.register("library.changes", self.changes)
        dispatcher.register("library.apply", self.apply)
        dispatcher.register("library.conflict.resolve", self.conflict_resolve)
        dispatcher.register("library.trash.restore", self.trash_restore)
        dispatcher.register("library.peer.forget", self.peer_forget)
        dispatcher.register("instructions.global.get", self.instructions_get)
        dispatcher.register("instructions.global.set", self.instructions_set)

    def watch(self, dispatcher: Any, turns: Any) -> None:
        """Look after the methods and events that may write the library."""
        for name in WRITERS:
            handler = dispatcher.handler(name)
            if handler is not None:
                dispatcher.register(name, self._after(handler))
        turns.add_observer(self._observe)
        with contextlib.suppress(Exception):
            self._last = self.sync.fingerprint()

    def _after(self, handler: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        def wrapped(params: dict[str, Any]) -> Any:
            result = handler(params)
            self.poke("write")
            return result

        return wrapped

    def _observe(self, frame: dict[str, Any]) -> None:
        if frame.get("event") in _LOOK_AFTER:
            self.poke("turn")

    def poke(self, reason: str) -> None:
        """Look in a moment whether anything changed; one look per burst.

        Never fails the method that wrote: the Gateway's 15-minute net picks
        up whatever a look missed."""
        with self._lock:
            if self._waiting or self._closed:
                return
            self._waiting = True
        try:
            threading.Thread(
                target=self._later, args=(reason,), name="rinari-library-look", daemon=True
            ).start()
        except Exception:
            with self._lock:
                self._waiting = False
            logger.exception("library: the change check could not start")

    def _later(self, reason: str) -> None:
        if not self._stop.wait(_SETTLE_S):
            self._look(reason)

    def _look(self, reason: str) -> None:
        with self._lock:
            self._waiting = False
        try:
            current = self.sync.fingerprint()
        except Exception:
            logger.exception("library: the change check failed")
            return
        with self._lock:
            changed = current != self._last
            self._last = current
        if changed:
            self._emit(event("library.changed", {"reason": reason}))

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._stop.set()

    def _settle(self) -> None:
        """What a sync wrote is not a change of this environment's own."""
        with contextlib.suppress(Exception):
            current = self.sync.fingerprint()
            with self._lock:
                self._last = current

    # -- methods ---------------------------------------------------------------------

    def status(self, params: dict[str, Any]) -> dict[str, Any]:
        """Version and kinds; with ``hub: true`` (the Gateway asks its own Engine)
        the hub's revision after reconciling its own edits."""
        params = params or {}
        result: dict[str, Any] = {
            "version": LIBRARY_VERSION,
            "kinds": self.sync.kinds,
            "environment": {
                "id": str((self._describe() or {}).get("id") or ""),
                "name": str((self._describe() or {}).get("name") or ""),
            },
        }
        if params.get("hub") is True:
            result["hub"] = self.sync.hub_status()
            self._settle()
        return result

    def view(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.sync.view()

    def outbox(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        try:
            return self.sync.outbox(
                _place(params, "hub"), _kinds({"kinds": params.get("hub_kinds")})
            )
        except LibraryError as exc:
            raise _error(exc) from exc

    def pack(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        kind, key = params.get("kind"), params.get("key")
        if not isinstance(kind, str) or not isinstance(key, str) or not key:
            raise EngineProtocolError(INVALID_PARAMS, "Params 'kind' and 'key' are required.")
        try:
            return self.sync.pack(kind, key)
        except LibraryError as exc:
            raise _error(exc) from exc

    def pack_drop(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"dropped": self.sync.drop_pack((params or {}).get("uri"))}
        except LibraryError as exc:
            raise _error(exc) from exc

    def accept(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        first = params.get("first", False)
        if not isinstance(first, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'first' must be a boolean.")
        changes = self._changes(params)
        try:
            result = self.sync.accept(_place(params, "from"), first, changes)
        except LibraryError as exc:
            raise _error(exc) from exc
        self._settle()
        if any(r.get("status") in ("accepted", "conflict", "lost") for r in result["results"]):
            # Other environments have something new: the Gateway syncs them.
            self._emit(
                event("library.changed", {"reason": "accepted", "from": params["from"]["id"]})
            )
        return result

    def acknowledge(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        results = _list(params, "results")
        hub = _place(params, "hub")
        try:
            result = self.sync.acknowledge(hub, results)
        except LibraryError as exc:
            raise _error(exc) from exc
        if result.get("recorded"):
            self._synced(hub, sent=int(result["recorded"]))
        return result

    def changes(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        seen = params.get("seen") or {}
        if not isinstance(seen, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) for v in seen.values()
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'seen' must map kinds to revisions.")
        for_env = params.get("for")
        if for_env is not None and not isinstance(for_env, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'for' must be an environment id.")
        result = self.sync.changes(seen, for_env, _kinds(params))
        self._settle()
        return result

    def apply(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        revision = params.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'revision' must be an integer.")
        complete = params.get("complete", False)
        if not isinstance(complete, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'complete' must be a boolean.")
        hub = _place(params, "hub")
        try:
            result = self.sync.apply(hub, revision, self._changes(params), _kinds(params), complete)
        except LibraryError as exc:
            raise _error(exc) from exc
        self._settle()
        if result.get("applied") or result.get("synced"):
            self._synced(hub, received=int(result.get("applied") or 0))
        return result

    def _synced(self, hub: dict[str, str], sent: int = 0, received: int = 0) -> None:
        """For the windows: «Tu biblioteca» reads again. Not a change of this
        environment's own, so the Gateway does not sync for it."""
        self._emit(
            event(
                "library.synced",
                {"hub": hub["id"], "sent": sent, "received": received},
            )
        )

    @staticmethod
    def _changes(params: dict[str, Any]) -> list[dict[str, Any]]:
        changes = _list(params, "changes")
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get("kind"), str):
                raise EngineProtocolError(INVALID_PARAMS, "Each change needs its kind and key.")
            if not isinstance(change.get("key"), str) or not change["key"]:
                raise EngineProtocolError(INVALID_PARAMS, "Each change needs its kind and key.")
            if change.get("file") is not None and not isinstance(change["file"], str):
                raise EngineProtocolError(INVALID_PARAMS, "A change's 'file' must be a path.")
        return changes

    def conflict_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        name, keep = params.get("name"), params.get("keep")
        if not isinstance(name, str) or not isinstance(keep, str):
            raise EngineProtocolError(INVALID_PARAMS, "Params 'name' and 'keep' are required.")
        try:
            result = self.sync.resolve_conflict(name, keep)
        except LibraryError as exc:
            raise _error(exc) from exc
        self.poke("write")
        return result

    def trash_restore(self, params: dict[str, Any]) -> dict[str, Any]:
        trash_id = (params or {}).get("id")
        if not isinstance(trash_id, str) or not trash_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' is required.")
        try:
            result = self.sync.restore(trash_id)
        except LibraryError as exc:
            raise _error(exc) from exc
        self.poke("write")
        return result

    def peer_forget(self, params: dict[str, Any]) -> dict[str, Any]:
        """The Gateway, when the owner removes an environment (R17)."""
        environment = _place(params or {}, "environment")
        try:
            return self.sync.forget_peer(environment["id"])
        except LibraryError as exc:
            raise _error(exc) from exc

    # -- ~/.rinari/RINARI.md ---------------------------------------------------------

    def _instructions_path(self) -> Path:
        return Path(self._services.ctx.home) / "RINARI.md"

    def instructions_get(self, params: dict[str, Any]) -> dict[str, Any]:
        path = self._instructions_path()
        content = path.read_text(encoding="utf-8") if path.is_file() else None
        return {"content": content, "path": str(path)}

    def instructions_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """The whole file, or ``null`` to remove it (no instructions for everything)."""
        from rinari.tools.native.instructions import MAX_CONTENT_CHARS

        content = (params or {}).get("content")
        path = self._instructions_path()
        if content is None or (isinstance(content, str) and not content.strip()):
            path.unlink(missing_ok=True)
            return {"content": None, "path": str(path)}
        if not isinstance(content, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'content' must be text or null.")
        if len(content) > MAX_CONTENT_CHARS:
            raise EngineProtocolError(
                INVALID_PARAMS, f"RINARI.md is read up to {MAX_CONTENT_CHARS} characters."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content.rstrip() + "\n", encoding="utf-8")
        return {"content": path.read_text(encoding="utf-8"), "path": str(path)}


__all__ = ["WRITERS", "LibraryMethods"]
