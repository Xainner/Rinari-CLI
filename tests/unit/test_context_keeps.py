"""What every request keeps once trimming and compaction shaped it (lote 0.4.6).

The provider receives a projection of the conversation: settled tool results,
a summary in place of older messages. What must stay in force is checked on
that projection, never on the raw history behind it.
"""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import pairwise

from rinari.context.preparation import prepare
from rinari.context.projection import select_tail
from rinari.models.types import ChatMessage, ToolCall
from rinari.runtime.cancellation import CancellationToken
from rinari.tools.native.memory import memory_propose
from tests.unit.test_agent_loop import FakeModel
from tests.unit.test_context_preparation import setup
from tests.unit.test_learned_memory import server  # noqa: F401  (fixture)


def _round(n: int, size: int = 900) -> list[ChatMessage]:
    call = ToolCall(id=f"c{n}", name="fs.read", arguments={"path": f"f{n}.py"})
    return [
        ChatMessage.assistant("", (call,)),
        ChatMessage.tool_result(f"c{n}", "fs.read", f"FILE{n} " + "y" * size),
    ]


def _clock() -> ChatMessage:
    return ChatMessage.harness("Local time now: 2026-12-20 10:00 (Sunday), UTC-06:00.", "clock")


# -- 1. the owner's instruction, not the note after it ------------------------------


def test_the_tail_keeps_the_owner_message_not_the_clock_note_after_it():
    owner = ChatMessage.user("Fix the parser: " + "keep the public API, " * 18)
    history = [
        ChatMessage.user("earlier request"),
        ChatMessage.assistant("done"),
        owner,
        _clock(),
        *_round(1, 1200),
        *_round(2, 40),
        ChatMessage.assistant("almost there"),
    ]
    from rinari.context.tokens import estimate_message_tokens

    # Everything from the owner's message on does not fit; from the clock on does.
    budget = sum(estimate_message_tokens(m) for m in history[3:]) + 5
    cut, tail = select_tail(history, budget)
    assert cut > history.index(owner)
    assert tail[0] is owner
    assert _clock().content not in [m.content for m in tail[:1]]
    assert sum(estimate_message_tokens(m) for m in tail) <= budget


def test_a_mid_turn_compaction_keeps_the_owner_message_word_for_word(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    ctx.history.pop()  # the setup's own last message
    owner = ChatMessage.user("Rename the module and keep every import working. " * 12)
    ctx.history.extend([owner, _clock()])
    # More rounds than the retained tail holds: the cut has to fall inside the turn.
    for n in range(8):
        ctx.history.extend(_round(n, 700))
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _e, payload: events.append(payload),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "completed"]
    # The cut fell inside the turn: older rounds of it went to the summary...
    assert "FILE0 " not in "".join(m.content or "" for m in ctx.history)
    # ...but the owner's request reached the request unchanged.
    assert owner in ctx.history
    sent = [m for m in result.messages if m.message_id == owner.message_id]
    assert [m.content for m in sent] == [owner.content]


def _steer(text: str, n: int = 1) -> ChatMessage:
    return ChatMessage(role="user", content=text, origin={"kind": "user", "steer_id": f"t:s{n}"})


def _resume() -> ChatMessage:
    return ChatMessage(
        role="user",
        content="Continue where you left off: the provider limit that stopped the last turn "
        "has reset.",
        origin={"kind": "user", "source": "auto_resume"},
    )


def test_a_steer_or_an_automatic_resume_never_takes_the_place_of_the_request():
    from rinari.context.keep import instruction_indexes
    from rinari.context.projection import latest_exchange
    from rinari.context.tokens import estimate_message_tokens

    owner = ChatMessage.user("Refactor the parser and keep the public API stable. " * 6)
    early = _steer("an aside in the turn before", 0)
    steer, later = _steer("also add tests", 1), _steer("and update the changelog", 2)
    history = [
        ChatMessage.user("earlier"),
        early,
        ChatMessage.assistant("done"),
        owner,
        _clock(),
        *_round(1),
        steer,
        *_round(2),
        later,
        *_round(3),
        *_round(4),
    ]
    assert instruction_indexes(history) == [3, 7, 10]  # the request and every steer since
    budget = sum(estimate_message_tokens(m) for m in history[13:]) + sum(
        estimate_message_tokens(m) for m in (owner, steer, later)
    )
    _cut, tail = select_tail(history, budget)
    assert tail[:3] == [owner, steer, later]

    history = [owner, _clock(), *_round(1), ChatMessage.assistant("(limit)"), _resume(), _clock()]
    history += [*_round(2), *_round(3)]
    assert instruction_indexes(history) == [0]
    budget = sum(estimate_message_tokens(m) for m in history[-4:]) + estimate_message_tokens(owner)
    _cut, tail = select_tail(history, budget)
    assert tail[0] is owner
    # A manual compaction keeps the exchange from the request on.
    assert latest_exchange(history) == (0, history)


def test_a_compaction_after_a_steer_keeps_the_request_and_the_steer(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    ctx.history.pop()
    owner = ChatMessage.user("Rename the module and keep every import working. " * 12)
    steer = _steer("Also keep the old name as an alias.")
    ctx.history.extend([owner, _clock()])
    for n in range(4):
        ctx.history.extend(_round(n, 700))
    ctx.history.append(steer)
    for n in range(4, 8):
        ctx.history.extend(_round(n, 700))
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _e, payload: events.append(payload),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "completed"]
    assert "FILE0 " not in "".join(m.content or "" for m in ctx.history)
    sent = {m.message_id: m.content for m in result.messages}
    assert sent[owner.message_id] == owner.content
    assert sent[steer.message_id] == steer.content


def _log_request(lines: int) -> ChatMessage:
    log = "".join(f"2026-12-20 ERROR worker {n} failed\n" for n in range(lines))
    return ChatMessage.user(f"Find the bug in this log:\n{log}Which worker failed first?")


def test_an_instruction_too_large_for_the_budget_goes_as_its_beginning_and_end():
    from rinari.context.tokens import estimate_message_tokens

    owner = _log_request(1500)
    history = [owner, _clock(), *_round(1, 4000), *_round(2, 4000), *_round(3, 4000)]
    assert estimate_message_tokens(owner) > 12_000
    _cut, tail = select_tail(history, 12_000)  # it raised «do not fit»
    assert tail[0].message_id == owner.message_id
    assert tail[0].content.count("left out here to fit the context window.]") == 1
    kept = {}

    def keep_whole(message):
        kept[message.message_id] = message.content
        return "artifact://ses/context/message-1.txt"

    _cut, tail = select_tail(history, 12_000, keep_whole)
    first = tail[0]
    assert first.message_id == owner.message_id
    assert first.content.startswith("Find the bug in this log:\n2026-12-20 ERROR worker 0 failed")
    assert first.content.endswith("2026-12-20 ERROR worker 1499 failed\nWhich worker failed first?")
    assert (
        "characters of this message are left out here to fit the context window." in first.content
    )
    assert "Read it whole: artifact.read artifact://ses/context/message-1.txt" in first.content
    assert kept == {owner.message_id: owner.content}
    assert tail[1:] == history[1:]
    assert sum(estimate_message_tokens(m) for m in tail) <= 12_000

    # When even its beginning and end do not fit, the tail is chosen as before 0.4.6.
    budget = sum(estimate_message_tokens(m) for m in history[1:4]) + 10
    assert select_tail(history[:4], budget) == (1, history[1:4])


def test_a_compaction_with_a_huge_request_keeps_it_cut_and_readable_whole(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    ctx.history.pop()
    owner = _log_request(250)
    ctx.history.append(owner)
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _e, payload: events.append(payload),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "completed"]
    [sent] = [m for m in result.messages if m.message_id == owner.message_id]
    assert sent.content.startswith("Find the bug in this log:")
    assert sent.content.endswith("Which worker failed first?")
    uri = sent.content.split("Read it whole: artifact.read ")[1].split("]")[0]
    text, truncated = service._artifacts.read_text(uri)
    assert text == owner.content and not truncated
    assert uri.startswith(f"artifact://{ctx.session_id}/context/")
    assert [m.content for m in ctx.history if m.message_id == owner.message_id] == [sent.content]


def _loop(caller):
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.prompts.assembler import PromptAssembler
    from rinari.runtime.agent import AgentLoop
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    return AgentLoop(
        caller, ToolRuntime(ToolRegistry(), PolicyEngine(), ApprovalEngine()), PromptAssembler()
    )


# -- 2. measuring a request leaves the settled boundary alone ------------------------


def test_measuring_the_overhead_neither_resets_nor_saves_the_settled_boundary(app_ctx, tmp_path):
    """The overhead was measured on an empty history with the conversation's own
    boundary: it was reset and saved, so the summarizer read raw results and a
    failed compaction brought the settled ones back in full."""
    import pytest

    from rinari.context.projection import ContextPreparationError
    from rinari.context.session_state import SessionState
    from rinari.context.settle import SettleState
    from rinari.models.types import ModelResponse

    service, ctx, caller, calls, _rebuild = setup(app_ctx)
    rounds = [m for n in range(6) for m in _round(n, 3000)]
    ctx.history[:] = [
        ChatMessage.user("read these files"),
        *rounds,
        ChatMessage.assistant("read them"),
        ChatMessage.user("continue"),
    ]
    ctx.settle_state = SettleState()
    ctx.settle_state.move_to(ctx.history.index(rounds[4]), ctx.history)  # rounds 0-1 settled
    ctx.session_state = SessionState(tmp_path / "session.state.json")
    before = ctx.settle_state.to_json()
    ctx.session_state.put("settle", before)
    loop = _loop(caller)
    caller.invoke = lambda request: (calls.append(request), ModelResponse(content=""))[1]
    ctx.force_compaction, ctx.compaction_reason = True, "manual"

    with pytest.raises(ContextPreparationError):
        prepare(
            service,
            ctx,
            loop._build_request(ctx),
            caller,
            lambda state, tools=None: loop._build_request(state, tools),
            lambda *_: None,
            CancellationToken(),
        )
    sent = "".join(m.content or "" for request in calls for m in request.messages)
    assert calls and "FILE0 " + "y" * 100 not in sent
    assert "Earlier result of fs.read (3006 characters) left out" in sent
    # Nothing moved, nothing saved: the next request settles the same results.
    assert ctx.settle_state.to_json() == before
    assert ctx.session_state.get("settle") == before
    ctx.force_compaction = False
    again = loop._build_request(ctx)
    first = next(m for m in again.messages if m.tool_call_id == "c0")
    assert first.content.startswith("[Earlier result of fs.read")


# -- 3. only writes that worked are changed files ------------------------------------


def test_changed_files_leave_out_writes_that_failed():
    import json

    from rinari.context.compact_state import extract_from_history
    from rinari.runtime.agent import tool_message
    from rinari.runtime.durable_history import complete_tool_pairs
    from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult

    def call(cid, tool, args):
        return ToolCall(id=cid, name=tool, arguments=args)

    def door(cid, tool, args):  # tools outside the core go through tool.call
        return call(cid, "tool.call", {"name": tool, "arguments": args})

    denied = ToolResult(False, error=ToolErrorInfo(ToolErrorCode.APPROVAL_DENIED, "denied"))
    failed = ToolResult(False, error=ToolErrorInfo(ToolErrorCode.CONFLICT, "stale"))
    calls = [
        call("w1", "fs.write", {"path": "src/kept.py"}),
        call("w2", "fs.write", {"path": "src/denied.py"}),
        call("w3", "fs.patch", {"path": "src/stale.py"}),
        door("w4", "fs.mkdir", {"path": "build/out"}),
        door("w5", "fs.delete", json.dumps({"path": "old.txt"})),
        door("w6", "fs.rename", {"path": "a.txt"}),
        call("w7", "fs.write", {"path": "src/interrupted.py"}),
        call("w8", "fs.patch", {"files": [{"path": "src/a.py"}, {"path": "src/kept.py"}]}),
    ]
    history = [
        ChatMessage.user("Set up the build"),
        ChatMessage.assistant("", tuple(calls)),
        tool_message(calls[0], "fs.write", ToolResult(True, data={"path": "src/kept.py"})),
        tool_message(calls[1], "fs.write", denied),
        tool_message(calls[2], "fs.patch", failed),
        tool_message(calls[3], "tool.call", ToolResult(True, data={"path": "build/out"})),
        tool_message(calls[4], "tool.call", ToolResult(True, data={"deleted": "old.txt"})),
        tool_message(calls[5], "tool.call", failed),
        tool_message(calls[7], "fs.patch", ToolResult(True, data={"files": []})),
    ]
    # One call never got a result: the restored history marks it unknown.
    history = complete_tool_pairs(history)
    assert extract_from_history(history).changed_files == (
        "src/kept.py",
        "build/out",
        "old.txt",
        "src/a.py",
    )


# -- 4. a corrected value replaces the old one -------------------------------------


def test_a_small_correction_replaces_the_value_and_undo_brings_it_back(app_ctx, tmp_path):
    from tests.unit.test_learned_memory import _tool_ctx

    events: list = []
    memory, ctx, _root = _tool_ctx(app_ctx, tmp_path, events=events)
    memory.set_learned_facts_mode("auto")  # Automático: nothing prompts
    first = memory_propose({"topic": "server port", "text": "The server port is 8080."}, ctx)
    assert first.data["action"] == "created"

    fix = memory_propose({"topic": "dev server", "text": "The server port is 8081."}, ctx)
    assert fix.data["status"] == "saved" and fix.data["action"] == "superseded"
    assert fix.data["replaced"] == ["The server port is 8080."]
    assert [row["text"] for row in memory.list_user()] == ["The server port is 8081."]
    assert events[-1][0] == "memory.remembered"
    old = memory.repo._db.query_one(
        "SELECT superseded_by FROM user_memory WHERE id = ?", (first.data["id"],)
    )
    assert old["superseded_by"] == fix.data["id"]  # kept, revertible

    # A restatement is still a duplicate.
    again = memory_propose({"topic": "port", "text": "the server port is  8081"}, ctx)
    assert again.data["status"] == "already_known"

    # Undo (the card's «Deshacer» forgets the new record) brings 8080 back.
    row = memory.get_user(fix.data["id"])
    assert memory.forget_user(row["id"], expected_revision=row["revision"], undo=True)
    assert [row["text"] for row in memory.list_user()] == ["The server port is 8080."]
    assert memory.get_user(first.data["id"]) is not None


def test_forgetting_never_brings_back_what_it_replaced(app_ctx, tmp_path):
    """Forget (the model, the panel, a deleted agent) forgets the fact; only the
    card's Undo puts the earlier value back."""
    from types import SimpleNamespace

    from rinari.engine_protocol.agency import forget_place
    from rinari.tools.native.memory import memory_forget
    from tests.unit.test_learned_memory import _tool_ctx

    memory, ctx, root = _tool_ctx(app_ctx, tmp_path, project=True)
    memory.set_learned_facts_mode("auto")
    memory.remember_user(
        "The server port is 8080.", kind="environment", topic="server port", provenance="panel"
    )
    fix = memory_propose({"topic": "dev server", "text": "The server port is 8081."}, ctx)
    assert fix.data["replaced"] == ["The server port is 8080."]
    row = memory.get_user(fix.data["id"])
    out = memory_forget({"scope": "user", "id": row["id"], "expected_revision": 1}, ctx)
    assert out.data["forgotten"] is True
    assert memory.list_user() == []

    # A chain the same topic made before (the old rule) does not come back either.
    learned = "learned:session/old"
    memory.remember_user("Port is 9000", kind="environment", topic="port", provenance=learned)
    newer = memory.remember_user(
        "Port is 9001", kind="environment", topic="port", provenance=learned
    )
    assert newer["action"] == "superseded"
    assert memory.forget_user(newer["id"])
    assert memory.list_user() == []

    # Deleting an agent leaves none of its memory behind.
    for value in ("8080", "9000"):
        memory.remember_user(
            f"Its port is {value}",
            kind="environment",
            topic="port",
            provenance=learned,
            place="agent",
            place_ref="agt1",
        )
    assert forget_place(SimpleNamespace(memory=memory), "agent", "agt1") == 1
    assert [r for r in memory.repo.user_live() if r.get("place_ref") == "agt1"] == []

    # Project memory: the same.
    memory_propose({"topic": "dev", "text": "The dev port is 3000.", "scope": "project"}, ctx)
    fix = memory_propose(
        {"topic": "dev2", "text": "The dev port is 3001.", "scope": "project"}, ctx
    )
    assert fix.data["action"] == "superseded"
    memory_forget({"scope": "project", "id": fix.data["id"]}, ctx)
    assert memory.repo.project_live(str(root.resolve())) == []


def test_only_the_cards_undo_puts_the_earlier_value_back(app_ctx, server):  # noqa: F811
    from tests.unit.test_learned_memory import SESSION, _call, _session

    services_server = server
    memory = services_server._services.memory
    memory.set_learned_facts_mode("auto")
    _session(app_ctx)
    memory.remember_user("The server port is 8080.", kind="environment", topic="port")

    def correct(value: str) -> str:
        saved = memory.propose_learned(
            SESSION, text=f"The server port is {value}.", topic=f"dev {value}", kind="environment"
        )
        assert saved["action"] == "superseded"
        return saved["memory"]["id"]

    def live():
        return [row["text"] for row in memory.list_user()]

    undone = _call(
        services_server,
        "memory.forget",
        {"id": correct("8081"), "expected_revision": 1, "undo": True},
    )
    assert undone["result"]["forgotten"] is True
    assert live() == ["The server port is 8080."]

    gone = _call(services_server, "memory.forget", {"id": correct("8082"), "expected_revision": 1})
    assert gone["result"]["forgotten"] is True
    assert live() == []

    bad = _call(
        services_server, "memory.forget", {"id": "mem-x", "expected_revision": 1, "undo": "yes"}
    )
    assert bad["error"]["code"] == "INVALID_PARAMS"


def test_forgetting_a_replaced_project_record_removes_only_it(app_ctx, tmp_path):
    """A→B→C: forgetting B, even as an Undo, leaves C alone, not A next to it."""
    from rinari.tools.native.memory import memory_forget
    from tests.unit.test_learned_memory import _tool_ctx

    memory, ctx, root = _tool_ctx(app_ctx, tmp_path, project=True)
    memory.set_learned_facts_mode("auto")
    key = str(root.resolve())

    def chain(words: str, first: int) -> list[str]:
        return [
            memory_propose(
                {
                    "topic": f"{words}{n}",
                    "text": f"The {words} port is {first + n}.",
                    "scope": "project",
                },
                ctx,
            ).data["id"]
            for n in range(3)
        ]

    def live(words: str) -> list[str]:
        return [r["text"] for r in memory.repo.project_live(key) if f" {words} " in r["text"]]

    dev = chain("dev server", 8080)
    assert memory_forget({"scope": "project", "id": dev[1]}, ctx).data["forgotten"] is True
    assert live("dev server") == ["The dev server port is 8082."]

    api = chain("api", 9000)
    assert memory.forget_project(key, api[1], undo=True)
    assert live("api") == ["The api port is 9002."]
    assert memory.repo.project_get(key, api[1]) is None


def test_a_correction_needs_the_same_words_and_a_changed_value():
    from rinari.memory.service import _changed_value

    assert _changed_value("Neptune is at 10.0.0.7", "Neptune is at 10.0.0.8.")
    assert _changed_value("Tests run with `pytest -q`", "Tests run with `pytest -x`")
    assert _changed_value("Logs go to /var/log/app", "Logs go to /srv/logs/app")
    assert _changed_value("El puerto del servidor es 8080", "el puerto del servidor es 9090")
    assert not _changed_value("Neptune is at 10.0.0.7", "Neptune is at 10.0.0.7.")
    assert not _changed_value("The server port is 8080", "The admin port is 8081")
    assert not _changed_value("Neptune runs ComfyUI", "Neptune runs Ollama")
    # One word and a value: only with the same topic.
    assert not _changed_value("port 22", "port 2222", "ssh", "web")
    assert _changed_value("port 22", "port 2222", "ssh", "ssh")


def test_a_correction_changes_one_value_and_it_ends_the_fact():
    """Review of the lote: two facts that share their words are not a correction."""
    from rinari.memory.service import _changed_value

    two = [
        ("CLI #119 merged as 0c821ca", "CLI #120 merged as 2a00ddf"),
        ("node3090 is at 10.10.0.3", "office3090 is at 10.10.0.128"),
        ("node1 has 64GB RAM", "node2 has 128GB RAM"),
        ("Version 0.4.5 shipped on 2026-12-08", "Version 0.4.6 shipped on 2026-12-18"),
        ("v1 API is at /api/v1", "v2 API is at /api/v2"),
        ("GPU0 runs llama.cpp", "GPU1 runs vLLM"),
    ]
    for old, new in two:  # two values changed: two facts, whatever the topic
        assert not _changed_value(old, new, "same", "same"), (old, new)
    # Not at the end it may be what the fact is about: two facts, whatever the topic.
    for old, new in [
        ("Version 0.4.5 shipped", "Version 0.4.6 shipped"),
        ("node1 has a GPU", "node2 has a GPU"),
        ("The PR Agent #119 was merged", "The PR Agent #120 was merged"),
    ]:
        assert not _changed_value(old, new, "same", "same"), (old, new)
    # Fewer than two words before it: only with the same topic.
    assert _changed_value("Port: 8080", "Port: 8081", "server port", "Server port")
    assert not _changed_value("Port: 8080", "Port: 8081", "server port", "database port")
    assert not _changed_value("Port: 8080", "Port: 8081")
    assert not _changed_value("The server port is 8080", "The server port is now 8081")
    assert _changed_value("node3090 is 10.10.0.3", "node3090 is 10.10.0.4.")
    # A script written without spaces is compared character by character.
    assert not _changed_value("服务器端口是8080", "数据库端口是5432", "端口", "端口")
    assert not _changed_value(
        "サーバーのポートは8080", "データベースのポートは5432", "ポート", "ポート"
    )
    assert _changed_value("服务器端口是8080。", "服务器端口是8081")
    assert _changed_value("サーバーのポートは8080", "サーバーのポートは8081")


def test_distinct_facts_are_kept_and_named_beside_each_other(app_ctx, tmp_path):
    """A same topic retired any fact, and a near duplicate with another value was
    dropped. Now each is kept, and the result names the record it may correct."""
    from tests.unit.test_learned_memory import _tool_ctx

    memory, ctx, _root = _tool_ctx(app_ctx, tmp_path)
    memory.set_learned_facts_mode("auto")

    def live():
        return sorted(row["text"] for row in memory.list_user())

    first = memory_propose({"topic": "cli prs", "text": "CLI #119 merged as 0c821ca"}, ctx)
    second = memory_propose({"topic": "cli prs", "text": "CLI #120 merged as 2a00ddf"}, ctx)
    assert second.data["action"] == "created" and "replaced" not in second.data
    assert live() == ["CLI #119 merged as 0c821ca", "CLI #120 merged as 2a00ddf"]
    [named] = second.data["similar"]
    assert named == {
        "id": first.data["id"],
        "scope": "user",
        "text": "CLI #119 merged as 0c821ca",
        "revision": 1,
    }
    envelope = json.loads(second.to_model_text("memory.propose"))
    assert any("corrects one of them, forget that one" in note for note in envelope["notes"])

    memory_propose({"topic": "端口", "text": "服务器端口是8080"}, ctx)
    memory_propose({"topic": "端口", "text": "数据库端口是5432"}, ctx)
    assert {"服务器端口是8080", "数据库端口是5432"} <= set(live())

    # Nearly the same words with another value: never a duplicate.
    memory_propose({"topic": "web", "text": "Port: 8080"}, ctx)
    other = memory_propose({"topic": "api", "text": "Port: 8081"}, ctx)
    assert other.data["status"] == "saved"
    assert [item["text"] for item in other.data["similar"]] == ["Port: 8080"]
    reworded = memory_propose({"topic": "dev", "text": "The server port is now 8081."}, ctx)
    assert reworded.data["status"] == "saved" and "similar" not in reworded.data
    memory_propose({"topic": "dev", "text": "The server port is 8080."}, ctx)
    named = memory_propose({"topic": "devs", "text": "The server port is now 8082."}, ctx)
    assert "The server port is 8080." in [item["text"] for item in named.data["similar"]]


def test_a_correction_in_a_chat_leaves_the_general_record(app_ctx, tmp_path):
    from tests.unit.test_learned_memory import SESSION, _tool_ctx

    memory, ctx, _root = _tool_ctx(app_ctx, tmp_path)
    memory.set_learned_facts_mode("auto")
    general = memory.remember_user(
        "The server port is 8080.", kind="environment", topic="server port", provenance="panel"
    )
    fix = memory_propose(
        {"topic": "this chat", "text": "The server port is 8081.", "scope": "chat"}, ctx
    )
    assert fix.data["status"] == "saved" and fix.data["action"] == "created"
    assert memory.get_user(general["id"]) is not None
    assert [row["text"] for row in memory.visible_user_rows(session_id="another")] == [
        "The server port is 8080."
    ]
    assert sorted(r["text"] for r in memory.visible_user_rows(session_id=SESSION)) == [
        "The server port is 8080.",
        "The server port is 8081.",
    ]
    assert [item["id"] for item in fix.data["similar"]] == [general["id"]]
    # In the same place, the same correction replaces it.
    again = memory_propose(
        {"topic": "this chat", "text": "The server port is 8082.", "scope": "chat"}, ctx
    )
    assert again.data["replaced"] == ["The server port is 8081."]
    assert memory.get_user(general["id"]) is not None


def test_an_agents_chat_is_not_told_to_forget_the_owners_memory(app_ctx, tmp_path):
    from tests.unit.test_learned_memory import _tool_ctx

    memory, ctx, _root = _tool_ctx(app_ctx, tmp_path)
    memory.set_learned_facts_mode("auto")
    memory._agent_of = lambda session_id: "agt1"  # this chat is an agent's
    general = memory.remember_user(
        "The server port is 8080.", kind="environment", topic="port", provenance="panel"
    )
    own = memory.remember_user(
        "The server port is 9090.",
        kind="environment",
        topic="its port",
        provenance="panel",
        place="agent",
        place_ref="agt1",
    )
    fix = memory_propose({"topic": "agent port", "text": "The server port is 9091."}, ctx)
    assert fix.data["place"] == "agent" and fix.data["replaced"] == ["The server port is 9090."]
    assert memory.get_user(own["id"]) is None and memory.get_user(general["id"]) is not None
    assert "similar" not in fix.data  # it sees the owner's record, may not forget it


def test_a_value_in_the_other_store_is_named(app_ctx, tmp_path):
    from tests.unit.test_learned_memory import _tool_ctx

    memory, ctx, root = _tool_ctx(app_ctx, tmp_path, project=True)
    memory.set_learned_facts_mode("auto")
    user = memory.remember_user(
        "Neptune is at 10.0.0.7", kind="environment", topic="neptune", provenance="panel"
    )
    fix = memory_propose(
        {"topic": "neptune", "text": "Neptune is at 10.0.0.8", "scope": "project"}, ctx
    )
    assert fix.data["status"] == "saved" and fix.data["scope"] == "project"
    assert memory.get_user(user["id"]) is not None  # another store: both live
    assert fix.data["similar"] == [
        {"id": user["id"], "scope": "user", "text": "Neptune is at 10.0.0.7", "revision": 1}
    ]
    # And the other way: a personal fact names the project's record.
    project = memory.remember_project(str(root.resolve()), "The NAS is at 10.0.0.20", topic="nas")
    personal = memory_propose({"topic": "nas", "text": "The NAS is at 10.0.0.21"}, ctx)
    assert {"id": project["id"], "scope": "project"}.items() <= personal.data["similar"][0].items()


# -- 5. a forgotten memory leaves the chat it was shown in ---------------------------


def test_a_forgotten_memory_is_not_sent_again_in_the_same_chat(app_ctx, tmp_path):
    from rinari.cli import agent_runtime
    from tests.unit.test_cache_prefix_session import _chat, _chat_turn, _script
    from tests.unit.test_tool_list_session import _session

    services, record = _session(app_ctx, tmp_path)
    services.sessions.name_from_first_message = lambda *a, **k: None
    (tmp_path / "work" / "a.txt").write_text("uno\n", encoding="utf-8")
    neptune = services.memory.remember_user(
        "Neptune is at 10.0.0.7", kind="environment", topic="neptune"
    )
    services.memory.remember_user(
        "The owner prefers short answers", kind="preference", topic="answers"
    )
    model = FakeModel(scripted=_script(_chat_turn))
    original = model.invoke

    def invoke(request):
        response = original(request)
        if len(model.requests) == 1:  # «Deshacer» while the turn runs
            assert services.memory.forget_user(neptune["id"])
        return response

    model.invoke = invoke
    for message in ("read a.txt twice", "and again?"):
        session = agent_runtime.build_agent_session(services, record, interactive=False)
        session.loop._provider = model
        agent_runtime.run_turn(session, message)
        session.end()

    def sent(request):
        return "\n".join(str(m.get("content")) for m in _chat(request))

    first, *later = model.requests
    assert "10.0.0.7" in sent(first)
    for request in later:  # the rest of that turn, and the next one
        assert "10.0.0.7" not in sent(request)
        assert "The owner prefers short answers" in sent(request)
    # The note is rewritten once: every later request extends the one before.
    for before, after in pairwise(later):
        assert _chat(after)[1 : len(_chat(before))] == _chat(before)[1:]


def test_an_export_leaves_out_a_memory_forgotten_after_it_was_shown(app_ctx, tmp_path):
    import json as _json

    from rinari.cli import agent_runtime
    from rinari.cli.session_export import export_session
    from rinari.engine_protocol.review_export import review_files
    from tests.unit.test_cache_prefix_session import _chat_turn, _script
    from tests.unit.test_tool_list_session import _session

    services, record = _session(app_ctx, tmp_path)
    services.sessions.name_from_first_message = lambda *a, **k: None
    (tmp_path / "work" / "a.txt").write_text("uno\n", encoding="utf-8")
    neptune = services.memory.remember_user(
        "Neptune is at 10.0.0.7", kind="environment", topic="neptune", provenance="panel"
    )
    services.memory.remember_user(
        "The owner prefers short answers", kind="preference", topic="answers"
    )
    session = agent_runtime.build_agent_session(services, record, interactive=False)
    session.loop._provider = FakeModel(scripted=_script(_chat_turn))
    agent_runtime.run_turn(session, "read a.txt twice")
    session.end()
    stored = "\n".join(m.content or "" for m in services.ctx.message_repo.list(record.id))
    assert "10.0.0.7" in stored  # the turn's state note showed it

    assert services.memory.forget_user(neptune["id"])
    files = review_files(services, {"session_id": record.id, "include_messages": True})
    document = _json.dumps(export_session(services, record.id), ensure_ascii=False)
    for name, text in [*files.items(), ("session export", document)]:
        assert "10.0.0.7" not in text, name
    # What memory still holds stays in the notes it was shown in.
    assert "The owner prefers short answers" in files["messages.jsonl"]
    assert "The owner prefers short answers" in document


# -- 6. the active procedure stays in the request ------------------------------------

_SKILL = """---
name: release-notes
description: Write release notes.
version: {version}
risk: low
---

# Procedure
{steps}
"""


def _write_skill(services, version: str, step: str) -> str:
    folder = services.skills.user_skills_dir() / "release-notes"
    folder.mkdir(parents=True, exist_ok=True)
    steps = "\n".join(f"{n}. {step} {n}, and keep the changelog wording." for n in range(1, 40))
    (folder / "SKILL.md").write_text(_SKILL.format(version=version, steps=steps), "utf-8")
    return services.skills.load("release-notes", None)


def test_an_active_skill_is_sent_again_once_its_result_is_settled_or_replaced(app_ctx, tmp_path):
    from rinari.cli import agent_runtime
    from rinari.models.types import ModelResponse
    from rinari.runtime.agent import _without_handed_answers
    from tests.unit.test_tool_list_session import _session

    class Windowed(FakeModel):  # a known window: the settled boundary applies
        def capabilities(self):
            return replace(super().capabilities(), max_context_tokens=200_000)

    services, record = _session(app_ctx, tmp_path)
    services.sessions.name_from_first_message = lambda *a, **k: None
    first = _write_skill(services, "1.0.0", "Check entry")
    assert len(first) > 1200  # long enough to be settled
    activate = ToolCall("c1", "skills.activate", {"name": "release-notes"})
    model = Windowed(
        scripted=[
            ModelResponse(content="", tool_calls=(activate,)),
            ModelResponse(content="activated"),
            ModelResponse(content="still on it"),
            ModelResponse(content="on the new one"),
        ]
    )
    session = agent_runtime.build_agent_session(services, record, interactive=False)
    session.loop._provider = model
    agent_runtime.run_turn(session, "write the release notes")
    result = next(m for m in model.requests[1].messages if m.tool_call_id == "c1")
    assert json.loads(result.content)["data"]["procedure"] == first  # the result carries it
    assert not [m for m in model.requests[1].messages if (m.origin or {}).get("source") == "skill"]

    # Trimming settles the activation result: the procedure is no longer in it.
    visible = _without_handed_answers(session.context.history)
    session.context.settle_state.move_to(len(visible), visible)
    agent_runtime.run_turn(session, "go on")
    trimmed = model.requests[2].messages
    result = next(m for m in trimmed if m.tool_call_id == "c1")
    assert result.content.startswith("[Earlier result of skills.activate")
    notes = [m for m in trimmed if (m.origin or {}).get("source") == "skill"]
    assert len(notes) == 1 and first in notes[0].content

    # A new version pinned elsewhere (the app) is what the next request sends.
    second = _write_skill(services, "1.1.0", "Verify entry")
    services.skills.activate("release-notes", record.id)
    agent_runtime.run_turn(session, "the skill changed")
    session.end()
    latest = model.requests[3].messages
    assert latest[0].content == trimmed[0].content  # the system prompt stays
    notes = [m for m in latest if (m.origin or {}).get("source") == "skill"]
    assert second in notes[-1].content and "version 1.1.0" in notes[-1].content


def test_a_procedure_with_a_credential_is_not_sent_twice():
    """The activation result is redacted over its JSON text, the digest was taken
    of the raw procedure: they differed and a second full copy went out."""
    from rinari.context.keep import delivery, keep_skills, skill_digest
    from rinari.runtime.agent import tool_message
    from rinari.tools.definition import ToolResult

    procedure = "# Procedure\n1. Call the API with Authorization: abcdef123456\n2. Check the log.\n"
    call = ToolCall("a1", "skills.activate", {"name": "s"})
    data = {"name": "s", "version": "1.0", "procedure": procedure}
    result = tool_message(call, "skills.activate", ToolResult(True, data=data))
    assert "abcdef123456" not in result.content
    assert delivery(result) == ("s", skill_digest(procedure))
    assert keep_skills([result], [("s", "1.0", procedure)]) == []
    # A procedure sent again by a note is recognized the same way.
    [note] = keep_skills([], [("s", "1.0", procedure)])
    assert "abcdef123456" not in note.content
    assert keep_skills([note], [("s", "1.0", procedure)]) == []


def test_a_compaction_keeps_the_active_procedure_in_the_request(app_ctx):
    service, ctx, caller, _calls, _rebuild = setup(app_ctx)
    procedure = "# Procedure\n" + "\n".join(f"{n}. Keep entry {n} short." for n in range(1, 25))
    call = ToolCall("c1", "skills.activate", {"name": "release-notes"})
    activation = [
        ChatMessage.user("use the release notes skill"),
        ChatMessage.assistant("", (call,)),
        ChatMessage.tool_result(
            "c1",
            "skills.activate",
            json.dumps({"ok": True, "data": {"name": "release-notes", "procedure": procedure}}),
        ),
    ]
    ctx.history[:0] = activation  # the oldest part: the summary replaces it
    ctx.active_skills = lambda: (("release-notes", "1.0.0", procedure),)
    loop = _loop(caller)
    ctx.force_compaction, ctx.compaction_reason = True, "manual"
    result = prepare(
        service,
        ctx,
        loop._build_request(ctx),
        caller,
        lambda state, tools=None: loop._build_request(state, tools),
        lambda *_: None,
        CancellationToken(),
    )
    assert ctx.compacted and activation[2] not in ctx.history
    notes = [m for m in result.messages if (m.origin or {}).get("source") == "skill"]
    assert len(notes) == 1 and procedure in notes[0].content
    assert notes[0] in ctx.history  # it stays: the next request does not add it again
    assert not [
        m for m in loop._build_request(ctx).messages[len(result.messages) :] if m.role == "user"
    ]


# -- 7. a sub-agent activates skills ----------------------------------------------


def test_a_subagent_activates_a_skill_and_keeps_its_procedure(app_ctx, tmp_path, monkeypatch):
    from rinari.agents.definition import AgentDefinition
    from rinari.agents.orchestrator import SubagentRunSpec
    from rinari.agents.runtime import SubagentRuntimeConfig, make_subagent_runner
    from rinari.application.services import build_services
    from rinari.policy.engine import PolicyEngine
    from rinari.policy.sandbox import FilesystemSandbox
    from rinari.shared.clock import FakeClock
    from rinari.skills.tools import SkillToolHost, skill_tools
    from rinari.tools.native import all_native_tools
    from rinari.tools.registry import ToolRegistry
    from tests.unit.test_agents_runtime import _AnswerModel, _NoopAssembler, _ParentCtx

    services = build_services(app_ctx)
    procedure = _write_skill(services, "1.0.0", "Check entry")
    registry = ToolRegistry()
    registry.register_all(all_native_tools())
    registry.register_all(skill_tools(SkillToolHost(services.skills, None)))

    class Recording(_AnswerModel):
        def __init__(self, *args):
            super().__init__(*args)
            self.requests = []

        def invoke(self, request):
            self.requests.append(request)
            return super().invoke(request)

    model = Recording("skills.activate", {"name": "release-notes"}, "notes written")
    root = tmp_path / "repo"
    root.mkdir()
    config = SubagentRuntimeConfig(
        caller=model,
        base_registry=registry,
        parent_token=CancellationToken(),
        policy=PolicyEngine(),
        sandbox_factory=lambda profile, cwd, roots: FilesystemSandbox(root, tuple(roots)),
        parent_session_ctx=_ParentCtx(root, FakeClock(start=1_700_000_000.0, step=0.05)),
        worktrees=None,
    )
    writer = AgentDefinition(
        name="writer",
        description="Writes release notes.",
        objective="Write the release notes with the team's skill.",
        tool_allowlist=("skills.activate", "fs.read"),
    )
    monkeypatch.setattr("rinari.agents.runtime._make_assembler", lambda: _NoopAssembler())
    import rinari.agents.runtime as subagents

    contexts = []
    real = subagents.AgentContext
    monkeypatch.setattr(
        subagents, "AgentContext", lambda *a, **k: contexts.append(real(*a, **k)) or contexts[-1]
    )
    result = make_subagent_runner(config).run(
        SubagentRunSpec(
            agent_id="agt_w",
            definition=writer,
            objective=writer.objective,
            project_root=root,
            session_id="parent",
        )
    )
    assert result.status == "completed" and not result.error, result
    sent = next(m for m in model.requests[1].messages if m.tool_call_id == "tc1")
    envelope = json.loads(sent.content)
    assert envelope["ok"] is True, envelope
    assert envelope["data"]["procedure"] == procedure
    assert app_ctx.session_repo.get("parent-agt_w") is None  # nothing pinned on a record
    # Its requests keep the procedure like a conversation's (keep_skills).
    assert contexts[0].active_skills() == (("release-notes", "1.0.0", procedure),)


def test_a_scheduled_instruction_after_the_owner_is_kept_too():
    from rinari.context.keep import instruction_indexes

    scheduled = ChatMessage(
        role="user",
        content="Run the nightly report",
        origin={"kind": "automation", "source": "schedule"},
    )
    history = [
        ChatMessage.user("hello"),
        ChatMessage.assistant("hi"),
        scheduled,
        _clock(),
        ChatMessage.harness("<turn-context>state</turn-context>", "turn-state"),
    ]
    assert instruction_indexes(history) == [0, 2]
