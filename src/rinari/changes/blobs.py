"""Private content-addressed snapshots used only by conflict-safe undo."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rinari.shared.removal import Removal, remove


class ChangeBlobStore:
    def __init__(self, root: Path) -> None:
        self.root = (root / "change-blobs").resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        target = self._target(digest)
        if target.is_file():
            return digest
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="snapshot-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return digest

    def has(self, reference: str) -> bool:
        return self._target(reference).is_file()

    def read(self, reference: str) -> bytes:
        content = self._target(reference).read_bytes()
        if hashlib.sha256(content).hexdigest() != reference:
            raise OSError("Private change snapshot failed integrity validation")
        return content

    def drop_unnamed(
        self, db: Any, digests: Sequence[str], until: float | None = None
    ) -> tuple[Removal, list[str]]:
        """Remove those that no change refers to. What it did, and the ones still there."""
        total, left = Removal(), []
        for start in range(0, len(digests), 500):
            batch = digests[start : start + 500]
            # Under the write lock: a tool that ends now either has its changes in
            # before this looks, or finds after it that its copy is gone and makes
            # it again (`TurnChangeTracker.after_tool`).
            with db.transaction():
                rows = db.query(
                    "SELECT DISTINCT before_blob_ref AS copy FROM turn_changed_files "
                    f"WHERE before_blob_ref IN ({', '.join('?' for _ in batch)})",
                    batch,
                )
                for digest in set(batch) - {row["copy"] for row in rows}:
                    done = remove(self._target(digest), until=until)
                    total.add(done)
                    if done.left:
                        left.append(digest)
        return total, left

    def _target(self, digest: str) -> Path:
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("Invalid change blob reference")
        target = (self.root / digest[:2] / digest).resolve()
        if self.root != target and self.root not in target.parents:
            raise ValueError("Change blob escaped private root")
        return target
