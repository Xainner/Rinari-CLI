"""One score for the three searches: tools, skills and `skills.list` (plan 0.4.6)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from rinari.application.services import build_services
from rinari.capability_search import capability_search_tool, search_capabilities
from rinari.openapi.spec import Operation, SpecDocument
from rinari.openapi.tools import spec_tool_definitions
from rinari.search_score import Candidate, rank
from rinari.skills.tools import SkillToolHost, skill_tools
from rinari.tools.definition import ToolDefinition
from rinari.tools.registry import ToolRegistry


def _tool(name: str, description: str = "", **manifest) -> ToolDefinition:
    return ToolDefinition(
        name=name, description=description, input_schema={"type": "object"}, manifest=manifest
    )


def _registry(*tools: ToolDefinition) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(list(tools))
    return registry


def _names(registry: ToolRegistry, query: str) -> list[str]:
    return [row["name"] for row in search_capabilities(registry, query)]


def _search(registry: ToolRegistry, query: str, skills=(), **arguments) -> dict:
    tool = capability_search_tool(registry, skills=lambda: list(skills))
    return tool.handler({"query": query, **arguments}, SimpleNamespace(exposure=None)).data


@pytest.fixture
def services(app_ctx, tmp_path):
    return build_services(app_ctx, user_home=tmp_path)


@pytest.mark.parametrize("query", ["fill in a pdf form", "Presentación", "review the changes"])
def test_the_three_searches_order_the_skills_the_same(services, query) -> None:
    by_service = [row["name"] for row in services.skills.search(query)]
    listed = next(
        tool for tool in skill_tools(SkillToolHost(services.skills)) if tool.name == "skills.list"
    )
    by_tool = listed.handler({"query": query}, SimpleNamespace(session_id="s")).data["skills"]
    by_search = _search(ToolRegistry(), query, services.skills.summaries())["skills"]
    assert by_service and [row["name"] for row in by_tool] == by_service
    assert [row["name"] for row in by_search] == by_service[: len(by_search)]


def test_the_skills_are_found_by_whole_words(services) -> None:
    """It counted pieces: «to» was in every description, inside «tool» too."""
    assert services.skills.search("oo") == []
    folded = [row["name"] for row in services.skills.search("PRESENTATION")]
    assert folded and folded == [r["name"] for r in services.skills.search("presentátion")]


def test_a_common_word_is_told_by_how_many_carry_it_in_any_language() -> None:
    """No list of words: here every description opens with one nobody ever listed."""
    names = ["amo", "belu", "cirta", "dovi", "ezzo", "fami"]
    found = rank(
        "zul cirta",
        [Candidate(name, f"x.{name}", (), f"Zul {name} zul nerta.") for name in names],
    )
    assert found.matches[0].key == "cirta"
    assert found.common == {"zul"}
    # Alone it is still what was asked for.
    assert len(rank("zul", [Candidate("one", "x.one", (), "Zul one.")]).matches) == 1


def test_what_a_tool_or_a_skill_declares_weighs_more_than_its_description() -> None:
    operation = {"method": "get", "path": "/x", "description": "Get the state of one."}
    operations = (
        Operation(operation_id="readOne", tags=("shipments",), **operation),
        Operation(operation_id="readTwo", tags=("returns",), **operation),
    )
    spec = SpecDocument("https://example.com", "Shop", {}, (), operations)
    talks = _tool("notes.write", "Write a note about shipments, returns and the like.")
    registry = _registry(talks, *spec_tool_definitions("shop", spec))
    assert _names(registry, "shipments")[0] == "api.shop.readOne"
    assert _names(registry, "returns")[0] == "api.shop.readTwo"
    skills = [
        {"name": "one", "description": "Talks about invoices.", "triggers": []},
        {"name": "two", "description": "Something else.", "triggers": ["invoices"]},
    ]
    assert _search(registry, "invoices", skills)["skills"][0]["name"] == "two"


def test_a_trigger_of_several_words_counts_when_all_of_it_is_said() -> None:
    skills = [
        {"name": "deck", "description": "Slides.", "triggers": ["write a summary"]},
        {"name": "brief", "description": "Make a summary of a text.", "triggers": []},
    ]
    said = _search(ToolRegistry(), "write a short summary", skills)["skills"]
    assert said[0]["name"] == "deck"
    # One word of it is no more than a word of a text.
    assert _search(ToolRegistry(), "summary", skills)["skills"][0]["name"] == "brief"


def test_a_name_finds_its_tool_in_any_spelling() -> None:
    order = _tool(
        "mcp.Back_Office.get_order",
        "Get one.",
        source="mcp",
        server="Back Office",
        raw_name="get_order",
    )
    more = _tool(
        "mcp.Back_Office.get_order_lines",
        "Get one order with get_order and then its lines.",
        source="mcp",
        server="Back Office",
        raw_name="get_order_lines",
    )
    registry = _registry(
        more, order, _tool("browser.open", "Open."), _tool("browser.click", "Click.")
    )
    for written in (
        "mcp.Back_Office.get_order",
        "mcp_back_office_get_order",
        "`mcp.Back_Office.get_order`",
        "get_order",
        "get_order of the back office lines",
    ):
        assert _names(registry, written)[0] == "mcp.Back_Office.get_order", written
    assert _names(registry, "+browser.open +browser.click")[:2] == ["browser.open", "browser.click"]


def test_a_skill_goes_first_only_when_it_answers_better_than_the_tools() -> None:
    """A word in common put a skill before the tool that does it in half of the
    English requests of the labelled set."""
    registry = _registry(
        _tool("text.compare", "Compare two text files and show what changed."),
        _tool("text.count", "Count the words of a text."),
    )
    skills = [{"name": "letters", "description": "Write a letter from a text.", "triggers": []}]
    tool_first = _search(registry, "compare two text files", skills)
    assert "Best match: text.compare" in tool_first["guidance"]
    assert "A skill covers this" not in tool_first["guidance"]
    skill_first = _search(registry, "write a letter", skills)
    assert skill_first["guidance"].startswith("A skill covers this: activate 'letters'")


def test_a_request_in_another_language_is_told_to_search_in_english(services) -> None:
    registry = _registry(
        _tool("web.download", "Download a file from a URL."), _tool("web.open", "Open a page.")
    )
    nothing = _search(registry, "enviar correo")
    assert nothing["results"] == [] and nothing["matched"] is False
    assert "search again in English" in nothing["guidance"]
    # One shared word is not an answer: what is missing is named.
    partly = _search(registry, "descargar archivo url")
    assert partly["results"] and "«descargar», «archivo»" in partly["guidance"]
    assert "search again in English" in partly["guidance"]
    assert "Closest match: web.download" in partly["guidance"]
    # Said only when it is so.
    assert "English" not in _search(registry, "download a file")["guidance"]
    listed = next(
        tool for tool in skill_tools(SkillToolHost(services.skills)) if tool.name == "skills.list"
    )
    ctx = SimpleNamespace(session_id="s")
    data = listed.handler({"query": "zzz kipalor"}, ctx).data
    assert data["skills"] == [] and "search again in English" in data["note"]
    assert "note" not in listed.handler({}, ctx).data


def test_what_was_asked_and_the_best_match_does_not_say_is_told() -> None:
    """Two words out of three put the chat's own tool first for a message by another
    way, as the one to run and with nothing said of the third."""
    registry = _registry(
        _tool("chat.send_message", "Send a message to a channel of the chat."),
        _tool("chat.read", "Read a channel of the chat."),
        _tool("owner.deliver", "Reach the owner by lighthouse, radio or post."),
        _tool("notes.write", "Write a note."),
    )
    data = _search(registry, "send a lighthouse message")
    assert (
        "Closest match: chat.send_message, which says nothing of «lighthouse»" in data["guidance"]
    )
    # And the one that does say it is shown, not only named as a lesser match.
    assert [row["name"] for row in data["results"]] == ["chat.send_message", "owner.deliver"]
    assert "says nothing" not in _search(registry, "send a message")["guidance"]


def test_glue_that_nothing_carries_is_not_another_language() -> None:
    """«me» is in no name or description, and an English request was told to search
    again in English."""
    registry = _registry(
        _tool("schedule.propose", "Remind the owner of something at a time."),
        _tool("notes.write", "Write a note."),
    )
    for query in ("remind me", "remind me of it at 7"):
        said = _search(registry, query)["guidance"]
        assert said.startswith("Best match: schedule.propose") and "English" not in said


def test_a_word_read_as_another_is_never_taken_for_said() -> None:
    """«delegate a task» was answered «Best match: delete_task», with nothing said of
    how it was read, nor of the other tools about tasks."""
    registry = _registry(
        _tool("delete_task", "Delete a task for good."),
        _tool("list_tasks", "List the tasks."),
        _tool("assign_task", "Give a task to a person."),
    )
    data = _search(registry, "delegate a task")
    assert "Best match" not in data["guidance"] and "«delegate»" in data["guidance"]
    assert {row["name"] for row in data["results"]} == set(registry.names())
    # Nor is a typo, which leads to the right one all the same.
    data = _search(registry, "delette a task")
    assert "«delette»" in data["guidance"] and "Closest match: delete_task" in data["guidance"]


def test_a_word_is_read_as_another_only_when_nothing_says_it() -> None:
    remove, shell = "remove_host", "open_shell"
    registry = _registry(
        _tool(remove, "Remove a host for good."), _tool(shell, "Open a shell on a remote host.")
    )
    data = _search(registry, "remote host")
    assert "Best match: open_shell" in data["guidance"]
    found = rank("remote", [Candidate(name, name) for name in (remove, "remote_shell")])
    assert [match.key for match in found.matches] == ["remote_shell"] and not found.guessed


@pytest.mark.parametrize(
    ("query", "name"),
    [("company", "list_companies"), ("schedule", "scheduling"), ("read", "reading_list")],
)
def test_the_forms_of_a_word_are_the_word(query, name) -> None:
    data = _search(_registry(_tool(name), _tool("other_thing", "Another.")), query)
    assert data["guidance"].startswith(f"Best match: {name}. ")


# Scripts that write words together, or join what others put apart.
UNCASED = [
    {
        "name": "convert",
        "description": "将文档转换为PDF格式。",
        "triggers": ["转换文档"],
    },
    {"name": "weekly", "description": "根据会议记录撰写周报。", "triggers": []},
    {"name": "minutes", "description": "会議の議事録を作成します。", "triggers": ["議事録"]},
    {"name": "bill", "description": "สร้างใบแจ้งหนี้จากข้อมูลลูกค้า", "triggers": []},
    {"name": "sum-up", "description": "회의록을 작성하고 요약합니다", "triggers": []},
    {"name": "folder", "description": "يحفظ الملفات في المجلد", "triggers": []},
    {"name": "notes", "description": "Write the release notes of a version.", "triggers": []},
]


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("转换", "convert"),
        ("PDF", "convert"),
        ("pdf 文档", "convert"),
        ("周报", "weekly"),
        ("議事録", "minutes"),
        ("会議", "minutes"),
        ("ใบแจ้งหนี้", "bill"),
        ("회의록", "sum-up"),
        ("مجلد", "folder"),
    ],
)
def test_a_word_is_found_inside_a_text_of_a_script_without_capitals(query, name) -> None:
    """Such a text was one word or a few long ones, and only all of it matched."""
    found = _search(ToolRegistry(), query, UNCASED)
    assert found["skills"][0]["name"] == name
    assert f"A skill covers this: activate '{name}'" in found["guidance"]


def test_a_part_of_what_was_asked_in_such_a_script_is_the_closest() -> None:
    [skill] = _search(ToolRegistry(), "整理会议的議事録", UNCASED)["skills"]
    assert skill["name"] == "minutes"
    # Never a letter or two of a script that writes a word with several.
    assert not _search(ToolRegistry(), "ال", UNCASED)["skills"]
    assert not _search(ToolRegistry(), "ease", UNCASED)["skills"]


def test_a_pack_is_found_by_its_name() -> None:
    """The prompt lists the tools on demand by their packs, and tells Presencia to
    search «agency» for the owner's teams: `agent.*` came first."""
    registry = _registry(
        replace(_tool("teams.list", "The owner's teams."), namespace="agency"),
        replace(_tool("errand.create", "Leave a chief an errand."), namespace="agency"),
        _tool("agent.cancel", "Stop an agent."),
        _tool("agent.spawn", "Start an agent."),
    )
    names = [row["name"] for row in _search(registry, "agency")["results"]]
    assert names[:2] == ["errand.create", "teams.list"]


def test_a_skill_that_is_off_is_found_and_not_suggested(services, monkeypatch) -> None:
    monkeypatch.setattr("rinari.tools.availability.shutil.which", lambda name, **_: name)
    required = {n for row in services.skills.searchable() for n in row["required_tools"]}
    registry = _registry(*(_tool(name) for name in sorted(required)))

    def search(query: str) -> dict:
        return _search(registry, query, services.skills.searchable())

    query = "review the changes for bugs"
    assert "activate 'code-review'" in search(query)["guidance"]
    services.skills.set_enabled("code-review", False)
    data = search(query)
    row = next(row for row in data["skills"] if row["name"] == "code-review")
    assert row["available"] is False and "how_to_use" not in row
    assert "turn it on in Settings → Skills" in row["reason"]
    assert "'code-review', cannot be used here" in data["guidance"]
    assert "activate 'code-review'" not in data["guidance"]
    # Nothing else lists it: neither the prompt nor `skills.list`.
    assert "code-review" not in {row["name"] for row in services.skills.summaries()}
    assert "code-review" not in {row["name"] for row in services.skills.search(query)}


def test_a_skill_this_machine_cannot_run_is_not_suggested() -> None:
    skills = [
        {
            "name": "sound",
            "description": "Edit a sound file.",
            "available": False,
            "missing": [{"kind": "bin", "name": "soundtool"}],
        },
        {"name": "words", "description": "Edit a text file.", "available": True},
    ]
    data = _search(ToolRegistry(), "edit a sound file", skills)
    stopped = next(row for row in data["skills"] if row["name"] == "sound")
    assert "soundtool is not on this environment's PATH" in stopped["reason"]
    assert "the skill 'sound', cannot be used here" in data["guidance"]
    assert "activate 'sound'" not in data["guidance"]
