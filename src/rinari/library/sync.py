"""Sync the owner's library between environments (plan «Entornos», section 15).

The server's Engine is the hub (R6): its copy is the canonical one and it
gives every accepted change a revision from one counter, so no clock of any
machine decides an order. The Gateway leads each cycle, like the errands, and
keeps nothing; the Engines never talk to each other. For an environment ``E``
and its hub ``H``:

1. ``E.outbox`` — what changed in ``E`` since its last sync with ``H``,
   compared by fingerprint with what it recorded for ``H`` (D24). A skill's
   content travels apart, as a file (D25): ``library.pack`` writes it.
2. ``H.accept`` — the hub reconciles its own edits first, then decides each
   change: the same, applied, lost (the hub keeps its own and sends it again)
   or, for a skill both changed, a copy ``<name>-<environment>`` that is off
   (D27). On the first link the union rules hold (R17).
3. ``E.acknowledge`` — records what the hub took, with its revision, so it is
   not sent again.
4. ``H.changes`` — what the hub has after the revisions ``E`` saw, kind by
   kind, without what ``E`` itself sent.
5. ``E.apply`` — writes it. A piece with a local change still waiting to go
   out is left: the next cycle sends it and the hub settles it. What is
   applied is recorded with the fingerprint read back, so it never bounces.

State is kept per hub (D26): what an environment receives from one hub is,
for another, a change of its own. A hub with a new id is a first sync again,
and removing an environment deletes nothing of its library.

Every call is safe to repeat: nothing is recorded until it happened, and a
change seen twice is «the same».
"""

from __future__ import annotations

import contextlib
import json
import logging
import tempfile
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from rinari.library.kinds import (
    KINDS,
    Kind,
    LibraryEnv,
    Piece,
    SkillKind,
    SkipPiece,
    Unreadable,
    conflict_of,
    unmark_copy,
)

logger = logging.getLogger(__name__)

HUB = "hub"
#: The hub keeps one row per environment that ever linked (R17).
PEER_PREFIX = "peer:"
#: The library's version: one capability per version (D29).
LIBRARY_VERSION = 1
#: Inline values per batch, well under the protocol line limit (16 MiB, D25).
MAX_BATCH_BYTES = 4 * 1024 * 1024
#: Skill packages per batch: each one is fetched and sent by the Gateway.
MAX_BATCH_FILES = 25
PACK_SESSION = "library"
PACK_NAMESPACE = "packs"
#: A package nobody used is dropped after this long.
STALE_PACK_S = 60 * 60

Snapshot = dict[str, tuple[dict[str, Piece], set[str]] | None]


class LibraryError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class LibraryState:
    """``library_items`` and ``library_scopes``."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def items(self, scope: str) -> dict[tuple[str, str], dict[str, Any]]:
        rows = self._db.query("SELECT * FROM library_items WHERE scope = ?", (scope,))
        return {(row["kind"], row["key"]): dict(row) for row in rows}

    def put(
        self,
        scope: str,
        kind: str,
        key: str,
        hash_: str,
        revision: int,
        deleted: bool,
        origin: str | None,
        now: str,
    ) -> None:
        self._db.execute(
            """
            INSERT INTO library_items (scope, kind, key, hash, revision, deleted,
                origin_environment, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, kind, key) DO UPDATE SET
                hash = excluded.hash, revision = excluded.revision,
                deleted = excluded.deleted, origin_environment = excluded.origin_environment,
                updated_at = excluded.updated_at
            """,
            (scope, kind, key, hash_, revision, 1 if deleted else 0, origin, now),
        )

    def scope(self, scope: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM library_scopes WHERE scope = ?", (scope,))
        return dict(row) if row else None

    def scopes(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._db.query("SELECT * FROM library_scopes ORDER BY scope")]

    def peers(self, but: str | None = None) -> int:
        """The environments linked to this hub now (R17), but ``but``."""
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM library_scopes WHERE scope LIKE ? AND scope != ?",
            (f"{PEER_PREFIX}%", but or ""),
        )
        return int(row["n"]) if row else 0

    def drop(self, scope: str) -> bool:
        if self.scope(scope) is None:
            return False
        self._db.execute("DELETE FROM library_scopes WHERE scope = ?", (scope,))
        return True

    def ensure(self, scope: str, name: str | None = None) -> dict[str, Any]:
        self._db.execute(
            "INSERT OR IGNORE INTO library_scopes (scope, revision, peers, name) "
            "VALUES (?, 0, 0, ?)",
            (scope, name),
        )
        if name:
            self._db.execute("UPDATE library_scopes SET name = ? WHERE scope = ?", (name, scope))
        return self.scope(scope) or {}

    def update(self, scope: str, **fields: Any) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{column} = ?" for column in fields)
        self._db.execute(
            f"UPDATE library_scopes SET {assignments} WHERE scope = ?", (*fields.values(), scope)
        )

    def next_revision(self) -> int:
        self.ensure(HUB)
        self._db.execute(
            "UPDATE library_scopes SET revision = revision + 1 WHERE scope = ?", (HUB,)
        )
        row = self._db.query_one("SELECT revision FROM library_scopes WHERE scope = ?", (HUB,))
        return int(row["revision"])


def _seen(scope: dict[str, Any] | None) -> dict[str, int]:
    if not scope or not scope.get("kinds_json"):
        return {}
    with contextlib.suppress(TypeError, ValueError):
        data = json.loads(scope["kinds_json"])
        if isinstance(data, dict):
            return {str(k): int(v) for k, v in data.items()}
    return {}


def _bool(value: Any) -> bool:
    return bool(value) and value not in (0, "0")


class LibrarySync:
    def __init__(
        self,
        services: Any,
        describe: Callable[[], dict[str, Any]],
        kinds: Iterable[type[Kind]] = KINDS,
    ) -> None:
        self._env = LibraryEnv(services, describe)
        self._kinds: dict[str, Kind] = {cls.name: cls(self._env) for cls in kinds}
        self._state = LibraryState(services.ctx.db)
        self._lock = threading.RLock()

    # -- shared helpers ----------------------------------------------------------

    @property
    def kinds(self) -> list[str]:
        return [kind.name for kind in self._ordered()]

    def _ordered(self, names: Iterable[str] | None = None) -> list[Kind]:
        wanted = set(names) if names is not None else None
        return sorted(
            (k for k in self._kinds.values() if wanted is None or k.name in wanted),
            key=lambda kind: kind.order,
        )

    def _order(self, change: dict[str, Any]) -> tuple[int, int]:
        kind = self._kinds.get(str(change.get("kind")))
        return (kind.order if kind is not None else 1000, int(change.get("revision") or 0))

    def snapshot(self, names: Iterable[str] | None = None) -> Snapshot:
        """What this environment has, kind by kind; ``None`` for a kind that
        could not be read whole this time (D24 rule 3)."""
        result: Snapshot = {}
        for kind in self._ordered(names):
            try:
                result[kind.name] = kind.read()
            except Unreadable as exc:
                logger.warning("library: %s skipped this pass: %s", kind.name, exc)
                result[kind.name] = None
            except Exception:
                logger.exception("library: reading %s failed", kind.name)
                result[kind.name] = None
        return result

    @staticmethod
    def _diff(
        snap: Snapshot, known: dict[tuple[str, str], dict[str, Any]], kind: Kind
    ) -> list[tuple[str, Piece | None, dict[str, Any] | None]]:
        """``(key, piece or None when deleted, what was recorded)`` that differ."""
        read = snap.get(kind.name)
        if read is None:
            return []
        pieces, unknown = read
        out: list[tuple[str, Piece | None, dict[str, Any] | None]] = []
        for key, piece in sorted(pieces.items()):
            prev = known.get((kind.name, key))
            if prev is None or _bool(prev["deleted"]) or prev["hash"] != piece.hash:
                out.append((key, piece, prev))
        if not kind.single:
            for (name, key), prev in sorted(known.items()):
                if name != kind.name or _bool(prev["deleted"]):
                    continue
                if key not in pieces and key not in unknown:
                    out.append((key, None, prev))
        return out

    @staticmethod
    def _entry(kind: Kind, key: str, piece: Piece | None) -> dict[str, Any]:
        if piece is None:
            return {"kind": kind.name, "key": key, "hash": "", "deleted": True}
        entry: dict[str, Any] = {
            "kind": kind.name,
            "key": key,
            "hash": piece.hash,
            "deleted": False,
            "label": piece.label,
        }
        if kind.file:
            entry["size"] = piece.size
        else:
            entry["value"] = piece.value
        return entry

    def _size(self, entry: dict[str, Any]) -> int:
        return len(json.dumps(entry.get("value"), ensure_ascii=False)) + 200

    # -- hub -------------------------------------------------------------------------

    def _reconcile_hub(self, origins: dict[tuple[str, str], str] | None = None) -> Snapshot:
        """The hub's own edits get revisions, like any environment's (section 15).
        ``origins`` names who made the pieces just applied from outside."""
        here = self._env.here()["id"]
        now = self._env.now()
        snap = self.snapshot()
        known = self._state.items(HUB)
        self._state.ensure(HUB, self._env.here()["name"])
        for kind in self._ordered():
            for key, piece, _prev in self._diff(snap, known, kind):
                origin = (origins or {}).get((kind.name, key), here)
                self._state.put(
                    HUB,
                    kind.name,
                    key,
                    piece.hash if piece is not None else (_prev or {}).get("hash", ""),
                    self._state.next_revision(),
                    piece is None,
                    origin,
                    now,
                )
        return snap

    def hub_status(self) -> dict[str, Any]:
        with self._lock:
            self._reconcile_hub()
            meta = self._state.scope(HUB) or {}
            return {
                "revision": int(meta.get("revision") or 0),
                "peers": int(meta.get("peers") or 0),
            }

    def accept(
        self, source: dict[str, str], first: bool, changes: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Take another environment's changes into the hub."""
        if not isinstance(source, dict) or not source.get("id"):
            raise LibraryError("INVALID_PARAMS", "Param 'from' needs the environment's id.")
        with self._lock:
            snap = self._reconcile_hub()
            known = self._state.items(HUB)
            # Environments that linked before this one (R17): a first sync that
            # comes in several batches is still the same first link.
            peer = f"{PEER_PREFIX}{source['id']}"
            peers = self._state.peers(but=peer)
            here = self._env.here()["id"]
            now = self._env.now()
            for kind in self._kinds.values():
                kind.begin()
            results: list[dict[str, Any]] = []
            applied: dict[tuple[str, str], str] = {}
            pending: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for change in sorted(changes, key=self._order):
                result = self._result(change)
                kind = self._kinds.get(result["kind"])
                if kind is None:
                    results.append({**result, "status": "unknown_kind"})
                    continue
                prev = known.get((kind.name, result["key"]))
                read = snap.get(kind.name)
                piece = read[0].get(result["key"]) if read is not None else None
                decision = self._decide(kind, change, prev, piece, first, peers)
                try:
                    status = self._carry_out(kind, change, decision, source, prev, now)
                except SkipPiece as exc:
                    results.append({**result, "status": "failed", "error": str(exc)})
                    continue
                except Exception as exc:
                    logger.exception("library: accepting %s %s failed", kind.name, result["key"])
                    results.append({**result, "status": "failed", "error": str(exc)})
                    continue
                if status == "need_file":
                    results.append({**result, "status": "need_file"})
                    continue
                if status in ("accepted", "conflict"):
                    applied[(kind.name, result["key"])] = (
                        source["id"] if status == "accepted" else here
                    )
                entry = {**result, "status": status}
                if status == "conflict":
                    entry["copy"] = change.get("_copy")
                pending.append((entry, change))
                self._discard(change)
            # What was applied gets its revision with the fingerprint read back.
            self._reconcile_hub(applied)
            known = self._state.items(HUB)
            for entry, _change in pending:
                row = known.get((entry["kind"], entry["key"]))
                if entry["status"] in ("lost", "conflict"):
                    entry["revision"] = 0
                else:
                    entry["revision"] = int(row["revision"]) if row else 0
                results.append(entry)
            # Every environment that sends is linked now (R17): one the owner
            # removed and that came back counts again.
            self._state.ensure(peer, source.get("name"))
            self._state.update(HUB, peers=self._state.peers())
            meta = self._state.scope(HUB) or {}
            return {"revision": int(meta.get("revision") or 0), "results": results}

    def forget_peer(self, environment_id: str) -> dict[str, Any]:
        """The owner removed an environment: it is no longer linked (R17).

        «First link» looks at the environments there are now, not at the
        history: with none left, the next one to link is the first again. What
        it brought stays in the hub's library."""
        if not environment_id:
            raise LibraryError("INVALID_PARAMS", "Param 'environment' needs the environment's id.")
        with self._lock:
            forgotten = self._state.drop(f"{PEER_PREFIX}{environment_id}")
            left = self._state.peers()
            self._state.update(HUB, peers=left)
            return {"forgotten": forgotten, "peers": left}

    @staticmethod
    def _result(change: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": str(change.get("kind") or ""),
            "key": str(change.get("key") or ""),
            "hash": str(change.get("hash") or ""),
            "deleted": bool(change.get("deleted")),
        }

    @staticmethod
    def _decide(
        kind: Kind,
        change: dict[str, Any],
        prev: dict[str, Any] | None,
        piece: Piece | None,
        first: bool,
        peers: int,
    ) -> str:
        deleted = bool(change.get("deleted"))
        base = int(change.get("base") or 0)
        alive = prev is not None and not _bool(prev["deleted"])
        if deleted:
            if not alive or piece is None:
                return "same"
            # The hub changed it after the sender saw it: the edit stays.
            return "lost" if int(prev["revision"]) > base else "apply"
        if alive and prev["hash"] == change.get("hash"):
            return "same"
        if piece is not None and piece.hash == change.get("hash"):
            return "same"
        hub_set = piece is not None and (not kind.single or piece.value is not None)
        incoming_set = not kind.single or change.get("value") is not None
        if not hub_set:
            return "apply"
        if kind.refuses(str(change.get("key")), change.get("value")):
            return "lost"  # forgotten here: forgetting always wins
        if kind.file:
            changed_here = prev is None or int(prev["revision"]) > base
            return "copy" if first or changed_here else "apply"
        if first:
            if not incoming_set:
                return "lost"  # a factory value never covers one somebody chose
            # The first environment to link brings its library, after that
            # the hub's is the one everybody adopts (R17).
            return "apply" if peers == 0 else "lost"
        return "apply"  # the last change wins

    def _carry_out(
        self,
        kind: Kind,
        change: dict[str, Any],
        decision: str,
        source: dict[str, str],
        prev: dict[str, Any] | None,
        now: str,
    ) -> str:
        key = str(change.get("key"))
        if decision == "same":
            return "same"
        if decision == "lost":
            # Sent again with a new revision, so the environment that lost gets it.
            if prev is not None:
                self._state.put(
                    HUB,
                    kind.name,
                    key,
                    prev["hash"],
                    self._state.next_revision(),
                    _bool(prev["deleted"]),
                    self._env.here()["id"],
                    now,
                )
            return "lost"
        path = Path(change["file"]) if change.get("file") else None
        if decision == "copy":
            if path is None:
                return "need_file"
            assert isinstance(kind, SkillKind)
            change["_copy"] = kind.conflict_copy(key, path, change.get("hash"), source)
            if prev is not None:
                self._state.put(
                    HUB,
                    kind.name,
                    key,
                    prev["hash"],
                    self._state.next_revision(),
                    False,
                    self._env.here()["id"],
                    now,
                )
            return "conflict"
        if change.get("deleted"):
            kind.delete(key)
            return "accepted"
        if kind.file and path is None:
            return "need_file"
        kind.apply(key, change.get("value"), origin=source, path=path, expected=change.get("hash"))
        return "accepted"

    @staticmethod
    def _discard(change: dict[str, Any]) -> None:
        """The file a change came with is a copy made for it."""
        if change.get("file") and change.get("discard", True):
            with contextlib.suppress(OSError):
                Path(change["file"]).unlink()

    def changes(
        self,
        seen: dict[str, int],
        for_env: str | None,
        kinds: list[str] | None,
        budget: int = MAX_BATCH_BYTES,
    ) -> dict[str, Any]:
        """What the hub has after what ``for_env`` saw, kind by kind."""
        with self._lock:
            if for_env and self._state.scope(f"{PEER_PREFIX}{for_env}") is None:
                # An environment the owner removed and linked again: it is
                # linked now (R17), even before it sends anything.
                self._state.ensure(f"{PEER_PREFIX}{for_env}")
                self._state.update(HUB, peers=self._state.peers())
            snap = self._reconcile_hub()
            meta = self._state.scope(HUB) or {}
            head = int(meta.get("revision") or 0)
            wanted = [k for k in (kinds or self.kinds) if k in self._kinds]
            floor = min((int(seen.get(k, 0)) for k in wanted), default=head)
            rows = self._ctx_db().query(
                "SELECT * FROM library_items WHERE scope = ? AND revision > ? ORDER BY revision",
                (HUB, floor),
            )
            out: list[dict[str, Any]] = []
            size, files, last, more, held = 0, 0, floor, False, False
            for row in rows:
                kind = self._kinds.get(row["kind"])
                if kind is None or kind.name not in wanted:
                    continue
                revision = int(row["revision"])
                if revision <= int(seen.get(kind.name, 0)):
                    continue
                if for_env and row["origin_environment"] == for_env:
                    last = revision
                    continue
                read = snap.get(kind.name)
                deleted = _bool(row["deleted"])
                piece = read[0].get(row["key"]) if read is not None else None
                if read is None or (not deleted and (piece is None or piece.hash != row["hash"])):
                    # Not readable now: nothing past it is sent until the next cycle.
                    held = True
                    break
                entry = self._entry(kind, row["key"], None if deleted else piece)
                entry["hash"] = row["hash"]
                entry["revision"] = revision
                if piece is not None and piece.too_big:
                    entry["too_big"] = True
                cost = self._size(entry)
                if out and (size + cost > budget or (kind.file and files >= MAX_BATCH_FILES)):
                    more = True
                    break
                out.append(entry)
                size += cost
                files += 1 if kind.file and not deleted else 0
                last = revision
            if not more and not held:
                last = head
            return {"revision": last, "changes": out, "more": more, "kinds": wanted}

    def _ctx_db(self) -> Any:
        return self._env.ctx.db

    # -- an environment linked to a hub ----------------------------------------------

    def outbox(
        self,
        hub: dict[str, str],
        hub_kinds: list[str] | None = None,
        budget: int = MAX_BATCH_BYTES,
    ) -> dict[str, Any]:
        """What changed here since the last sync with this hub."""
        hub_id = self._hub_id(hub)
        with self._lock:
            scope = self._state.scope(hub_id)
            first = scope is None or not scope.get("synced_at")
            seen = _seen(scope)
            snap = self.snapshot()
            known = self._state.items(hub_id)
            accepted = set(hub_kinds) if hub_kinds is not None else None
            changes: list[dict[str, Any]] = []
            too_big: list[dict[str, Any]] = []
            waiting = 0
            size, files, more = 0, 0, False
            for kind in self._ordered():
                for key, piece, prev in self._diff(snap, known, kind):
                    if accepted is not None and kind.name not in accepted:
                        waiting += 1  # the hub does not know this kind yet
                        continue
                    if piece is not None and piece.too_big:
                        too_big.append({"kind": kind.name, "key": key, "size": piece.size})
                        continue
                    entry = self._entry(kind, key, piece)
                    entry["base"] = int(prev["revision"]) if prev is not None else 0
                    cost = self._size(entry)
                    is_file = kind.file and piece is not None
                    if changes and (size + cost > budget or (is_file and files >= MAX_BATCH_FILES)):
                        more = True
                        break
                    changes.append(entry)
                    size += cost
                    files += 1 if is_file else 0
                if more:
                    break
            return {
                "hub_id": hub_id,
                "first": first,
                "seen": {kind: int(seen.get(kind, 0)) for kind in self.kinds},
                "kinds": self.kinds,
                "changes": changes,
                "more": more,
                "too_big": too_big,
                "waiting": waiting,
            }

    @staticmethod
    def _hub_id(hub: dict[str, str]) -> str:
        if not isinstance(hub, dict) or not isinstance(hub.get("id"), str) or not hub["id"]:
            raise LibraryError("INVALID_PARAMS", "Param 'hub' needs the hub's environment id.")
        if hub["id"] == HUB or hub["id"].startswith(PEER_PREFIX):
            raise LibraryError("INVALID_PARAMS", "Not a hub id.")
        return hub["id"]

    def acknowledge(self, hub: dict[str, str], results: list[dict[str, Any]]) -> dict[str, Any]:
        """Record what the hub took, so it is not sent again."""
        hub_id = self._hub_id(hub)
        now = self._env.now()
        recorded = 0
        with self._lock:
            self._state.ensure(hub_id, hub.get("name"))
            for result in results:
                if result.get("status") not in ("accepted", "same", "lost", "conflict"):
                    continue
                kind = str(result.get("kind") or "")
                key = str(result.get("key") or "")
                if kind not in self._kinds or not key:
                    continue
                self._state.put(
                    hub_id,
                    kind,
                    key,
                    str(result.get("hash") or ""),
                    int(result.get("revision") or 0),
                    bool(result.get("deleted")),
                    None,
                    now,
                )
                recorded += 1
        return {"recorded": recorded}

    def apply(
        self,
        hub: dict[str, str],
        revision: int,
        changes: list[dict[str, Any]],
        kinds: list[str] | None,
        complete: bool,
    ) -> dict[str, Any]:
        """Write what the hub sent."""
        hub_id = self._hub_id(hub)
        now = self._env.now()
        with self._lock:
            self._state.ensure(hub_id, hub.get("name"))
            known = self._state.items(hub_id)
            involved = {str(c.get("kind")) for c in changes} & set(self._kinds)
            snap = self.snapshot(involved)
            for name in involved:
                self._kinds[name].begin()
            need: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            waiting = 0
            done: dict[tuple[str, str], dict[str, Any]] = {}
            hub_origin = {"id": hub_id, "name": hub.get("name") or ""}
            for change in sorted(changes, key=self._order):
                result = self._result(change)
                result["revision"] = int(change.get("revision") or 0)
                kind = self._kinds.get(result["kind"])
                read = snap.get(result["kind"]) if kind is not None else None
                if kind is None or read is None or result["key"] in read[1]:
                    failed.append({**result, "error": "cannot be read here now"})
                    self._discard(change)
                    continue
                piece = read[0].get(result["key"])
                if (result["deleted"] and piece is None) or (
                    not result["deleted"] and piece is not None and piece.hash == result["hash"]
                ):
                    done[(kind.name, result["key"])] = result
                    self._discard(change)
                    continue
                prev = known.get((kind.name, result["key"]))
                if not self._synced(piece, prev):
                    waiting += 1  # a change here goes out first, the hub settles it
                    self._discard(change)
                    continue
                if kind.file and not result["deleted"] and not change.get("file"):
                    need.append(result)
                    continue
                try:
                    if result["deleted"]:
                        kind.delete(result["key"])
                    else:
                        kind.apply(
                            result["key"],
                            change.get("value"),
                            origin=change.get("origin") or hub_origin,
                            path=Path(change["file"]) if change.get("file") else None,
                            expected=result["hash"],
                        )
                except SkipPiece as exc:
                    failed.append({**result, "error": str(exc)})
                except Exception as exc:
                    logger.exception("library: applying %s %s failed", kind.name, result["key"])
                    failed.append({**result, "error": str(exc)})
                else:
                    done[(kind.name, result["key"])] = result
                finally:
                    self._discard(change)
            # Recorded with the fingerprint read back: what was written never bounces.
            back = self.snapshot({name for name, _ in done})
            for (name, key), result in done.items():
                read = back.get(name)
                piece = read[0].get(key) if read is not None else None
                self._state.put(
                    hub_id,
                    name,
                    key,
                    piece.hash if piece is not None else result["hash"],
                    result["revision"],
                    piece is None,
                    None,
                    now,
                )
            blocked = [item["revision"] for item in (*need, *failed) if item["revision"]]
            reached = (min(blocked) - 1) if blocked else int(revision)
            scope = self._state.scope(hub_id)
            seen = _seen(scope)
            for name in kinds or self.kinds:
                if name in self._kinds:
                    seen[name] = max(int(seen.get(name, 0)), reached)
            fields: dict[str, Any] = {
                "kinds_json": json.dumps(seen, sort_keys=True),
                "revision": min(seen.values()) if seen else reached,
            }
            if complete and not blocked:
                fields["synced_at"] = now
            self._state.update(hub_id, **fields)
            return {
                "applied": len(done),
                "need": need,
                "failed": failed,
                "waiting": waiting,
                "revision": reached,
                "seen": seen,
                "synced": bool(complete and not blocked),
            }

    @staticmethod
    def _synced(piece: Piece | None, prev: dict[str, Any] | None) -> bool:
        """Whether this environment's piece is what it last had in sync."""
        if prev is None:
            return piece is None
        if _bool(prev["deleted"]):
            return piece is None
        return piece is not None and piece.hash == prev["hash"]

    # -- packages of skills ------------------------------------------------------------

    def pack(self, kind_name: str, key: str) -> dict[str, Any]:
        kind = self._kinds.get(kind_name)
        if not isinstance(kind, SkillKind):
            raise LibraryError("INVALID_PARAMS", f"{kind_name} does not travel as a file.")
        from rinari.artifacts.store import RETENTION_PERMANENT, ArtifactStore

        store = ArtifactStore(self._env.ctx)
        self._drop_stale_packs(store)
        pack_id = self._env.ctx.ids.new("pack")
        with tempfile.TemporaryDirectory(prefix="rinari-library-") as work:
            target = Path(work) / f"{pack_id}.zip"
            try:
                fingerprint, size = kind.pack(key, target)
            except FileNotFoundError as exc:
                raise LibraryError("NOT_FOUND", f"No skill {key} here.") from exc
            except ValueError as exc:
                raise LibraryError("TOO_LARGE", str(exc)) from exc
            saved = store.create_from_file(
                PACK_SESSION,
                PACK_NAMESPACE,
                f"{pack_id}.zip",
                target,
                content_type="application/zip",
                summary=f"Skill {key} to sync",
                provenance="library.pack",
                retention=RETENTION_PERMANENT,
            )
        return {
            "uri": saved.uri(),
            "path": str(store._storage_path(saved.storage_path)),
            "size": saved.byte_count,
            "hash": fingerprint,
            "skill_bytes": size,
        }

    def _drop_stale_packs(self, store: Any) -> None:
        from rinari.shared.clock import iso_utc

        cutoff = iso_utc(self._env.ctx.clock.now() - STALE_PACK_S)
        rows = self._env.ctx.db.query(
            "SELECT name FROM artifacts WHERE session_ref = ? AND namespace = ? AND created_at < ?",
            (PACK_SESSION, PACK_NAMESPACE, cutoff),
        )
        for row in rows:
            with contextlib.suppress(Exception):
                store.remove(f"artifact://{PACK_SESSION}/{PACK_NAMESPACE}/{row['name']}")

    def drop_pack(self, uri: str) -> bool:
        from rinari.artifacts.store import ArtifactStore

        prefix = f"artifact://{PACK_SESSION}/{PACK_NAMESPACE}/"
        if not isinstance(uri, str) or not uri.startswith(prefix):
            raise LibraryError("INVALID_PARAMS", "Not a library package.")
        try:
            return bool(ArtifactStore(self._env.ctx).remove(uri))
        except Exception:
            return False

    # -- what the app shows: «Tu biblioteca» ----------------------------------------------

    def view(self) -> dict[str, Any]:
        with self._lock:
            snap = self.snapshot()
            scopes = [
                s
                for s in self._state.scopes()
                if s["scope"] != HUB and not s["scope"].startswith(PEER_PREFIX)
            ]
            hubs = []
            pending: dict[tuple[str, str], list[str]] = {}
            for scope in scopes:
                known = self._state.items(scope["scope"])
                count = 0
                for kind in self._ordered():
                    for key, _piece, _prev in self._diff(snap, known, kind):
                        pending.setdefault((kind.name, key), []).append(scope["scope"])
                        count += 1
                hubs.append(
                    {
                        "id": scope["scope"],
                        "name": scope.get("name") or "",
                        "synced_at": scope.get("synced_at"),
                        "pending": count,
                    }
                )
            hub = self._state.scope(HUB)
            items: list[dict[str, Any]] = []
            unreadable: list[str] = []
            skills = self._kinds.get("skill")
            # A joined provider answers to several keys (K1): it is shown once.
            providers_seen: dict[str, dict[str, Any]] = {}
            for kind in self._ordered():
                read = snap.get(kind.name)
                if read is None:
                    unreadable.append(kind.name)
                    continue
                for key, piece in sorted(read[0].items()):
                    if kind.single and piece.value is None:
                        continue
                    if kind.name == "provider":
                        from rinari.library.kinds import find_provider

                        record = find_provider(self._env.ctx, key)
                        first = providers_seen.get(record.id) if record is not None else None
                        if first is not None:
                            for where in pending.get((kind.name, key), []):
                                if where not in first["pending"]:
                                    first["pending"].append(where)
                            continue
                    item: dict[str, Any] = {
                        "kind": kind.name,
                        "key": key,
                        "label": piece.label or key,
                        "pending": pending.get((kind.name, key), []),
                    }
                    if piece.too_big:
                        item["too_big"] = True
                        item["size"] = piece.size
                    if kind.name == "provider":
                        item["connected"] = self._provider_connected(key)
                        if record is not None:
                            providers_seen[record.id] = item
                    if kind.name == "mcp_remote":
                        item["needs_secret"] = self._connector_needs_secret(key)
                    if kind.name == "skill" and isinstance(skills, SkillKind):
                        marked = conflict_of(skills._base() / key)
                        if marked:
                            item["conflict"] = marked
                    items.append(item)
            trash = skills.trash() if isinstance(skills, SkillKind) else []
            return {
                "version": LIBRARY_VERSION,
                "environment": self._env.here(),
                "hub": (
                    {"revision": int(hub.get("revision") or 0), "peers": int(hub.get("peers") or 0)}
                    if hub
                    else None
                ),
                "hubs": hubs,
                "items": items,
                "trash": trash,
                "unreadable": unreadable,
            }

    def _provider_connected(self, key: str) -> bool:
        from rinari.library.kinds import find_provider

        ctx = self._env.ctx
        record = find_provider(ctx, key)
        if record is None:
            return False
        if record.auth_method in ("none", "external-cli"):
            return True
        if record.auth_method == "oauth":
            return bool(record.status_connected)
        return ctx.provider_repo.get_credential(record.id) is not None

    def _connector_needs_secret(self, name: str) -> bool:
        """A remote connector whose secret did not travel: connect it here."""
        from rinari.mcp.config import stored_config

        row = self._env.ctx.mcp_server_repo.find(name, "global")
        if row is None:
            return False
        config = stored_config(row)
        auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
        if "token_ref" in auth and not auth.get("token_ref"):
            return True
        if "url_ref" in config and not config.get("url_ref"):
            return True
        headers = config.get("headers") if isinstance(config.get("headers"), dict) else {}
        if any(isinstance(h, dict) and "ref" in h and not h.get("ref") for h in headers.values()):
            return True
        status = getattr(self._env.services.mcp, "status", None)
        if auth.get("kind") == "oauth" and callable(status):
            with contextlib.suppress(Exception):
                return status(row).get("status") == "reauth_required"
        return False

    def resolve_conflict(self, name: str, keep: str) -> dict[str, Any]:
        """Keep the original, the copy or both (D27). It travels as any change."""
        skills = self._kinds.get("skill")
        if not isinstance(skills, SkillKind) or keep not in ("original", "copy", "both"):
            raise LibraryError("INVALID_PARAMS", "Param 'keep' must be original, copy or both.")
        with self._lock:
            base = skills._base()
            marked = conflict_of(base / name)
            if marked is None:
                raise LibraryError("NOT_FOUND", f"{name} is not a copy of another skill.")
            original = marked["of"]
            repo = self._env.ctx.skill_repo
            if keep == "original":
                self._env.services.skills.remove(name)
                return {"kept": original}
            if keep == "both":
                unmark_copy(base / name / "SKILL.md", name)
                repo.upsert(name, enabled=True, updated_at=self._env.now())
                return {"kept": [original, name]}
            unmark_copy(base / name / "SKILL.md", original)
            target = base / original
            if target.exists():
                skills.delete(original)  # to the trash: it can come back
            (base / name).replace(target)
            repo.delete(name)
            return {"kept": original}

    def restore(self, trash_id: str) -> dict[str, Any]:
        skills = self._kinds.get("skill")
        if not isinstance(skills, SkillKind):
            raise LibraryError("NOT_FOUND", "No trash here.")
        try:
            name = skills.restore(trash_id)
        except FileNotFoundError as exc:
            raise LibraryError("NOT_FOUND", f"Nothing in the trash called {trash_id}.") from exc
        except FileExistsError as exc:
            raise LibraryError("CONFLICT", f"A skill called {exc} is already here.") from exc
        return {"restored": name}

    # -- a cheap check of whether anything may have changed --------------------------------

    def fingerprint(self) -> str:
        """Sizes and dates, never contents: says «look again», not what changed."""
        import hashlib
        import os

        digest = hashlib.sha256()
        home = self._env.home
        files = [
            home / "RINARI.md",
            home / "active_soul",
            home / "soul_settings.toml",
            self._env.ctx.layout.config_file,
        ]
        folders = [home / "souls", home / "profile_bundles"]
        skills = self._kinds.get("skill")
        if isinstance(skills, SkillKind):
            folders.append(skills._base())
        for path in files:
            with contextlib.suppress(OSError):
                stat = path.stat()
                digest.update(f"{path}:{stat.st_size}:{stat.st_mtime_ns}".encode())
        for folder in folders:
            if not folder.is_dir():
                continue
            for current, dirs, names in os.walk(folder):
                dirs[:] = sorted(d for d in dirs if d not in (".incoming", "__pycache__"))
                for name in sorted(names):
                    with contextlib.suppress(OSError):
                        stat = (Path(current) / name).stat()
                        digest.update(
                            f"{current}/{name}:{stat.st_size}:{stat.st_mtime_ns}".encode()
                        )
        db = self._env.ctx.db
        for table, column in (
            ("user_memory", "updated_at"),
            ("project_memory", "updated_at"),
            ("memory_suppressions", "created_at"),
            ("providers", "updated_at"),
            ("models", "updated_at"),
            ("mcp_servers", "updated_at"),
            ("skill_records", "updated_at"),
        ):
            with contextlib.suppress(Exception):
                row = db.query_one(f"SELECT COUNT(*) AS n, MAX({column}) AS m FROM {table}")
                digest.update(f"{table}:{row['n']}:{row['m']}".encode())
        with contextlib.suppress(Exception):
            digest.update(str(self._env.ctx.config_repo.get("skills.auto_learn")).encode())
        return digest.hexdigest()


__all__ = ["HUB", "LIBRARY_VERSION", "LibraryError", "LibraryState", "LibrarySync"]
