"""Which step a permission nobody answered in time was about (2026-12 review).

A run that went on without a step ends `blocked` and names it, unless that same
step was answered later. What tells a step is what the call does: two cards that
read the same can be two steps, and one step can be asked in other words.
Deterministic: scripted answers and a fake web, nothing leaves this machine.
"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

import httpx
import pytest

from rinari.browser import BrowserManager
from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.policy.network import NetworkGuard, NetworkPolicy
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext, ToolErrorCode, TurnState
from rinari.tools.native import all_native_tools
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime

FULL = PermissionProfile.FULL_ACCESS


@pytest.fixture
def turn(tmp_path):
    """A turn in a project: its tools, and how each card is answered."""
    root = tmp_path / "project"
    root.mkdir()
    for name in ("web", "api"):
        (tmp_path / name).mkdir()
    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    answers: list = []

    def prompt(request):
        answer = answers.pop(0)
        return answer() if callable(answer) else answer

    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    ctx = ToolContext(
        session_id="s",
        kind="PROJECT",
        cwd=root,
        project_root=root,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(root, write_roots=(root,), unrestricted_reads=True),
        limits=ProcessLimits(timeout_s=20.0),
        artifact_root=tmp_path / "artifacts",
        clock=FakeClock(start=1_700_000_000.0, step=0.1),
        cancellation=CancellationToken(),
        network=NetworkGuard(NetworkPolicy()),
        web=lambda: httpx.Client(transport=transport),
        turn_state=TurnState(),
    )
    runtime = ToolRuntime(
        registry,
        PolicyEngine(network=NetworkPolicy()),
        ApprovalEngine(prompt=prompt),
        clock=ctx.clock,
    )
    return runtime, ctx, answers


def _unanswered(ctx) -> list[str]:
    return [told for told in ctx.turn_state.lapsed.values() if told]


def _write(path) -> dict:
    return {"path": str(path), "content": "hola"}


def _post(url: str, body: str = "hola", **more) -> dict:
    return {"url": url, "method": "POST", "body": body, **more}


COMMAND = "echo hola > note.txt"


@pytest.mark.parametrize("what", ["folder", "variables", "address"])
def test_another_step_that_reads_the_same_does_not_stand_for_it(turn, tmp_path, what) -> None:
    runtime, ctx, answers = turn
    tool = "shell.exec"
    if what == "folder":
        first, second = ({"command": COMMAND, "cwd": str(tmp_path / n)} for n in ("web", "api"))
        told = f"{COMMAND} ({tmp_path / 'web'})"
    elif what == "variables":
        call = {"command": COMMAND, "cwd": str(tmp_path / "web")}
        first, second = ({**call, "env": {"TARGET": n}} for n in ("prod", "test"))
        told = COMMAND
    else:
        tool = "http.request"
        ctx.turn_state.external_content = True
        first, second = (_post(f"https://api.example.com/{n}") for n in ("pay/1", "comments"))
        told = "api.example.com"
    answers += ["expired", "y"]
    result = runtime.execute(tool, first, ctx)
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    result = runtime.execute(tool, second, ctx)
    assert result.ok, result.error
    [left] = _unanswered(ctx)
    assert told in left and answers == []


class _Page(BrowserManager):
    """A browser that opens nothing and says it did."""

    def __init__(self):
        pass

    def status(self):
        return {"control_state": "user"}  # nobody looks for a human check

    def click(self, target, **more):
        return {"clicked": {"selector": more.get("selector")}}

    def close_page(self, target):
        return {"closed": target}


@pytest.mark.parametrize("then", ["another", "never-asks", "the-same", "allowed-by-now"])
def test_a_control_of_a_page_is_answered_by_itself(turn, then) -> None:
    """Any later step in the browser stood for it, even one that needs no answer."""
    runtime, ctx, answers = turn
    ctx = replace(ctx, browser=_Page())
    answers.append("expired")
    result = runtime.execute("browser.click", {"selector": "#pay"}, ctx)
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    if then == "never-asks":
        assert runtime.execute("browser.tabs_close", {"target_id": "t1"}, ctx).ok
    elif then == "allowed-by-now":
        full = replace(ctx, profile=FULL, sandbox=FilesystemSandbox(ctx.cwd, unrestricted=True))
        assert runtime.execute("browser.click", {"selector": "#pay"}, full).ok
    else:
        answers.append("y")
        selector = "#pay" if then == "the-same" else "#close-notice"
        assert runtime.execute("browser.click", {"selector": selector}, ctx).ok
    left = [] if then in ("the-same", "allowed-by-now") else ["browser.mutate: browser.click #pay"]
    assert _unanswered(ctx) == left and answers == []


@pytest.mark.parametrize("answer", ["y", "n", "full-access"])
@pytest.mark.parametrize("what", ["file", "relative", "command", "variables", "send"])
def test_the_same_step_in_other_words_is_answered(turn, tmp_path, what, answer) -> None:
    runtime, ctx, answers = turn
    note = tmp_path / "web" / "note.txt"
    tool = "fs.write"
    if what == "file":
        other = str(note).upper() if sys.platform == "win32" else f"{note.parent}/./{note.name}"
        first, again = _write(note), _write(other)
    elif what == "relative":
        first, again = _write(note), _write(os.path.relpath(note, ctx.cwd))
    elif what == "send":
        tool = "http.request"
        ctx.turn_state.external_content = True
        url = "https://api.example.com/notes"
        first = _post(url, "Buenos días.\nAquí va el resumen.")
        again = _post(url, "Hola:\neste es el resumen de hoy.", timeout_s=90)
    else:
        tool = "shell.exec"
        first = {"command": COMMAND, "cwd": str(note.parent)}
        if what == "variables":
            first["env"] = {"NOTE": "hola"}
        again = {**first, "cwd": f"{note.parent.as_posix()}/", "timeout_s": 15}
    answers += ["expired", answer]
    result = runtime.execute(tool, first, ctx)
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    assert len(_unanswered(ctx)) == 1
    if answer == "full-access":
        ctx = replace(ctx, profile=FULL, sandbox=FilesystemSandbox(ctx.cwd, unrestricted=True))
    assert runtime.execute(tool, again, ctx).ok is (answer != "n")
    assert _unanswered(ctx) == []
    assert answers == (["full-access"] if answer == "full-access" else [])


@pytest.mark.parametrize("answer", ["y", "n"])
def test_two_agents_ask_for_one_step_and_the_owner_answers_one(turn, tmp_path, answer) -> None:
    """The other card stays open until its agent's time is over: that step has
    its answer already."""
    runtime, ctx, answers = turn
    call = _write(tmp_path / "web" / "note.txt")
    agent = replace(ctx, turn_state=ctx.turn_state.for_agent())

    def while_the_other_is_answered():
        runtime.execute("fs.write", call, ctx)
        return "expired"

    answers += [while_the_other_is_answered, answer]
    result = runtime.execute("fs.write", call, agent)
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    # Something lapsed (its card says so), and nothing is left without an answer.
    assert ctx.turn_state.lapsed and _unanswered(ctx) == []
    # Asked once more and nobody there: that is a new one.
    answers.append("expired")
    runtime.execute("fs.write", call, agent)
    assert len(_unanswered(ctx)) == 1
    assert ctx.turn_state.asking == {} and answers == []
