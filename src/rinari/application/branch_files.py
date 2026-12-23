"""What a branch needs so that the messages it copies still open what they show
(`SessionService.fork`).

They name their files by the conversation they were said in: `artifact://<source>/…`, or
the path of its folder in the store. Only the source opens those, and they go with it. So
each one that a copied message names is linked into the branch's own folder and named
there: one file on disk with a name in each conversation, that goes with the last of them.

What the source showed or changed in other places stays where it is. The branch says in
its first event that it may open it, as the source knows by the events of its turns.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from rinari.application.context import AppContext
from rinari.artifacts.store import ARTIFACT_SCHEME, os_path
from rinari.shared.removal import remove
from rinari.storage.records import SessionMessageRecord, SessionRecord

#: The first event of a branch: where it comes from, and what it may open (`opens`).
EVENT_SESSION_FORKED = "SessionForked"

#: The documents of a conversation: a table, and how its ids start. The messages name a
#: version by its id, which is of one conversation.
_DOCUMENTS = {"document_revisions": "rev", "document_datasets": "ds"}

#: What may follow the name of a folder, in an address and in a path.
_IN_ADDRESS = re.compile(r"[\w./-]*")
_IN_PATH = re.compile(r'[^"<>|?*\r\n\t]*')
_LONGEST = 1024
_SEPARATORS = re.compile(r"[\\/]+")
#: Where the name of a file may end, when the sentence goes on after it.
_ENDS = re.compile(r"[\s'`)\]},;:#]")
#: A letter as JSON writes it where it keeps to ASCII.
_ESCAPED = re.compile(r"\\+u([0-9a-fA-F]{4})")


def _letters(said: str) -> str:
    """The same words with their escaped letters (`_ESCAPED`) as they are."""
    said = _ESCAPED.sub(lambda letter: chr(int(letter[1], 16)), said)
    return said.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


class BranchFiles:
    """The copies of what a branch takes, and the files that they name."""

    def __init__(
        self,
        ctx: AppContext,
        source: SessionRecord,
        target: str,
        ids: Mapping[str, str],
        until: str | None = None,
    ) -> None:
        """`ids`: the new id of each message and turn that it takes. `until`: when the
        first turn that it does not take began."""
        self._ctx = ctx
        self._source = source
        self._target = target
        self._root = ctx.layout.artifacts_dir
        #: The files of the store that it has, with the one that each was, and their rows.
        self._taken: dict[str, str] = {}
        self._artifacts: list[dict[str, Any]] = []
        self._pins = self._made("context_pins", "session_ref", until)
        self._documents = {table: self._made(table, "session_id", until) for table in _DOCUMENTS}
        self._ids = dict(ids)
        for table, prefix in _DOCUMENTS.items():
            self._ids.update((row["id"], ctx.ids.new(prefix)) for row in self._documents[table])
        owners = "|".join(re.escape(name) for name in self._line())
        kinds = "|".join(("msg", "turn", *_DOCUMENTS.values()))
        self._said = re.compile(
            rf"(?P<lead>{ARTIFACT_SCHEME}|artifacts[\\/]+)(?P<owner>{owners})(?P<agent>(?:-\w+)*)"
            rf"(?![\w-])|\b(?:{kinds})_\w+(?![\w-]|\.\w)"
        )

    def __enter__(self) -> BranchFiles:
        return self

    def __exit__(self, failed: type[BaseException] | None, *_: object) -> None:
        if failed is not None:  # There is no branch: neither are its files.
            for folder in {place.partition("/")[0] for place in self._taken}:
                remove(self._root / folder)

    def _made(self, table: str, owner: str, until: str | None) -> list[dict[str, Any]]:
        rows = self._ctx.db.query(
            f"SELECT * FROM {table} WHERE {owner} = ? AND (? IS NULL OR created_at < ?) "
            "ORDER BY created_at",
            (self._source.id, until, until),
        )
        return [dict(row) for row in rows]

    def _line(self) -> list[str]:
        """The source and what it branched from: a branch made before 0.4.6 names its
        files by the conversation that it was copied from."""
        names = [self._source.id]
        parent = self._source.forked_from
        while parent and parent not in names:
            names.append(parent)
            record = self._ctx.session_repo.get(parent)
            parent = record.forked_from if record is not None else None
        return names

    # -- what is said ---------------------------------------------------------------

    def text(self, said: str) -> str:
        """The same words, with the branch's files and ids in place of the source's."""
        return self._said.sub(self._own, said)

    def value(self, said: Any) -> Any:
        if isinstance(said, str):
            return self._ids.get(said) or self.text(said)
        if isinstance(said, dict):
            return {key: self.value(item) for key, item in said.items()}
        if isinstance(said, list | tuple):
            return [self.value(item) for item in said]
        return said

    def _own(self, said: re.Match[str]) -> str:
        if said["owner"] is None:
            return self._ids.get(said[0], said[0])
        address = said["lead"] == ARTIFACT_SCHEME
        shape = _IN_ADDRESS if address else _IN_PATH
        found = shape.match(said.string, said.end(), said.end() + _LONGEST)
        after = found[0] if found else ""
        folder, here = said["owner"] + said["agent"], self._target + said["agent"]
        name = self._named(folder, after) or self._named(folder, _letters(after))
        # Of a file that is gone, an address is the branch's all the same; its path
        # still says where it was.
        ours = self._link(folder, name, here) if name else address
        return said["lead"] + here if ours else said[0]

    def message(self, record: SessionMessageRecord) -> SessionMessageRecord:
        """The copy of a message: the whole of it."""
        continuation = record.continuation
        if continuation and self.value(continuation) != continuation:
            # Signed blocks go back to the provider as they are or not at all: without
            # them the call is made again from `tool_calls`.
            continuation = None
        copy = replace(
            record,
            id=self._ids[record.id],
            session_id=self._target,
            seq=0,
            turn_id=self._ids.get(record.turn_id or ""),
            content=record.content and self.text(record.content),
            display_content=record.display_content and self.text(record.display_content),
            tool_calls=self.value(record.tool_calls),
            images=self.value(record.images),
            attachments=self.value(record.attachments),
            origin=self.value(record.origin),
            continuation=continuation,
        )
        if record.images:
            self._link_observations(record, copy)
        return copy

    def summary(self, state: dict[str, Any] | None) -> dict[str, Any] | None:
        """The compacted summary, over the copies. What was checked and approved was so
        in the source."""
        if not state:
            return state
        unchecked = {k: v for k, v in state.items() if k not in ("validations", "approvals")}
        return self.value(unchecked)

    # -- the files ------------------------------------------------------------------

    def _named(self, folder: str, after: str) -> str | None:
        """The file of that folder that the words after its name say, whatever the
        slashes are: a tool's result has them escaped, one inside another twice."""
        place = ""
        for part in filter(None, _SEPARATORS.split(after)):
            if part == "..":
                return None
            if os_path(self._root / folder / place / part).is_dir():
                place += f"{part}/"
                continue
            ends = [len(part), *(end.start() for end in reversed([*_ENDS.finditer(part)]))]
            for name in (part[:end].rstrip(" .") for end in ends):
                path = os_path(self._root / folder / place / name)
                if name and path.is_file() and not path.is_symlink():
                    return place + name
            return None
        return None

    def _link(self, folder: str, name: str, here: str, new: str | None = None) -> bool:
        """Give that file of the store a name in the folder `here`: the same one, or
        `new`. No, if another has it."""
        new = new or name
        stored, place = f"{folder}/{name}", f"{here}/{new}"
        if place in self._taken:
            return self._taken[place] == stored
        source, target = os_path(self._root / stored), os_path(self._root / place)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)  # A disk without links.
        self._taken[place] = stored
        namespace, _, known = name.partition("/")
        row = self._ctx.db.query_one(
            "SELECT * FROM artifacts WHERE session_ref = ? AND namespace = ? AND id = ?",
            (folder, namespace, known),
        )
        if row is not None:
            known = new.partition("/")[2]
            named = {"session_ref": here, "id": known, "name": known, "storage_path": place}
            self._artifacts.append(dict(row) | named)
        return True

    def _link_observations(self, record: Any, copy: Any) -> None:
        """What another model saw in the pictures of a message, for one that sees none:
        it is kept by their addresses, which are others here."""
        from rinari.application.vision import observation_origin

        was, now = (
            f"vision-{observation_origin(m, [(i['uri'], i['sha256']) for i in m.images])}-"
            for m in (record, copy)
        )
        for row in self._ctx.db.query(
            "SELECT name FROM artifacts WHERE session_ref = ? AND namespace = 'derived' "
            "AND substr(name, 1, ?) = ?",
            (self._source.id, len(was), was),
        ):
            name = f"derived/{row['name']}"
            if os_path(self._root / self._source.id / name).is_file():
                new = f"derived/{now}{row['name'].removeprefix(was)}"
                self._link(self._source.id, name, self._target, new)

    def opens(self, messages: Sequence[SessionMessageRecord]) -> dict[str, Any]:
        """What the source opens by the events of the turns that came with `messages`:
        `items`, the files it showed to the owner (as in `file.presented`) or changed out
        of its folder, and `turns`, those that worked in each folder."""
        presented, folders = "file.presented", {"SessionPromotedToProject": "project_root"}
        folders["session.moved"] = "cwd"
        items: list[dict[str, Any]] = []
        worked: dict[str, str] = {}
        moves = [("", self._source.created_cwd)]
        for event in self._ctx.event_repo.list(
            self._source.id, types=[EVENT_SESSION_FORKED, presented, *folders]
        ):
            said = event.payload
            if event.type in folders:
                moves.append((event.created_at, said.get(folders[event.type]) or moves[-1][1]))
                continue
            for folder, turns in (said.get("turns") or {}).items():
                worked.update(dict.fromkeys(turns, folder))
            shown_in = said.get("turn_id") or event.turn_id
            items += [{"turn_id": shown_in, **item} for item in said.get("items") or []]
        for message in messages:
            if message.turn_id and message.turn_id not in worked:
                # It cannot move while a turn runs.
                before = [folder for at, folder in moves if at <= message.created_at]
                worked[message.turn_id] = before[-1]
        changed: dict[str, dict[str, Any]] = {}
        for changeset in self._ctx.turn_change_repo.list_by_session(self._source.id):
            for row in changeset["files"] if changeset["turn_id"] in self._ids else ():
                changed[str(row["absolute_path"])] = row | {"turn_id": changeset["turn_id"]}
        here = Path(self._source.current_cwd)
        items += [
            {"turn_id": row["turn_id"], "path": path}
            for path, row in changed.items()
            if row["after_exists"] and not Path(path).is_relative_to(here)
        ]
        turns: dict[str, list[str]] = {}
        for turn, folder in worked.items():
            if turn in self._ids:
                turns.setdefault(folder, []).append(self._ids[turn])
        return {
            "items": [
                {"path": self.value(item["path"]), "turn_id": self._ids[item["turn_id"]]}
                for item in items
                if item.get("path") and item["turn_id"] in self._ids
            ],
            "turns": turns,
        }

    # -- the end --------------------------------------------------------------------

    def save(self) -> None:
        """Its documents, its pins and the rows of its files, in the transaction that
        makes the branch."""
        mine = {"session_id": self._target}
        rows = {t: [self.value(row) | mine for row in made] for t, made in self._documents.items()}
        for row in rows["document_revisions"]:
            # The bytes are the same; that somebody checked them was in the source.
            row.update(state="draft", report_json=None)
        rows["context_pins"] = [self.value(p) | {"session_ref": self._target} for p in self._pins]
        rows["artifacts"] = self._artifacts
        for table, some in rows.items():
            for row in some:
                self._ctx.db.execute(
                    f"INSERT OR IGNORE INTO {table} ({', '.join(row)}) "
                    f"VALUES ({', '.join('?' for _ in row)})",
                    list(row.values()),
                )


__all__ = ["EVENT_SESSION_FORKED", "BranchFiles"]
