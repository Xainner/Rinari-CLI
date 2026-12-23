"""What an approval authorises, as data (approval_operation_v1).

Built once, from the call that will run: the action, what it touches, the
computer that acts, and what each answer allows. What a card says an answer
covers is what the grant of that answer covers.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from rinari.models.types import ModelResponse, ToolCall
from rinari.policy.approval_store import ProjectGrantStore
from rinari.policy.approvals import ApprovalEngine, ApprovalRequest
from rinari.policy.engine import REMOTE_SCRIPT, PermissionProfile, PolicyEngine
from rinari.policy.mcp_tools import McpToolFacts
from rinari.policy.network import NetworkPolicy
from rinari.policy.operations import coverage
from rinari.policy.session_grants import SessionGrantRegistry
from rinari.tools.definition import ClassifiedAction, ToolDefinition, ToolResult, TurnState
from rinari.tools.native import all_native_tools
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime

from .test_desktop_hands import _look as look_at
from .test_desktop_hands import _own_pid, _ref, _setup  # noqa: F401  (fixture)
from .test_permission_scopes import _db
from .test_permissions_v3 import _ctx
from .test_session_grants import (  # noqa: F401  (fixtures)
    Scripted,
    _server,
    _services,
    ask,
    chat,
    grants,
    play,
    write,
)

ONCE = {
    "choice": "allow_once",
    "lasts": "once",
    "covers": {"kind": "call", "values": []},
    "children": False,
}


class _Owner:
    """Answers what the tools ask, and keeps the operation of each card."""

    def __init__(self, tmp_path, *extra: ToolDefinition, answer: str = "n") -> None:
        self.answer = answer
        self.asked: list[tuple[ApprovalRequest, dict]] = []
        self.ctx = _ctx(
            tmp_path,
            profile=PermissionProfile.WORKSPACE,
            client=lambda: httpx.Client(
                transport=httpx.MockTransport(lambda _request: httpx.Response(200))
            ),
        )
        self.registry = SessionGrantRegistry(_db(tmp_path))
        self.projects = ProjectGrantStore(tmp_path / "project_grants.json")
        tools = ToolRegistry()
        tools.register_all([*all_native_tools(), *extra])
        self.runtime = ToolRuntime(
            tools,
            PolicyEngine(network=NetworkPolicy()),
            ApprovalEngine(
                prompt=self._card,
                session_grants=self.registry.for_session("s1"),
                project_store=self.projects,
            ),
            clock=self.ctx.clock,
        )

    def _card(self, request: ApprovalRequest) -> str:
        self.asked.append((request, request.operation()))
        return self.answer

    def card(self, tool: str, arguments: dict) -> dict:
        """The only card a call shows."""
        self.asked.clear()
        self.runtime.execute(tool, arguments, self.ctx)
        ((_request, operation),) = self.asked
        return operation


def test_the_card_says_what_runs_where_and_what_each_answer_allows(
    server, tmp_path, monkeypatch
) -> None:
    sid, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()
    listed: list[dict] = []
    monkeypatch.setattr(
        server.turns,
        "resolve_approval",
        lambda *args, real=server.turns.resolve_approval: (
            listed.extend(ask(server, "approval.list", session_id=sid)["approvals"]),
            real(*args),
        )[1],
    )
    (card,) = play(server, monkeypatch, sid, Scripted(write(out / "a")), "allow_session")
    here = ask(server, "environment.get")["environment"]
    folder = {"kind": "paths", "values": [str(out)]}
    assert card["operation"] == {
        "action": {
            "tool": "fs.write",
            "capability": "fs.write",
            "rule_id": "write_outside_root",
        },
        "resource": {"kind": "paths", "values": [str(out / "a")]},
        "machine": {"id": here["id"], "name": here["name"]},
        "durations": [
            ONCE,
            {
                "choice": "allow_session",
                "lasts": "conversation",
                "covers": folder,
                "children": True,
            },
        ],
    }
    # A window that opens later gets the same, and the list of grants agrees.
    assert [each["operation"] for each in listed] == [card["operation"]]
    assert grants(server, sid)[0]["covers"] == folder
    # The rest of the card is what it was before.
    assert {key: card[key] for key in ("tool", "target", "description", "choices")} == {
        "tool": "fs.write",
        "target": str(out / "a"),
        "description": "fs.write: write outside the project root",
        "choices": ["deny", "allow_once", "allow_session"],
    }


def test_a_computer_that_cannot_say_its_name_is_said_as_unknown(
    server, tmp_path, monkeypatch
) -> None:
    sid, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(server.turns, "here", lambda: None)
    (card,) = play(server, monkeypatch, sid, Scripted(write(out / "a")), "deny")
    assert card["operation"]["machine"] is None


def _mcp(decision: str = "ask") -> ToolDefinition:
    facts = McpToolFacts("notes", "add", decision=decision)
    return ToolDefinition(
        name="mcp.notes.add",
        description="",
        input_schema={"type": "object", "properties": {}},
        classify=lambda _args: ClassifiedAction("mcp.call", "notes", mcp=facts),
        handler=lambda _args, _ctx: ToolResult(ok=True),
    )


def _calls(tmp_path) -> dict[str, tuple[str, dict]]:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return {
        "write": ("fs.write", {"path": str(out / "a"), "content": "x"}),
        "command": ("shell.exec", {"command": "make all", "cwd": str(out)}),
        "delete": ("shell.exec", {"command": "rm -rf build"}),
        "push": ("shell.exec", {"command": "git push origin main"}),
        "remote": ("shell.exec", {"command": "ssh demo 'systemctl restart web'"}),
        "request": (
            "http.request",
            {"url": "https://api.example.com/v1/orders", "method": "POST", "body": "x"},
        ),
        "connector": ("mcp.notes.add", {}),
        "page": ("browser.click", {"selector": "e1"}),
    }


@pytest.mark.parametrize(
    "call", ["write", "command", "delete", "push", "remote", "request", "connector", "page"]
)
@pytest.mark.parametrize(("choice", "answer"), [("allow_session", "s"), ("allow_project", "p")])
def test_what_an_answer_covers_is_what_its_grant_covers(tmp_path, call, choice, answer) -> None:
    owner = _Owner(tmp_path, _mcp(), answer=answer)
    tool, arguments = _calls(tmp_path)[call]
    offered = {each["choice"]: each for each in owner.card(tool, arguments)["durations"]}
    if choice not in offered:
        assert call == "delete" and choice == "allow_project"  # never lasting
        return
    said = offered[choice]
    kept = (
        list(owner.registry.for_session("s1"))
        if choice == "allow_session"
        else owner.projects.grants_for(str(owner.ctx.project_root))
    )
    if call == "connector" and choice == "allow_project":
        # Saved with its server, not as a grant of the project.
        assert said["lasts"] == "tool_setting" or kept
    assert [coverage(each.capability, each.rule_id, each.target) for each in kept] == [
        said["covers"]
    ]
    # And that is what it does: in the next turn the same call does not ask again.
    owner.asked.clear()
    owner.runtime.execute(tool, arguments, replace(owner.ctx, turn_state=TurnState()))
    assert owner.asked == []


def test_a_command_says_the_folder_it_runs_in(tmp_path) -> None:
    owner, calls = _Owner(tmp_path), _calls(tmp_path)
    assert owner.card(*calls["command"])["resource"] == {
        "kind": "command",
        "values": ["make all"],
        "folder": str(tmp_path / "out"),
    }
    assert owner.card(*calls["push"])["resource"]["folder"] == str(owner.ctx.cwd)


def _over_there() -> ToolDefinition:
    """What `ssh.run` is judged by: its script, on the machine it goes to."""
    return ToolDefinition(
        name="remote.script",
        description="",
        input_schema={"type": "object", "properties": {}},
        classify=lambda _args: ClassifiedAction(
            "shell.exec", "ssh demo 'systemctl restart web", shell=REMOTE_SCRIPT
        ),
        handler=lambda _args, _ctx: ToolResult(ok=True),
    )


@pytest.mark.parametrize(
    ("command", "reaches"),
    [
        ("ssh demo 'systemctl restart web'", ["demo"]),
        ("ssh demo uptime && rm -rf build", ["demo"]),
        ("ssh demo uptime && ssh lan uptime", ["demo", "lan"]),
        ("scp notes.txt demo:/srv/", ["demo"]),
    ],
)
def test_a_command_says_the_other_machines_it_reaches(tmp_path, command, reaches) -> None:
    """It runs here all the same: part of it may delete here."""
    card = _Owner(tmp_path).card("shell.exec", {"command": command})
    assert card["reaches"] == reaches
    assert card["machine"] is None  # whoever publishes it names this computer
    assert card["resource"]["folder"]


def test_what_runs_wholly_over_there_has_no_folder_of_this_computer(tmp_path) -> None:
    card = _Owner(tmp_path, _over_there()).card("remote.script", {})
    assert card["reaches"] == ["demo"] and "folder" not in card["resource"]


def test_a_command_that_stays_here_reaches_nothing(tmp_path) -> None:
    assert "reaches" not in _Owner(tmp_path).card(*_calls(tmp_path)["command"])


def test_the_published_card_names_this_computer_as_the_one_that_acts(
    server, tmp_path, monkeypatch
) -> None:
    sid = chat(server, tmp_path)
    command = ModelResponse(
        content="",
        tool_calls=(ToolCall("c1", "shell.exec", {"command": "ssh demo.example.com uptime"}),),
    )
    (card,) = play(server, monkeypatch, sid, Scripted(command), "deny")
    here = ask(server, "environment.get")["environment"]
    assert card["operation"]["machine"] == {"id": here["id"], "name": here["name"]}
    assert card["operation"]["reaches"] == ["demo.example.com"]


def test_a_request_says_its_host_and_that_it_sends(tmp_path) -> None:
    card = _Owner(tmp_path).card(*_calls(tmp_path)["request"])
    assert card["action"]["mode"] == "send"
    assert card["resource"] == {
        "kind": "host",
        "values": ["api.example.com"],
        "method": "POST",
    }


def test_nothing_of_an_address_beyond_the_host_is_published(tmp_path) -> None:
    """A webhook's secret is its path, a page's ticket its query or its title."""
    owner = _Owner(tmp_path)
    hook = "https://hooks.example.com/services/T0/B0/private-path?sid=private-query"
    sent = owner.card("http.request", {"url": hook, "method": "POST", "body": "x"})
    ticket = {
        "target_id": "t1",
        "title": "Inbox - ana@example.com",
        "url": "https://ana:private@app.example.com:8443/reset?ticket=private-query",
    }
    owner.ctx = replace(owner.ctx, browser=_browser(ticket))
    clicked = owner.card("browser.click", {"selector": "e1"})
    assert "private" not in str(sent["resource"]) + str(clicked["resource"])
    assert clicked["resource"]["values"] == ["https://app.example.com:8443"]
    assert "ana@" not in str(clicked["resource"])
    owner.ctx = replace(owner.ctx, browser=_browser({**ticket, "url": "about:blank"}))
    assert owner.card("browser.click", {"selector": "e2"})["resource"]["values"] == []


def _browser(*pages: dict, connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(connected=connected, targets=lambda: list(pages))


SHOP = {"target_id": "t1", "title": "Shop", "url": "https://shop.example.com/cart"}
MAIL = {"target_id": "t2", "title": "Mail", "url": "https://mail.example.com/"}


@pytest.mark.parametrize(
    ("browser", "arguments", "values"),
    [
        (_browser(SHOP), {}, ["https://shop.example.com"]),
        (_browser(SHOP, MAIL), {"target_id": "t2"}, ["https://mail.example.com"]),
        (
            _browser({**SHOP, "active": False}, {**MAIL, "active": True}),
            {},
            ["https://mail.example.com"],
        ),
        # Which one it acts on is not certain, or nobody can say: not guessed.
        (_browser(SHOP, MAIL), {}, []),
        (_browser(SHOP), {"target_id": "gone"}, []),
        (_browser(SHOP, connected=False), {}, []),
        (None, {}, []),
    ],
)
def test_a_page_is_said_only_when_it_is_certain_which_one(
    tmp_path, browser, arguments, values
) -> None:
    owner = _Owner(tmp_path)
    owner.ctx = replace(owner.ctx, browser=browser)
    card = owner.card("browser.click", {"selector": "e1", **arguments})
    assert card["resource"]["kind"] == "page" and card["resource"]["values"] == values


def test_uploading_says_the_file_that_leaves(tmp_path) -> None:
    owner = _Owner(tmp_path)
    owner.ctx = replace(owner.ctx, browser=_browser(SHOP))
    (owner.ctx.cwd / "bill.pdf").write_bytes(b"x")
    card = owner.card("browser.upload", {"selector": "e1", "path": "bill.pdf"})
    assert card["resource"] == {
        "kind": "page",
        "values": ["https://shop.example.com"],
        "element": "e1",
        "files": [str(owner.ctx.cwd / "bill.pdf")],
    }


def test_what_is_pressed_is_read_from_the_app_and_not_from_the_model(tmp_path) -> None:
    """The model says it sends. The card says which control it presses, and that
    the effect is what the model declares."""
    _backend, _host, tools = _setup()
    look = look_at(tools, tmp_path)
    owner = _Owner(tmp_path, tools["desktop.click"])
    card = owner.card("desktop.click", {"ref": _ref(look, "«Enviar»"), "effect": "send"})
    assert card["action"]["declared_effect"] == "send"
    assert "«Enviar»" in card["resource"]["control"]
    (app,) = card["resource"]["values"]
    session = card["durations"][-1]
    assert session["covers"] == {"kind": "app", "values": [app.casefold()], "effect": "send"}


def test_a_call_a_grant_covers_builds_no_card(tmp_path) -> None:
    """Reading the page of a call is a trip to the browser: only to ask."""
    trips: list[int] = []
    owner = _Owner(tmp_path, answer="s")
    browser = SimpleNamespace(connected=True, targets=lambda: (trips.append(1), [SHOP])[1])
    owner.ctx = replace(owner.ctx, browser=browser)
    owner.card("browser.click", {"selector": "e1"})
    owner.runtime.execute("browser.click", {"selector": "e2"}, owner.ctx)
    assert len(owner.asked) == len(trips) == 1
