"""«In this chat» / «in this session» grants, kept with the conversation (plan 0.4.0 #56).

They lived in memory and were lost when the app or the Engine restarted. Now
each one is a row of `session_approval_grants`, read back when the
conversation runs again and deleted with it (foreign key cascade). The list
is the one the turn's ApprovalEngine appends to, so nothing else changes.

A person may take one back at any moment, also while a turn reads the list:
`SessionGrantRegistry.revoke` removes the row, the copies that conversations
opened from this one got of it, and the item from the lists in use. Another
process on the same home can only remove the row, so a list is checked against
the rows before it is used to judge (`SessionGrants.current`).
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from rinari.policy.approvals import ApprovalGrant, GrantScope

#: Where a grant came from: the owner answered it in the conversation, its
#: mother had it when it was opened, or it was approved with a scheduled task.
OWNER = "owner"
PARENT = "parent"
SCHEDULE = "schedule"

#: Grants of a conversation (one, or all) and the copies made from them, at any depth.
_WITH_COPIES = """
WITH RECURSIVE kept(id, origin) AS (
  SELECT id, id FROM session_approval_grants WHERE session_id = ? AND (? IS NULL OR id = ?)
  UNION
  SELECT copy.id, kept.origin FROM session_approval_grants AS copy
  JOIN kept ON copy.copied_from = kept.id
)
SELECT g.id, g.session_id, kept.origin, s.title FROM kept
JOIN session_approval_grants AS g ON g.id = kept.id
LEFT JOIN sessions AS s ON s.id = g.session_id
ORDER BY g.id
"""


def _grant(row: Any) -> ApprovalGrant:
    return ApprovalGrant(
        capability=row["capability"],
        scope=GrantScope.SESSION,
        target=row["target"],
        session_id=row["session_id"],
        project_id=row["project_id"],
        granted_at=row["granted_at"],
        rule_id=row["rule_id"],
        grant_id=str(row["id"]),
        source=row["source"],
        copied_from=str(row["copied_from"]) if row["copied_from"] is not None else None,
    )


def stored_grants(db: Any, session_id: str) -> list[ApprovalGrant]:
    """What a conversation has been allowed, oldest first."""
    rows = db.query(
        "SELECT * FROM session_approval_grants WHERE session_id = ? ORDER BY id", (session_id,)
    )
    return [_grant(row) for row in rows]


def copies(db: Any, session_id: str) -> dict[str, list[dict[str, str]]]:
    """The copies that conversations opened from this one got, by the grant they are of."""
    found: dict[str, list[dict[str, str]]] = {}
    for row in db.query(_WITH_COPIES, (session_id, None, None)):
        if row["id"] != row["origin"]:
            found.setdefault(str(row["origin"]), []).append(
                {"id": str(row["id"]), "session_id": row["session_id"], "title": row["title"] or ""}
            )
    return found


def hand_on_copies(db: Any, session_id: str) -> None:
    """Before the rows of a deleted conversation go: a copy made from one of
    its grants now says which grant that one was a copy of, so taking the first
    one back still reaches it. In the same transaction as the deletion."""
    db.execute(
        "UPDATE session_approval_grants SET copied_from = ("
        "SELECT gone.copied_from FROM session_approval_grants AS gone "
        "WHERE gone.id = session_approval_grants.copied_from) "
        "WHERE copied_from IN (SELECT id FROM session_approval_grants WHERE session_id = ?)",
        (session_id,),
    )


class SessionGrants(list):
    """The grants of one conversation. Its turn reads and adds to them while
    another thread may take one back: a change is made under one lock, and a
    reader goes over a copy (`list(grants)`)."""

    def __init__(self, db: Any, session_id: str) -> None:
        super().__init__()
        self._db = db
        self._session_id = session_id
        self._lock = threading.RLock()
        with contextlib.suppress(sqlite3.Error):
            super().extend(stored_grants(db, session_id))

    def append(self, grant: ApprovalGrant) -> ApprovalGrant:  # type: ignore[override]
        """Keep it, and return it as it was kept. The same one twice (two agents
        asked for it at once and both were answered) is kept once: taking it
        back must not leave the other."""
        with self._lock:
            if grant.scope is GrantScope.SESSION and grant.session_id == self._session_id:
                for kept in self:
                    if _same(kept, grant):
                        return kept
                grant = self._saved(grant)
            super().append(grant)
            return grant

    def _saved(self, grant: ApprovalGrant) -> ApprovalGrant:
        granted_at = grant.granted_at or datetime.now(UTC).isoformat(timespec="seconds")
        source = grant.source or OWNER
        try:
            cursor = self._db.execute(
                "INSERT INTO session_approval_grants "
                "(session_id, capability, rule_id, target, project_id, granted_at, source, "
                "copied_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._session_id,
                    grant.capability,
                    grant.rule_id,
                    grant.target,
                    grant.project_id,
                    granted_at,
                    source,
                    grant.copied_from,
                ),
            )
        except sqlite3.Error:
            # A conversation that is not stored (a remote peer) keeps it in memory.
            return grant
        return replace(grant, grant_id=str(cursor.lastrowid), granted_at=granted_at, source=source)

    def current(self) -> list[ApprovalGrant]:
        """The ones that still stand, to judge a call with. Another process on
        the same home may have taken one back, and only its row says so. One
        that could not be stored has no row to lose, and a database that cannot
        be read says nothing: the list stays as it is."""
        with self._lock:
            stored = {kept.grant_id for kept in self if kept.grant_id is not None}
            if stored:
                with contextlib.suppress(sqlite3.Error):
                    rows = self._db.query(
                        "SELECT id FROM session_approval_grants WHERE session_id = ?",
                        (self._session_id,),
                    )
                    self.drop(stored - {str(row["id"]) for row in rows})
            return list(self)

    def clear(self) -> None:
        with self._lock:
            super().clear()

    def rebind(self, grant: ApprovalGrant, bound: ApprovalGrant) -> None:
        """Keep `bound` (the same grant with its new target) in place of `grant`."""
        with self._lock:
            for index, kept in enumerate(self):
                if kept is grant:
                    super().__setitem__(index, bound)
                    break
            if grant.grant_id is None:
                return
            with contextlib.suppress(sqlite3.Error, ValueError):
                self._db.execute(
                    "UPDATE session_approval_grants SET target = ? WHERE id = ? AND session_id = ?",
                    (bound.target, int(grant.grant_id), self._session_id),
                )

    def drop(self, grant_ids: set[str]) -> None:
        """Take those out of the list a turn may be reading."""
        with self._lock:
            self[:] = [kept for kept in self if kept.grant_id not in grant_ids]


def _same(kept: ApprovalGrant, grant: ApprovalGrant) -> bool:
    return (kept.capability, kept.rule_id, kept.target, kept.scope) == (
        grant.capability,
        grant.rule_id,
        grant.target,
        grant.scope,
    )


class SessionGrantRegistry:
    """One grant list per conversation, shared by every turn that runs in it.

    The turn's ApprovalEngine appends to the list it is given, so a session
    keeps the same object for as long as the Engine runs; `forget` drops the
    cached copy when the rows changed underneath (a child inherits its
    mother's grants by inserting rows). `revoke` never drops it: a running
    turn would go on with the list it has.
    """

    def __init__(self, db: Any) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._lists: dict[str, SessionGrants] = {}

    def for_session(self, session_id: str) -> SessionGrants:
        with self._lock:
            grants = self._lists.get(session_id)
            if grants is None:
                grants = self._lists[session_id] = SessionGrants(self._db, session_id)
            return grants

    def forget(self, session_id: str) -> None:
        with self._lock:
            self._lists.pop(session_id, None)

    def revoke(self, session_id: str, grant_id: str | None = None) -> dict[str, list[str]]:
        """Take back one grant of a conversation, or all of them, and the copies
        made from what goes. Returns the ids that went, by conversation: nothing
        when it was already taken back or is another conversation's.

        In force when this returns: the next call of a turn that is running, in
        this conversation or in one with a copy, is judged without it.
        """
        if grant_id is not None and not (grant_id.isascii() and grant_id.isdigit()):
            return {}
        number = int(grant_id) if grant_id is not None else None
        gone: dict[str, list[str]] = {}
        with self._lock:
            # One transaction with the copying of a child being opened now: it
            # gets the grant before this, and loses it here, or never gets it.
            with self._db.transaction():
                rows = self._db.query(_WITH_COPIES, (session_id, number, number))
                self._db.executemany(
                    "DELETE FROM session_approval_grants WHERE id = ?",
                    [(row["id"],) for row in rows],
                )
            for row in rows:
                gone.setdefault(row["session_id"], []).append(str(row["id"]))
            for holder, ids in gone.items():
                if holder in self._lists:
                    self._lists[holder].drop(set(ids))
            if grant_id is None and session_id in self._lists:
                # Also what another process already removed, and what was never stored.
                self._lists[session_id].clear()
        return gone
