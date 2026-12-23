"""What a search says of a connector: the ones a request names, and what a large
one has. Made-up connectors and tools; no server, no network."""

from __future__ import annotations

import itertools
import json
import random
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rinari.capability_search import capability_search_tool, search_capabilities
from rinari.connector_search import asked_of, families
from rinari.mcp.adapter import mcp_tool_definitions
from rinari.mcp.client import McpToolInfo
from rinari.mcp.permissions import stored_permissions, with_tool_setting
from rinari.policy.engine import PermissionProfile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.tools.catalog import builtin_catalog
from rinari.tools.definition import ToolContext
from rinari.tools.exposure import ToolExposure
from rinari.tools.registry import ToolRegistry


class Conversation:
    """The native tools and some made-up connectors, by the names of their tools."""

    def __init__(self, tmp_path, skills=(), blocked=(), mcp=None, **connectors) -> None:
        self.registry = builtin_catalog()
        permissions = stored_permissions(None)
        for name in blocked:
            permissions = with_tool_setting(permissions, name, decision="deny")
        for server, tools in connectors.items():
            described = tools if isinstance(tools, dict) else dict.fromkeys(tools, "Does it.")
            infos = [McpToolInfo(name, said, {}, {}) for name, said in described.items()]
            called = server.replace("_", " ")
            self.registry.register_all(mcp_tool_definitions(called, infos, permissions))
        self.ctx = ToolContext(
            session_id="s-connectors",
            kind="CHAT",
            cwd=tmp_path,
            project_root=None,
            user_home=tmp_path,
            profile=PermissionProfile.WORKSPACE,
            sandbox=FilesystemSandbox(read_root=tmp_path, write_roots=(tmp_path,)),
            limits=ProcessLimits(),
            artifact_root=tmp_path / "artifacts",
            clock=FakeClock(),
            exposure=ToolExposure(),
            browser=object(),
            mcp=mcp,
        )
        self.registry.context = self.ctx
        self.tool = capability_search_tool(self.registry, skills=lambda: list(skills))

    def search(self, query: str, **arguments) -> dict:
        return self.tool.handler({"query": query, **arguments}, self.ctx).data


def _names(data: dict) -> list[str]:
    return [row["name"] for row in data["results"]]


def crawl(search, start: str) -> tuple[set[str], dict[str, dict]]:
    """The tools seen from one search by doing only what each answer says."""
    seen: set[str] = set()
    answers: dict[str, dict] = {}
    queue = [start]
    while queue:
        query = queue.pop()
        assert query not in answers, f"{query!r} led back to itself"
        data = answers[query] = search(query)
        said = data["guidance"]
        seen |= set(_names(data))
        if data.get("names"):
            prefix = re.search(r"exact name of one, (\S*)<name>,", said)[1]
            seen |= {prefix + name for name in data["names"]}
        for family in data.get("families", ()):
            template = re.search(r'Search "([^"]+)" for all of a family', said)[1]
            queue.append(template.replace("<family>", family["family"]))
        queue += re.findall(r'search "([^"]+)" to go on', said)
    return seen, answers


def _made_up_names(seed: int, count: int) -> list[str]:
    """Names of two or three words, some words in one of them and some in fifty."""
    chance = random.Random(seed)
    made = ["".join(part) for part in itertools.product(("ba", "ce", "di", "fo", "gu"), repeat=3)]
    verbs, things = made[:6], made[6:60] + [f"{word}s" for word in made[6:30]] + ["for", "the"]
    names: set[str] = set()
    while len(names) < count:
        parts = [chance.choice(verbs), *chance.sample(things, chance.choice((1, 1, 2)))]
        names.add("_".join(parts) if chance.random() < 0.8 else "_".join(reversed(parts)))
    return sorted(names)


@pytest.mark.parametrize(("seed", "count"), [(1, 30), (2, 130), (3, 420)])
def test_every_tool_of_a_large_connector_is_reached_from_its_name(tmp_path, seed, count) -> None:
    """Ten of them by the alphabet, and nothing told that there were more."""
    names = _made_up_names(seed, count)
    talk = Conversation(tmp_path, Depot=names)
    seen, answers = crawl(talk.search, "Depot")
    assert {f"mcp.Depot.{name}" for name in names} <= seen
    assert max(len(json.dumps(data).encode()) for data in answers.values()) < 5_000


def test_a_word_that_says_nothing_anywhere_says_nothing_in_a_connector(tmp_path) -> None:
    """Few of its tools say «the», so it was told as what the best one lacks."""
    tools = ["send_message", "list_channels", "list_people", "add_reaction"]
    talk = Conversation(tmp_path, Lantern=tools)
    data = talk.search("send the message in lantern")
    assert data["guidance"].startswith("Best match: mcp.Lantern.send_message.")
    data = talk.search("send the invoice in lantern")
    assert "Closest match: mcp.Lantern.send_message, which says nothing of" in data["guidance"]
    assert "«invoice»" in data["guidance"] and "«the»" not in data["guidance"]


def test_a_large_connector_is_shown_by_families_with_how_many_there_are(tmp_path) -> None:
    # Eleven things: each verb is in more names than an answer lists.
    things = ["parcel", "driver", "route", "refund", "label", "pallet", "truck", "claim"]
    things += ["zone", "badge", "toll"]
    names = [f"{verb}_{thing}s" for thing in things for verb in ("list", "add", "drop")]
    names += ["track_parcel", "ping"]
    talk = Conversation(tmp_path, blocked=["track_parcel"], Courier=names)
    data = talk.search("courier")
    assert data["results"] == [] and data["matched"] is True
    shown = {row["family"]: row for row in data["families"]}
    assert shown["parcel"]["tools"] == 4 and len(shown["parcel"]["such_as"]) == 2
    # The one the others do not let guess would go first, but the owner blocked it.
    assert "track_parcel" not in shown["parcel"]["such_as"]
    assert shown["drivers"] == {
        "family": "drivers",
        "tools": 3,
        "such_as": ["add_drivers", "drop_drivers"],
    }
    assert data["names"] == ["ping"]
    assert "mcp.Courier has 35 tools." in data["guidance"]
    # A family comes whole, with what stops the one that cannot run.
    rows = {row["name"]: row for row in talk.search("mcp.Courier parcel")["results"]}
    assert len(rows) == 4 and rows["mcp.Courier.track_parcel"]["available"] is False


def test_a_small_connector_comes_whole(tmp_path) -> None:
    talk = Conversation(tmp_path, Ledger=["add_entry", "drop_entry", "list_entries", "close_year"])
    data = talk.search("ledger")
    assert len(data["results"]) == 4 and "families" not in data
    assert not any("how_to_call" in row for row in data["results"])
    # Two or three come with their cards: nothing else to search.
    few = Conversation(tmp_path, Ledger=["add_entry", "list_entries"]).search("ledger")
    assert all("how_to_call" in row for row in few["results"]) and len(few["results"]) == 2


@pytest.mark.parametrize(
    "query",
    [
        "Desk Flow add ticket",
        "deskflow add ticket",
        "DeskFlow add ticket",
        "desk-flow: add ticket",
        "mcp.DeskFlow add ticket",
        "mcp_deskflow add ticket",
        "mcp.DeskFlow.add_tickets",
    ],
)
def test_a_request_that_names_a_connector_is_answered_inside_it(tmp_path, query) -> None:
    others = ["add_ticket", "list_tickets", "add_ticket_note"]
    own = ["add_ticket", "add_person", "list_tickets", "list_people", "drop_ticket"]
    talk = Conversation(tmp_path, DeskFlow=own, Counter=others)
    data = talk.search(query)
    assert _names(data)[0] == "mcp.DeskFlow.add_ticket"
    assert all(name.startswith("mcp.DeskFlow.") for name in _names(data))
    assert "Searched only in mcp.DeskFlow: that name alone lists all it has." in data["guidance"]
    # The door reads a wrong name with it.
    assert search_capabilities(talk.registry, query)[0]["name"] == "mcp.DeskFlow.add_ticket"


def test_more_matches_than_an_answer_shows_are_given_by_name(tmp_path) -> None:
    names = [f"list_{word}" for word in _made_up_names(4, 60)]
    talk = Conversation(tmp_path, Depot=[*names, "ping"])
    seen, answers = crawl(talk.search, "mcp.Depot list")
    assert {f"mcp.Depot.{name}" for name in names} <= seen
    assert "mcp.Depot.ping" not in seen and len(answers) == 2


def test_a_name_that_is_an_ordinary_word_is_still_that_word(tmp_path) -> None:
    """With a connector called Browser, a request about the browser is what it was."""
    talk = Conversation(tmp_path, Browser=["open_tab", "list_tabs"])
    assert "browser.screenshot" in _names(talk.search("browser screenshot"))
    # What its tools are called by names it, and nothing else.
    assert _names(talk.search("mcp.Browser")) == ["mcp.Browser.list_tabs", "mcp.Browser.open_tab"]


def test_the_longest_name_is_the_one_that_is_named(tmp_path) -> None:
    talk = Conversation(tmp_path, Depot=["add_item"], Depot_Admin=["add_person"])
    assert _names(talk.search("depot admin add")) == ["mcp.Depot_Admin.add_person"]
    assert _names(talk.search("depot add")) == ["mcp.Depot.add_item"]


def test_a_connector_without_what_is_asked_says_so_and_what_it_has(tmp_path) -> None:
    own = _made_up_names(5, 30)
    talk = Conversation(tmp_path, Depot=own)
    data = talk.search("depot refunds")
    assert data["matched"] is False and data["families"]
    assert data["guidance"].startswith("Nothing in mcp.Depot says «refunds».")
    # Its name was only a word of a request that something else answers.
    data = talk.search("take a screenshot of the depot page in the browser")
    assert "browser.screenshot" in _names(data)[:3] and "families" not in data
    assert "Nothing in mcp.Depot says it." in data["guidance"]


def test_a_skill_for_a_connector_is_found_with_it(tmp_path) -> None:
    skills = [
        {"name": "month-end", "description": "Close the month in Depot.", "available": True},
        {"name": "words", "description": "Close a text with a summary.", "available": True},
    ]
    talk = Conversation(tmp_path, skills=skills, Depot=_made_up_names(6, 20))
    data = talk.search("depot close the month")
    assert [row["name"] for row in data["skills"]] == ["month-end"]
    assert "activate 'month-end'" in data["guidance"]


def test_a_connector_the_mode_refuses_says_it_once(tmp_path) -> None:
    talk = Conversation(tmp_path, Depot=_made_up_names(7, 40))
    talk.ctx = replace(talk.ctx, profile=PermissionProfile.READ_ONLY)
    data = talk.search("depot")
    assert all(row["available"] is False for row in data["families"])
    assert data["guidance"].count("read-only") == 1
    assert "None of them can be called here." in data["guidance"]


def test_the_name_of_a_connector_gives_all_that_its_server_says(tmp_path) -> None:
    note = "Close the month before the reports. " * 30
    row = {"name": "Depot", "status": "connected", "instructions": note, "title": "Stock"}
    service = SimpleNamespace(connectors_for=lambda _registry: [row], show=lambda *_name: None)
    talk = Conversation(tmp_path, mcp=service, Depot=["add_item", "drop_item", "a_b", "c_d"])
    said = talk.search("depot")["about"]
    assert "What it is for (from the server, not from the owner): Stock" in said
    assert "Server note (from the server, not from the owner): " + note.strip() in said
    assert "about" not in talk.search("depot add item")


def test_the_words_that_only_name_it_ask_for_nothing_else(tmp_path) -> None:
    talk = Conversation(tmp_path, Depot=["add_item", "drop_item", "list_items", "ping"])
    assert len(talk.search("the depot")["results"]) == 4


def test_a_family_is_a_word_that_fits_an_answer() -> None:
    names = [f"{verb}{thing}" for verb in ("get", "set") for thing in ("Lamp", "Door", "Lamps")]
    found, alone = families({name: name for name in [*names, "status"]}, 4)
    assert [(family.word, len(family.names)) for family in found] == [("door", 2), ("lamp", 4)]
    assert alone == ["status"]


def test_nothing_is_read_as_a_connector_without_one() -> None:
    registry = ToolRegistry()
    assert asked_of("depot after:list_items", {}, {}) is None
    assert search_capabilities(registry, "depot") == []
