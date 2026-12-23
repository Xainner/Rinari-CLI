"""Artifact Store: file-backed spill with stable URIs and metadata (phase 4).

Large or durable outputs (test logs, browser captures, big tool outputs) are
written to the artifacts directory with a stable URI:

    artifact://<session>/<namespace>/<name>

SQLite holds the metadata (hash, content type, size, provenance, retention);
the bytes live on disk under ``<home>/artifacts``. This is what lets context
compaction and retrieval reference big outputs by URI instead of inlining
them.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import Any

from rinari.application.context import AppContext
from rinari.shared.clock import now_iso
from rinari.shared.errors import NotFoundError, ValidationFailureError
from rinari.shared.removal import Removal, inside, is_folder, remove

ARTIFACT_SCHEME = "artifact://"

RETENTION_SESSION = "session"
RETENTION_PROJECT = "project"
RETENTION_PERMANENT = "permanent"
RETENTIONS = (RETENTION_SESSION, RETENTION_PROJECT, RETENTION_PERMANENT)

#: What describes a conversation's artifacts (their `session_id`): it goes, or
#: stays, with them.
DESCRIBED_IN = ("document_revisions", "document_datasets", "document_jobs")

_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: A folder of the store that is a conversation's, or one of its subagents'.
_CONVERSATION = re.compile(r"ses_\w+(-\w+)*")
#: How long a folder that no row speaks of may be one that is being made.
_BEING_MADE_S = 3_600

#: A whole output a tool saved (`ToolRuntime._spill`), as a history names it.
_OUTPUT = re.compile(r"artifact://([\w-]+)/runtime/([\w-]+(?:\.\w+)*)")

MAX_INLINE_BYTES = 256 * 1024
SEARCH_CONTENT_BYTES = 512 * 1024

# Legacy Win32 MAX_PATH is 260 characters including the terminator; directory
# creation stops even earlier.  Derived artifact names carry full digests, so a
# long home/temp directory pushes them past that limit and every open() fails
# with ENOENT.  Paths at or beyond this length use the extended-length form.
_WINDOWS_LONG_PATH_THRESHOLD = 240


def os_path(path: Path) -> Path:
    """Return ``path`` in a form the OS can open regardless of its length.

    On Windows a path close to MAX_PATH is rewritten with the ``\\\\?\\`` prefix
    (``\\\\?\\UNC\\`` for network shares), which bypasses the legacy limit without
    depending on the user's ``LongPathsEnabled`` registry setting.  Other
    platforms and short paths are returned unchanged.
    """
    if sys.platform != "win32":
        return path
    text = os.path.abspath(path)
    if text.startswith("\\\\?\\") or len(text) < _WINDOWS_LONG_PATH_THRESHOLD:
        return path
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text[2:])
    return Path("\\\\?\\" + text)


def _set_apart(target: Path) -> None:
    """Before a file is written again: a branch may have it too, by another name
    (`BranchFiles`), and what it shows stays as it was."""
    with contextlib.suppress(FileNotFoundError):
        if target.stat().st_nlink > 1:
            target.unlink()


class ArtifactURIError(ValidationFailureError):
    """Malformed artifact URI."""


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    id: str
    session_ref: str
    project_root: str
    namespace: str
    name: str
    content_type: str
    sha256: str
    byte_count: int
    storage_path: str
    summary: str = ""
    provenance: str = ""
    retention: str = RETENTION_SESSION
    created_at: str = ""

    def uri(self) -> str:
        return f"{ARTIFACT_SCHEME}{self.session_ref}/{self.namespace}/{self.name}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri(),
            "id": self.id,
            "session": self.session_ref,
            "project_root": self.project_root,
            "namespace": self.namespace,
            "name": self.name,
            "content_type": self.content_type,
            "sha256": self.sha256,
            "byte_count": self.byte_count,
            "summary": self.summary,
            "provenance": self.provenance,
            "retention": self.retention,
            "created_at": self.created_at,
        }


def build_uri(session_id: str, namespace: str, name: str) -> str:
    return f"{ARTIFACT_SCHEME}{session_id.strip()}/{namespace.strip()}/{name.strip()}"


def parse_uri(uri: str) -> tuple[str, str, str]:
    """Parse ``artifact://session/namespace/name`` -> (session, namespace, name)."""
    if not uri or not uri.startswith(ARTIFACT_SCHEME):
        raise ArtifactURIError(f"Not an artifact URI: {uri!r}")
    rest = uri[len(ARTIFACT_SCHEME) :]
    parts = rest.split("/")
    if len(parts) != 3 or not all(parts):
        raise ArtifactURIError(f"Expected artifact://<session>/<namespace>/<name>, got {uri!r}")
    for part in parts:
        if not _SEGMENT.match(part):
            raise ArtifactURIError(f"Invalid path segment in URI: {part!r}")
    return parts[0], parts[1], parts[2]


class ArtifactStore:
    """File-backed artifact content + SQLite metadata.

    All paths are confined to the home artifacts dir; URIs are the only
    public address form.
    """

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx

    # -- paths -----------------------------------------------------------

    def _root(self) -> Path:
        return self._ctx.layout.artifacts_dir

    def _storage_path(self, storage_path: str) -> Path:
        candidate = self._root() / storage_path
        try:
            candidate.relative_to(self._root())
        except ValueError as exc:
            raise ArtifactURIError(f"Artifact outside artifacts dir: {storage_path!r}") from exc
        return os_path(candidate)

    # -- write -----------------------------------------------------------

    def create(
        self,
        session_id: str,
        namespace: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        summary: str = "",
        provenance: str = "",
        project_root: str = "",
        retention: str = RETENTION_SESSION,
    ) -> ArtifactRecord:
        if not _SEGMENT.match(namespace or ""):
            raise ArtifactURIError(f"Invalid artifact namespace: {namespace!r}")
        if not _SEGMENT.match(name or ""):
            raise ArtifactURIError(f"Invalid artifact name: {name!r}")
        if retention not in RETENTIONS:
            raise ArtifactURIError(f"Invalid retention {retention!r}; use one of {RETENTIONS}")
        digest = sha256(data).hexdigest()
        storage_path = f"{session_id.strip()}/{namespace}/{name}"
        target = self._storage_path(storage_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _set_apart(target)
        target.write_bytes(data)
        return self._save(
            session_id,
            namespace,
            name,
            storage_path,
            digest,
            len(data),
            content_type=content_type,
            summary=summary,
            provenance=provenance,
            project_root=project_root,
            retention=retention,
        )

    def create_from_file(
        self,
        session_id: str,
        namespace: str,
        name: str,
        source: Path,
        *,
        content_type: str = "application/octet-stream",
        summary: str = "",
        provenance: str = "",
        retention: str = RETENTION_SESSION,
    ) -> ArtifactRecord:
        """Un archivo grande entra sin pasar por memoria: se mueve y se hashea por bloques."""
        if not _SEGMENT.match(namespace or ""):
            raise ArtifactURIError(f"Invalid artifact namespace: {namespace!r}")
        if not _SEGMENT.match(name or ""):
            raise ArtifactURIError(f"Invalid artifact name: {name!r}")
        if retention not in RETENTIONS:
            raise ArtifactURIError(f"Invalid retention {retention!r}; use one of {RETENTIONS}")
        source = Path(source)
        if source.is_symlink() or not source.is_file():
            raise ArtifactURIError("create_from_file needs a regular file")
        digest = sha256()
        with source.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        size = source.stat().st_size
        storage_path = f"{session_id.strip()}/{namespace}/{name}"
        target = self._storage_path(storage_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _set_apart(target)
        shutil.move(str(source), str(target))
        return self._save(
            session_id,
            namespace,
            name,
            storage_path,
            digest.hexdigest(),
            size,
            content_type=content_type,
            summary=summary,
            provenance=provenance,
            project_root="",
            retention=retention,
        )

    def _save(
        self,
        session_id: str,
        namespace: str,
        name: str,
        storage_path: str,
        digest: str,
        size: int,
        *,
        content_type: str,
        summary: str,
        provenance: str,
        project_root: str,
        retention: str,
    ) -> ArtifactRecord:
        record = ArtifactRecord(
            id=name,
            session_ref=session_id.strip(),
            project_root=project_root,
            namespace=namespace,
            name=name,
            content_type=content_type,
            sha256=digest,
            byte_count=size,
            storage_path=storage_path,
            summary=summary,
            provenance=provenance,
            retention=retention,
            created_at=now_iso(self._ctx.clock),
        )
        self._ctx.db.execute(
            """
            INSERT INTO artifacts (
                id, session_ref, project_root, namespace, name, content_type,
                sha256, byte_count, storage_path, summary, provenance,
                retention, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (session_ref, namespace, id) DO UPDATE SET
                name = excluded.name,
                content_type = excluded.content_type,
                sha256 = excluded.sha256,
                byte_count = excluded.byte_count,
                storage_path = excluded.storage_path,
                summary = excluded.summary,
                provenance = excluded.provenance,
                retention = excluded.retention,
                created_at = excluded.created_at
            """,
            (
                record.id,
                record.session_ref,
                record.project_root,
                record.namespace,
                record.name,
                record.content_type,
                record.sha256,
                record.byte_count,
                record.storage_path,
                record.summary,
                record.provenance,
                record.retention,
                record.created_at,
            ),
        )
        return record

    def create_text(
        self,
        session_id: str,
        namespace: str,
        name: str,
        text: str,
        **kwargs: Any,
    ) -> ArtifactRecord:
        kwargs.setdefault("content_type", "text/plain")
        return self.create(session_id, namespace, name, text.encode("utf-8"), **kwargs)

    # -- read ------------------------------------------------------------

    def shown_uris(self) -> list[str]:
        """The artifacts that a conversation that still exists can show."""
        conversations = self._ctx.session_repo
        rows = self._ctx.db.query("SELECT session_ref, namespace, name FROM artifacts")
        there = {
            ref: conversations.conversation_of(ref) is not None
            for ref in {row["session_ref"] for row in rows}
        }
        return [
            f"{ARTIFACT_SCHEME}{row['session_ref']}/{row['namespace']}/{row['name']}"
            for row in rows
            if there[row["session_ref"]]
        ]

    def meta(self, uri: str) -> ArtifactRecord:
        session, namespace, name = parse_uri(uri)
        row = self._ctx.db.query_one(
            "SELECT * FROM artifacts WHERE session_ref = ? AND namespace = ? AND name = ?",
            (session, namespace, name),
        )
        if row is None:
            raise NotFoundError(f"Artifact not found: {uri}")
        return _record_from_row(row)

    def get(self, uri: str) -> bytes:
        record = self.meta(uri)
        return self._storage_path(record.storage_path).read_bytes()

    def read_text(self, uri: str, max_bytes: int = MAX_INLINE_BYTES) -> tuple[str, bool]:
        data = self.get(uri)
        truncated = len(data) > max_bytes
        return data[:max_bytes].decode("utf-8", errors="replace"), truncated

    def lines(
        self, uri: str, start_line: int = 0, end_line: int | None = None
    ) -> tuple[list[str], bool]:
        data = self.get(uri)
        all_lines = data.decode("utf-8", errors="replace").splitlines()
        total = len(all_lines)
        start = max(0, start_line)
        end = total if end_line is None else min(total, end_line)
        selected = all_lines[start:end]
        truncated = len(selected) != total
        return selected, truncated

    # -- discover --------------------------------------------------------

    def list(
        self,
        *,
        session_id: str | None = None,
        project_root: str | None = None,
        limit: int = 50,
    ) -> list[ArtifactRecord]:
        where: list[str] = []
        args: list[Any] = []
        if session_id is not None:
            where.append("session_ref = ?")
            args.append(session_id)
        if project_root is not None:
            where.append("project_root = ?")
            args.append(project_root)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = self._ctx.db.query(
            f"SELECT * FROM artifacts{clause} ORDER BY created_at DESC LIMIT ?",
            (*args, limit),
        )
        return [_record_from_row(row) for row in rows]

    def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Search by name/summary, then by bounded content scan.

        Metadata hits win; a full content scan (size-capped, bounded number
        of files) fills the remaining slots.
        """
        q = query.strip().lower()
        if not q:
            return []
        like = f"%{q}%"
        meta_rows = self._ctx.db.query(
            "SELECT * FROM artifacts WHERE name LIKE ? OR summary LIKE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (like, like, limit),
        )
        results: list[dict[str, Any]] = []
        for row in meta_rows:
            record = _record_from_row(row)
            results.append({**record.to_dict(), "matched": "metadata"})
            if len(results) >= limit:
                return results

        candidates = self._ctx.db.query(
            "SELECT * FROM artifacts "
            "WHERE byte_count <= ? AND name NOT LIKE ? AND summary NOT LIKE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (SEARCH_CONTENT_BYTES, like, like, limit * 10),
        )
        for row in candidates:
            record = _record_from_row(row)
            path = self._storage_path(record.storage_path)
            if not path.exists():
                continue
            try:
                if q not in path.read_bytes().decode("utf-8", errors="replace").lower():
                    continue
            except OSError:
                continue
            results.append({**record.to_dict(), "matched": "content"})
            if len(results) >= limit:
                break
        return results

    # -- maintenance -----------------------------------------------------

    def export(self, uri: str, dest: Path) -> Path:
        record = self.meta(uri)
        dest = dest.expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._storage_path(record.storage_path), dest)
        return dest

    def remove(self, uri: str) -> bool:
        try:
            record = self.meta(uri)
        except NotFoundError:
            return False
        path = self._storage_path(record.storage_path)
        if path.exists():
            path.unlink()
        self._ctx.db.execute(
            "DELETE FROM artifacts WHERE session_ref = ? AND namespace = ? AND name = ?",
            (record.session_ref, record.namespace, record.name),
        )
        _rmdir_quiet(path.parent)
        return True

    def gc(self, *, session_id: str | None = None) -> Removal:
        """Remove what is left of the sessions that no longer exist (or of that one):
        their artifacts, what describes those and their files with no row.

        Conservative: a subagent's are its session's, and stay while it exists;
        project/permanent retention always survives. A file open in another
        program stays, with its row, for the next time. So does a new folder of
        which nothing says whose it was: a branch gets its files before its row.
        """
        db, root, total = self._ctx.db, self._root(), Removal()

        @cache
        def gone(ref: str) -> bool:
            if session_id is not None and not f"{ref}-".startswith(f"{session_id}-"):
                return False
            return self._ctx.session_repo.conversation_of(ref) is None

        stay, named = set(), set()
        for row in db.query("SELECT * FROM artifacts"):
            record = _record_from_row(row)
            named.add(record.session_ref)
            if record.retention == RETENTION_SESSION and gone(record.session_ref):
                done = remove(self._storage_path(record.storage_path))
                if not done.left:
                    db.execute(
                        "DELETE FROM artifacts WHERE session_ref = ? AND namespace = ? "
                        "AND name = ?",
                        (record.session_ref, record.namespace, record.name),
                    )
                    total.removed += 1
                    continue
                total.add(done)
            stay.add(record.storage_path)
        # A branch of a deleted conversation still opens what its history names.
        stay |= named_outputs(db)
        for table in DESCRIBED_IN:
            for row in db.query(f"SELECT DISTINCT session_id AS ref FROM {table}"):
                named.add(row["ref"])
                if gone(row["ref"]):
                    db.execute(f"DELETE FROM {table} WHERE session_id = ?", (row["ref"],))

        def stays(path: str, info: os.stat_result) -> bool:
            return not is_folder(info) and Path(path).relative_to(root).as_posix() in stay

        for folder, info in inside(root):
            known = session_id is not None or folder.name in named
            if not known and time.time() - info.st_mtime < _BEING_MADE_S:
                continue
            if is_folder(info) and _CONVERSATION.fullmatch(folder.name) and gone(folder.name):
                total.add(remove(folder, keep=stays))
        return total


def named_outputs(db: Any, *, only: str = "", besides: str = "") -> set[str]:
    """The tool outputs that the history of a living conversation names, as paths of
    the store: of `only` that one, or, `besides` one, those that name another's.
    A branch copies the history of its source, so it names them too, however far
    down the line; one that came from no other names only its own, so a home with
    years of conversations is not read whole each time one is deleted."""
    found: set[str] = set()
    came_from_another = (
        "SELECT id FROM sessions WHERE forked_from IS NOT NULL OR parent_session_id IS NOT NULL"
    )
    for table, key, column in (
        ("session_messages", "session_id", "content"),
        ("session_messages", "session_id", "tool_calls_json"),
        ("sessions", "id", "compact_state_json"),
    ):
        sql = f"SELECT {column} AS said FROM {table} WHERE instr({column}, '/runtime/') AND "
        sql += f"{key} = ?" if only else f"{key} != ? AND {key} IN ({came_from_another})"
        for row in db.query(sql, (only or besides,)):
            found.update(f"{ref}/runtime/{name}" for ref, name in _OUTPUT.findall(row["said"]))
    return found


def _record_from_row(row: Any) -> ArtifactRecord:
    return ArtifactRecord(
        id=row["id"],
        session_ref=row["session_ref"],
        project_root=row["project_root"] or "",
        namespace=row["namespace"],
        name=row["name"],
        content_type=row["content_type"],
        sha256=row["sha256"],
        byte_count=row["byte_count"],
        storage_path=row["storage_path"],
        summary=row["summary"] or "",
        provenance=row["provenance"] or "",
        retention=row["retention"],
        created_at=row["created_at"],
    )


def _rmdir_quiet(path: Path) -> None:
    import contextlib

    with contextlib.suppress(OSError):
        path.rmdir()


__all__ = [
    "ARTIFACT_SCHEME",
    "ArtifactRecord",
    "ArtifactStore",
    "ArtifactURIError",
    "build_uri",
    "parse_uri",
]
