"""`session.list {query}`: a conversation outside the page a client loaded is found."""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import chain

import pytest

from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.storage.records import SessionMessageRecord
from tests.unit import test_session_delete as deletion
from tests.unit.test_session_delete import _call

services, server = deletion.services, deletion.server


@pytest.fixture
def add(services, server):
    """Add a conversation with that title; each one is older than the one before."""
    first = _call(server, "session.create", {"chat": True})["result"]["session"]["id"]
    model = services.sessions.show(first)
    services.ctx.db.execute("DELETE FROM sessions")
    count = 0

    def add(title: str, **more) -> str:
        nonlocal count
        count += 1
        at = f"2026-12-23T10:00:00.{999 - count:03d}Z"
        record = replace(
            model, id=services.ctx.ids.new("ses"), title=title, last_active_at=at, **more
        )
        services.ctx.session_repo.insert(record)
        return record.id

    return add


def _found(server, query: str, **more) -> list[str]:
    return [
        s["id"]
        for s in _call(server, "session.list", {"query": query, **more})["result"]["sessions"]
    ]


@pytest.mark.parametrize(
    ("title", "query"),
    [
        ("Revisión del PRESUPUESTO anual", "anual  revision"),
        ("Привет, мир", "МИР привет"),
        ("Große Straße", "strasse grosse"),
        ("Łódź, Đà Nẵng", "da nang lodz"),
        ("IŞIK / Cœur", "\u0131ş\u0131k COEUR"),
        ("\uff37IDE \U0001d401old", "bold wide"),
        ("データの分析", "分析"),
        ("notes", "NOTES"),
    ],
)
def test_its_title_is_found_in_any_language(title, query, server, add) -> None:
    add("another")
    wanted = add(title)
    assert _found(server, query) == [wanted]
    assert _found(server, f"{query} missing") == []


def test_its_project_and_its_folder_are_found_by_their_own_names(
    services, server, add, tmp_path
) -> None:
    root = tmp_path / "shop" / "web-2026"
    root.mkdir(parents=True)
    project = services.projects.upsert(root)
    services.ctx.db.execute("UPDATE projects SET name = 'Tienda Ñandú' WHERE id = ?", (project.id,))
    of_project = add("one", kind="PROJECT", project_id=project.id, project_root_snapshot=str(root))
    in_folder = add("two", current_cwd=str(root / "api_docs"))
    for query, found in (
        ("nandu", [of_project]),
        ("web one", [of_project]),
        ("api_docs", [in_folder]),
        # Not by the folders above it, nor by the one that the Engine made for a chat.
        ("shop", []),
        ("chat_", []),
        ("%", []),
    ):
        assert _found(server, query) == found, query


def test_the_messages_are_not_searched(services, server, add) -> None:
    session_id = add("one")
    said = SessionMessageRecord(
        id="m1", session_id=session_id, seq=0, role="user", content="secret"
    )
    services.ctx.message_repo.append_many(session_id, [said])
    assert _found(server, "secret") == []


def test_one_far_from_the_first_page_is_found_with_the_same_filters_and_cursor(server, add) -> None:
    ids = {state: [] for state in ("archived", "active")}
    for state in ids:
        ids[state] = [add(f"report {n}", state=state) for n in range(60)]
        add(f"other {state}", state=state)
    wanted = add("Report of the year")

    assert _found(server, "year report", limit=5) == [wanted]
    assert _found(server, "report", limit=500, state="archived") == ids["archived"]
    assert len(_found(server, "report", limit=500, include_closed=True)) == 121
    # The latest ones are archived: a page of them alone said that there was nothing.
    pages, cursor = [], None
    while not pages or cursor:
        params = {"query": "report", "limit": 25, "cursor": cursor}
        page = _call(server, "session.list", params)["result"]
        pages.append([s["id"] for s in page["sessions"]])
        cursor = page["next_cursor"]
    assert [len(page) for page in pages] == [25, 25, 11]
    assert [*chain(*pages)] == [*ids["active"], wanted]


@pytest.mark.parametrize("query", [None, "", "  "])
def test_no_words_is_no_search(query, server, add) -> None:
    session_id = add("one")
    assert _found(server, query) == [session_id]


@pytest.mark.parametrize("query", [3, ["a"], "x" * 501])
def test_what_is_not_a_search_is_refused(query, server) -> None:
    assert _call(server, "session.list", {"query": query})["error"]["code"] == "INVALID_PARAMS"
    assert json.dumps(CAPABILITIES["session_list_query_v1"]) == "true"
