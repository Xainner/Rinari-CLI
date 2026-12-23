"""Presencia's autonomy (idea-presencia.md §5, phase 4).

Events are kept in a durable inbox; a standing order of the owner's wakes her
with them; she says whether it interrupts the owner; «Hice sola» keeps what
she did, its cost and what can be undone; the brake and the caps stop her; a
turn of hers never wakes her.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from rinari import presence
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol import errors
from rinari.engine_protocol.autonomy import JUDGE_MAX_TOKENS
from rinari.engine_protocol.errors import EngineProtocolError
from rinari.engine_protocol.messages import event
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.shared.errors import InvalidUsageError


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = itertools.count(1)


def _call(server, method, params=None):
    line = {"id": f"a{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


class _Script:
    """Presencia's model: one scripted answer per call."""

    def __init__(self, lines, hold: threading.Event | None = None) -> None:
        self.lines = list(lines)
        self.requests: list[ModelRequest] = []
        self.hold = hold

    def caller(self, _services, _record):
        script = self

        class _Caller:
            def capabilities(self) -> ProviderCapabilities:
                return ProviderCapabilities(
                    streaming=False, tool_calls=True, structured_output=True
                )

            def invoke(self, request: ModelRequest) -> ModelResponse:
                script.requests.append(request)
                if script.hold is not None:
                    script.hold.wait(10)
                return script.lines.pop(0)

        return _Caller()


def _text(content: str) -> ModelResponse:
    return ModelResponse(content=content, stop_reason=StopReason.END_TURN)


def _tool(name: str, args: dict, call_id: str = "c1") -> ModelResponse:
    return ModelResponse(
        content="", tool_calls=(ToolCall(call_id, name, args),), stop_reason=StopReason.TOOL_CALLS
    )


def _presence(server) -> str:
    return _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]


def _chat(server, title: str = "Panel") -> str:
    return _ok(_call(server, "session.create", {"chat": True, "title": title}))["session"]["id"]


def _emit(server, name: str, payload: dict) -> None:
    server._turns.emit_external(event(name, payload))


def _inbox(server, **params) -> list[dict]:
    return _ok(_call(server, "presence.inbox.list", params))["items"]


def _actions(server) -> list[dict]:
    return _ok(_call(server, "presence.actions.list"))["actions"]


def _wait(predicate, timeout=20.0, tick=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if tick is not None:
            tick()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("never happened")


def _idle(server, session_id):
    return lambda: not server._turns.has_active_turn(session_id)


def _order(server, **fields) -> dict:
    owner = SimpleNamespace(origin=None, memory_origin="interactive", turn_id="t-owner")
    args = {"text": "Cuando falle el panel, mira por qué", "categories": ["chat_failed"], **fields}
    return server._turns.autonomy.call(owner, "orders.create", args, None)["order"]


def _record_starts(server):
    started: list[dict] = []

    def start_turn(session_id, message, **kwargs):
        started.append({"session_id": session_id, "message": message, **kwargs})
        return {"status": "started", "turn_id": f"turn-{len(started)}", "session_id": session_id}

    server._turns.start_turn = start_turn
    return started


def _judged(server, answer) -> list[ModelRequest]:
    """The owner's auxiliary model answers this to every order it is asked about."""
    asked: list[ModelRequest] = []

    class _Judge:
        model_id = "aux"

        def invoke(self, request):
            asked.append(request)
            said = answer(request) if callable(answer) else answer
            if isinstance(said, Exception):
                raise said
            return said

    server._turns.autonomy.auxiliary = lambda: _Judge()
    return asked


def _fail(server, *titles: str) -> None:
    for title in titles:
        _emit(server, "turn.failed", {"session_id": _chat(server, title), "error": "x"})


def _told(started: list[dict]) -> list[list[str]]:
    """The chats each turn of hers was told about, in order."""
    return [re.findall(r"^- turn\.failed «(.+?)»", s["message"], flags=re.M) for s in started]


def _local_hour(now: float) -> int:
    return datetime.fromtimestamp(now).astimezone().hour


# -- the inbox ------------------------------------------------------------------------


def test_events_are_kept_once_and_never_her_own(server) -> None:
    presence_id = _presence(server)
    chat = _chat(server)
    autonomy = server._turns.autonomy
    for _ in range(2):
        _emit(server, "turn.failed", {"session_id": chat, "error": {"message": "build broke"}})
    _emit(server, "turn.failed", {"session_id": presence_id, "error": {"message": "mine"}})
    # A finished chat comes too often: kept only when an order watches it.
    _emit(server, "turn.completed", {"session_id": chat})
    _emit(server, "model.content.delta", {"session_id": chat, "delta": "x"})
    autonomy.tick()
    items = _inbox(server)
    assert [(i["event"], i["title"], i["detail"], i["repeats"]) for i in items] == [
        ("turn.failed", "Panel", "build broke", 2)
    ]
    assert items[0]["category"] == "chat_failed"
    assert items[0]["attention"] == "later"
    assert items[0]["status"] == "filed"


def _run_ended(server, name: str, status: str, **said) -> None:
    payload = {"task_id": name, "run_id": f"run-{name}-{status}", "name": name, "status": status}
    _emit(server, "schedule.run.completed", {**payload, "session_id": None, **said})


def test_a_run_that_did_not_get_done_is_not_kept_as_a_finished_one(server) -> None:
    """The event is the same however it ended, and its answer may say «done»."""
    _presence(server)
    started = _record_starts(server)
    _order(server, text="Avísame si falla una tarea", categories=["schedule"])
    judged: list[str] = []

    class _Judge:
        model_id = "aux"

        def invoke(self, request):
            judged.append(request.messages[-1].content.split("Events:\n")[1])
            return SimpleNamespace(content="NO" if "it finished" in judged[-1] else "YES")

    server._turns.autonomy.auxiliary = lambda: _Judge()
    done = "Todo listo, el resumen quedó hecho."
    _run_ended(server, "Resumen", "completed", summary=done)
    _run_ended(server, "Copia", "failed", summary="Copiando fotos...", reason="exit code 3")
    unanswered = "nobody answered in time: fs.write: C:/nota.txt"
    _run_ended(server, "Nota", "blocked", summary=done, reason=unanswered)
    _run_ended(server, "Vieja", "cancelled")
    _run_ended(server, "Tarde", "skipped", reason="missed")
    server._turns.autonomy.tick()
    assert judged == [
        f"- a scheduled task, and it finished: «Resumen» {done}",
        "- a scheduled task, and it failed: «Copia» exit code 3",
        f"- a scheduled task, and it could not get done: «Nota» {unanswered}",
        "- a scheduled task, and it was cancelled: «Vieja»",
        "- a scheduled task, and it did not run: «Tarde» missed",
    ]
    [woke] = started
    assert "- schedule.run.completed (it failed) «Copia» — exit code 3" in woke["message"]
    assert "(it could not get done) «Nota» — nobody answered in time" in woke["message"]
    assert "Resumen" not in woke["message"] and done not in woke["message"]
    kept = {item["title"]: (item["outcome"], item["detail"]) for item in _inbox(server)}
    assert kept["Resumen"] == ("completed", done) and kept["Copia"] == ("failed", "exit code 3")
    assert kept["Vieja"] == ("cancelled", "")


def test_a_fallback_that_could_not_go_on_is_not_told_as_used(server) -> None:
    _presence(server)
    _record_starts(server)
    _order(server, categories=["system"])
    chat = _chat(server)
    _emit(server, "model.fallback", {"session_id": chat, "to_model": "mx-a", "skipped": True})
    server._turns.autonomy.tick()
    assert _inbox(server) == []
    _emit(server, "model.fallback", {"session_id": chat, "to_model": "mx-b"})
    server._turns.autonomy.tick()
    assert [item["event"] for item in _inbox(server)] == ["model.fallback"]


def test_only_the_same_thing_again_is_one_row(server) -> None:
    """Two tasks, or two servers, have no chat to tell them apart; and a run that
    failed is not the one that went well a moment before."""
    _presence(server)
    for name, status in (("A", "completed"), ("B", "failed"), ("A", "completed"), ("A", "failed")):
        _run_ended(server, name, status)
    for name in ("alpha", "beta"):
        _emit(server, "mcp.status.changed", {"server_name": name, "status": "error"})
    # A rule or a watched folder with nothing to do this time is no news.
    _run_ended(server, "C", "skipped", reason="nothing new", quiet=True)
    server._turns.autonomy.tick()
    items = _inbox(server)
    assert sorted(
        (i["title"], i.get("outcome"), i["repeats"])
        for i in items
        if i["event"] != "mcp.status.changed"
    ) == [
        ("A", "completed", 2),
        ("A", "failed", 1),
        ("B", "failed", 1),
    ]
    assert {i["title"] for i in items if i["event"] == "mcp.status.changed"} == {"alpha", "beta"}
    assert all("outcome" not in i for i in items if i["event"] == "mcp.status.changed")


def test_a_chat_she_watches_reports_itself(server, services) -> None:
    presence_id = _presence(server)
    chat = _chat(server)
    # Already «reported»: the watch changes as the turn ends, before the inbox sees it.
    services.ctx.db.execute(
        "INSERT INTO chat_watches (watcher_session_id, session_id, state, created_at, "
        "updated_at) VALUES (?, ?, 'reported', 'x', 'x')",
        (presence_id, chat),
    )
    _emit(server, "turn.failed", {"session_id": chat, "error": {"message": "boom"}})
    server._turns.autonomy.tick()
    assert _inbox(server) == []


def test_her_own_work_never_wakes_her(server, services) -> None:
    """A chat she opened finishing is her work: no loop of wakes."""
    _presence(server)
    started = _record_starts(server)
    _order(server, text="Cuando termine un chat, revisa", categories=["chat_finished"])
    chat = _chat(server, "Revisar")
    services.ctx.db.execute(
        "INSERT INTO session_messages (id, session_id, seq, role, content, created_at, turn_id, "
        "origin_json) VALUES ('m1', ?, 1, 'user', 'x', 'x', 'turn-hers', ?)",
        (chat, json.dumps({"kind": "user", "source": "presence"})),
    )
    _emit(server, "turn.completed", {"session_id": chat, "turn_id": "turn-hers"})
    server._turns.autonomy.tick()
    assert _inbox(server) == [] and started == []
    _emit(server, "turn.completed", {"session_id": chat, "turn_id": "turn-owner"})
    server._turns.autonomy.tick()
    assert len(started) == 1


def test_what_interrupts_without_an_order_and_quiet_hours(server) -> None:
    _presence(server)
    autonomy = server._turns.autonomy
    seen: list[dict] = []
    server._turns.add_observer(
        lambda frame: seen.append(frame) if frame.get("event") == "presence.attention" else None
    )
    _emit(server, "schedule.run.needs_you", {"task_id": "t1", "run_id": "r1", "name": "Backup"})
    _emit(server, "skill.proposed", {"name": "deploy"})
    autonomy.tick()
    by_event = {i["event"]: i for i in _inbox(server)}
    assert by_event["schedule.run.needs_you"]["attention"] == "now"
    assert by_event["schedule.run.needs_you"]["title"] == "Backup"
    assert by_event["skill.proposed"]["attention"] == "log"
    assert [f["payload"]["item"]["event"] for f in seen] == ["schedule.run.needs_you"]

    now = time.time()
    hour = _local_hour(now)
    _ok(
        _call(
            server,
            "presence.set",
            {
                "autonomy": {
                    "quiet_hours": {"start": f"{hour:02d}:00", "end": f"{(hour + 1) % 24:02d}:00"}
                }
            },
        )
    )
    _emit(server, "repo.pr.failed", {"message": "no remote"})
    autonomy.tick(now)
    failed = next(i for i in _inbox(server) if i["event"] == "repo.pr.failed")
    assert failed["attention"] == "later"
    assert len(seen) == 1


# -- standing orders wake her -----------------------------------------------------------


def test_an_order_wakes_her_and_she_says_it_interrupts(server, services, monkeypatch) -> None:
    script = _Script(
        [
            _tool(
                "orders.create",
                {
                    "text": "Cuando falle el panel, mira por qué",
                    "categories": ["chat_failed"],
                    "words": ["panel"],
                },
            ),
            _text("Hecho, lo vigilo."),
            _tool("autonomy.note", {"attention": "now", "summary": "El panel falló por el build."}),
            _text("Revisé el panel: falló el build."),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    presence_id = _presence(server)
    chat = _chat(server, "Panel de control")
    autonomy = server._turns.autonomy
    seen: list[dict] = []
    server._turns.add_observer(
        lambda frame: seen.append(frame) if frame.get("event", "").startswith("presence.") else None
    )

    _ok(_call(server, "session.turn.start", {"session_id": presence_id, "message": "vigila"}))
    _wait(_idle(server, presence_id))
    orders = _ok(_call(server, "presence.orders.list"))["orders"]
    assert [(o["text"], o["categories"], o["words"]) for o in orders] == [
        ("Cuando falle el panel, mira por qué", ["chat_failed"], ["panel"])
    ]

    _emit(server, "turn.failed", {"session_id": chat, "error": {"message": "build broke"}})
    _wait(lambda: len(script.requests) >= 3, tick=autonomy.tick)
    _wait(_idle(server, presence_id), tick=autonomy.tick)
    _wait(lambda: _actions(server)[0]["status"] != "running", tick=autonomy.tick)

    woke = script.requests[2]
    text = json.dumps([m.content for m in woke.messages], ensure_ascii=False)
    assert "Cuando falle el panel, mira por qué" in text
    assert "build broke" in text
    assert "not a message from the owner" in text
    [action] = _actions(server)
    assert action["trigger"] == "order"
    assert action["order_id"] == orders[0]["id"]
    assert action["status"] == "done"
    assert action["attention"] == "now"
    assert action["summary"] == "El panel falló por el build."
    [item] = _inbox(server)
    assert item["status"] == "woke" and item["action_id"] == action["id"]
    assert _ok(_call(server, "presence.orders.list"))["orders"][0]["fired_count"] == 1
    attention = [f for f in seen if f["event"] == "presence.attention"]
    assert attention and attention[-1]["payload"]["action"]["id"] == action["id"]
    rows = services.ctx.db.query(
        "SELECT origin_json FROM session_messages WHERE session_id = ? AND role = 'user' "
        "ORDER BY seq",
        (presence_id,),
    )
    origins = [json.loads(row["origin_json"] or "null") or {} for row in rows]
    woke_by = [o for o in origins if o.get("source") == "autonomy"]
    assert len(woke_by) == 1 and woke_by[0]["kind"] == "automation"
    assert woke_by[0]["action_id"] == action["id"]


def test_an_event_that_misses_the_orders_words_only_waits_for_the_owner(server) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server, words=["gateway"])
    _emit(server, "turn.failed", {"session_id": _chat(server, "Panel"), "error": "x"})
    server._turns.autonomy.tick()
    assert started == []
    assert _inbox(server)[0]["status"] == "filed"


def test_she_waits_for_her_turn_to_end_before_waking(server, monkeypatch) -> None:
    hold = threading.Event()
    script = _Script([_text("ocupada"), _text("listo")], hold=hold)
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    presence_id = _presence(server)
    autonomy = server._turns.autonomy
    _order(server)
    _ok(_call(server, "session.turn.start", {"session_id": presence_id, "message": "hola"}))
    _wait(lambda: server._turns.has_active_turn(presence_id))
    _emit(server, "turn.failed", {"session_id": _chat(server), "error": "x"})
    autonomy.tick()
    assert _inbox(server)[0]["status"] == "matched"
    hold.set()
    _wait(lambda: _inbox(server)[0]["status"] == "woke", tick=autonomy.tick)


def test_events_that_arrive_together_go_in_one_turn(server) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server)
    for title in ("Uno", "Dos", "Tres"):
        _emit(server, "turn.failed", {"session_id": _chat(server, title), "error": "x"})
    server._turns.autonomy.tick()
    assert len(started) == 1
    assert started[0]["origin"]["source"] == "autonomy"
    assert len(started[0]["origin"]["events"]) == 3
    assert started[0]["activate_tools"] == ("autonomy.note",)


def test_every_order_an_event_meets_gets_it_once(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    look = _order(server, text="Cuando falle un chat, mira por qué")
    tell = _order(server, text="Avísame si falla el panel", words=["panel"])
    other = _order(server, text="Avísame si falla el gateway", words=["gateway"])
    _fail(server, "Panel")
    autonomy.tick()
    [item] = _inbox(server)
    assert (item["status"], item["order_id"]) == ("matched", look["id"])
    for _ in range(4):
        autonomy.tick()
    assert [s["origin"]["order_id"] for s in started] == [look["id"], tell["id"]]
    assert "mira por qué" in started[0]["message"] and "falla el panel" in started[1]["message"]
    assert _told(started) == [["Panel"], ["Panel"]]
    # One entry for the owner, with the last thing she did about it.
    [item] = _inbox(server)
    actions = {action["order_id"]: action["id"] for action in _actions(server)}
    assert (item["status"], item["order_id"]) == ("woke", tell["id"])
    assert item["action_id"] == actions[tell["id"]]
    orders = _ok(_call(server, "presence.orders.list"))["orders"]
    assert [(o["id"], o["fired_count"]) for o in orders] == [
        (look["id"], 1),
        (tell["id"], 1),
        (other["id"], 0),
    ]


def test_an_order_that_is_paused_or_gone_does_not_get_the_event(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    off = _order(server, text="Una que ya estaba en pausa")
    _ok(_call(server, "presence.order.update", {"id": off["id"], "status": "paused"}))
    first, paused, gone, last = (_order(server, text=f"La número {n}") for n in range(1, 5))
    _fail(server, "Panel")
    autonomy.tick()
    _ok(_call(server, "presence.order.update", {"id": paused["id"], "status": "paused"}))
    _ok(_call(server, "presence.order.delete", {"id": gone["id"]}))
    for _ in range(5):
        autonomy.tick()
    assert [s["origin"]["order_id"] for s in started] == [first["id"], last["id"]]
    assert _inbox(server)[0]["status"] == "woke"

    # The last one left is paused: the event stays with the one that took it.
    _ok(_call(server, "presence.order.update", {"id": last["id"], "status": "active"}))
    _fail(server, "Otro")
    autonomy.tick()
    _ok(_call(server, "presence.order.update", {"id": last["id"], "status": "paused"}))
    for _ in range(3):
        autonomy.tick()
    assert [s["origin"]["order_id"] for s in started[2:]] == [first["id"]]
    item = next(item for item in _inbox(server) if item["title"] == "Otro")
    assert (item["status"], item["order_id"]) == ("woke", first["id"])

    # And with none that took it, it is kept for the owner.
    _fail(server, "Tercero")
    server._turns.has_active_turn = lambda _session: True
    autonomy.tick()
    _ok(_call(server, "presence.order.update", {"id": first["id"], "status": "paused"}))
    server._turns.has_active_turn = lambda _session: False
    autonomy.tick()
    item = next(item for item in _inbox(server) if item["title"] == "Tercero")
    assert (item["status"], item["attention"], item["action_id"]) == ("filed", "later", None)
    assert len(started) == 3


def test_several_events_for_several_orders_take_one_turn_each(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    panel = _order(server, text="Mira los paneles", words=["panel"])
    every = _order(server, text="Mira cualquier chat")
    _fail(server, "Otro", "Panel uno", "Panel dos")
    for _ in range(5):
        autonomy.tick()
    # The oldest event goes first, and its order takes all it has waiting.
    assert [s["origin"]["order_id"] for s in started] == [every["id"], panel["id"]]
    assert _told(started) == [["Otro", "Panel uno", "Panel dos"], ["Panel uno", "Panel dos"]]
    assert {item["status"] for item in _inbox(server)} == {"woke"}


def test_what_repeats_between_two_orders_reaches_both(server) -> None:
    """The first order took the event and the second waits: the same thing
    again is news for the first one too, not one more on what it already saw."""
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = time.time()
    first, second = _order(server, text="La primera"), _order(server, text="La segunda")
    again = {"session_id": _chat(server, "Panel"), "error": "x"}
    _emit(server, "turn.failed", again)
    autonomy.tick(now)
    _emit(server, "turn.failed", again)
    for seconds in (10, 20, 30):
        autonomy.tick(now + seconds)
    told = [(s["origin"]["order_id"], len(s["origin"]["events"])) for s in started]
    assert told == [(first["id"], 1), (second["id"], 2), (first["id"], 1)]
    seen = [
        item
        for order in (first, second)
        for s in started
        if s["origin"]["order_id"] == order["id"]
        for item in s["origin"]["events"]
    ]
    assert seen[:2] == seen[2:] and len(set(seen)) == 2


def test_what_an_order_did_not_get_before_the_brake_is_kept_for_the_owner(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    _order(server, text="La primera")
    _order(server, text="La segunda")
    _fail(server, "Panel")
    autonomy.tick()
    _ok(_call(server, "presence.set", {"autonomy": {"paused": True}}))
    autonomy.tick()
    [item] = _inbox(server)
    assert (item["status"], item["attention"]) == ("filed", "later")
    _ok(_call(server, "presence.set", {"autonomy": {"paused": False}}))
    autonomy.tick()
    assert len(started) == 1


def test_two_orders_take_an_event_in_two_turns_of_hers(server, monkeypatch) -> None:
    """The same, with her conversation really running."""
    script = _Script([_text("Falló el build."), _text("Te aviso: falló el panel.")])
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    presence_id = _presence(server)
    autonomy = server._turns.autonomy
    look = _order(server, text="Cuando falle un chat, mira por qué")
    tell = _order(server, text="Avísame si falla el panel")
    _fail(server, "Panel")
    _wait(lambda: [a["status"] for a in _actions(server)] == ["done", "done"], tick=autonomy.tick)
    _wait(_idle(server, presence_id))
    asked = [
        [m.content for m in request.messages if "a standing order of" in str(m.content)]
        for request in script.requests
    ]
    assert [len(wakes) for wakes in asked] == [1, 2]
    assert look["text"] in asked[0][-1] and tell["text"] in asked[1][-1]
    summaries = {action["order_id"]: action["summary"] for action in _actions(server)}
    assert summaries == {
        look["id"]: "Falló el build.",
        tell["id"]: "Te aviso: falló el panel.",
    }
    assert [item["status"] for item in _inbox(server)] == ["woke"]


def test_each_order_is_judged_by_its_own_words(server) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server, text="Solo si es el gateway")
    any_chat = _order(server, text="Cualquier chat")
    asked = _judged(
        server,
        lambda request: SimpleNamespace(
            content="YES" if "Cualquier chat" in request.messages[-1].content else "NO"
        ),
    )
    _fail(server, "Panel")
    for _ in range(3):
        server._turns.autonomy.tick()
    assert [s["origin"]["order_id"] for s in started] == [any_chat["id"]]
    assert len(asked) == 2  # once for each order, not again at every pass


def test_the_auxiliary_model_confirms_the_order(server) -> None:
    presence_id = _presence(server)
    started = _record_starts(server)
    _order(server)
    answers = ["NO", "YES"]
    sessions = []

    class _Judge:
        model_id = "aux"

        def invoke(self, request):
            sessions.append(request.session_id)
            return SimpleNamespace(content=answers.pop(0))

    server._turns.autonomy.auxiliary = lambda: _Judge()
    _emit(server, "turn.failed", {"session_id": _chat(server, "A"), "error": "x"})
    server._turns.autonomy.tick()
    assert started == []
    _emit(server, "turn.failed", {"session_id": _chat(server, "B"), "error": "y"})
    server._turns.autonomy.tick()
    assert len(started) == 1
    # OpenCode Go routes by session and refuses a call without one.
    assert sessions == [presence_id, presence_id]
    # A pause she remembers was lifted: the wake says autonomy is on.
    assert "Your autonomy is on" in started[0]["message"]


@pytest.mark.parametrize(
    "answer",
    ["YES", "yes.", "**Yes**", "__YES__", "YES, the order is about any chat and has no limits."],
)
def test_a_clear_yes_wakes_her(server, answer) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server)
    asked = _judged(server, SimpleNamespace(content=answer, stop_reason=StopReason.END_TURN))
    _fail(server, "Panel")
    server._turns.autonomy.tick()
    assert len(started) == 1
    # A model that thinks first needs room to get to its answer.
    assert asked[0].max_tokens == JUDGE_MAX_TOKENS >= 1024


@pytest.mark.parametrize(
    ("content", "stop"),
    [
        ("NO", StopReason.END_TURN),
        ("", StopReason.END_TURN),
        (None, StopReason.END_TURN),
        (" \n", StopReason.END_TURN),
        ("UNKNOWN", StopReason.END_TURN),
        ("I cannot tell from the title.", StopReason.END_TURN),
        ("YES or NO", StopReason.END_TURN),
        ("YES/NO", StopReason.END_TURN),
        ("Yesterday it failed too", StopReason.END_TURN),
        ("Hard to say YES", StopReason.END_TURN),
        # It spent its limit thinking, or was cut while it answered.
        ("", StopReason.MAX_TOKENS),
        ("YES, although", StopReason.MAX_TOKENS),
    ],
)
def test_without_a_clear_yes_the_event_is_kept_for_the_owner(server, content, stop) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server)
    _judged(server, SimpleNamespace(content=content, stop_reason=stop))
    _fail(server, "Panel")
    for _ in range(2):
        server._turns.autonomy.tick()
    assert started == []
    [item] = _inbox(server)
    assert (item["status"], item["attention"], item["order_id"]) == ("filed", "later", None)


def test_when_the_auxiliary_model_fails_the_orders_words_decide(server) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server, words=["panel"])
    _judged(server, RuntimeError("the provider is down"))
    _fail(server, "Panel", "Otro")
    server._turns.autonomy.tick()
    assert _told(started) == [["Panel"]]


# -- who may do what ----------------------------------------------------------------------


def test_only_the_owner_makes_orders_or_turns_her_back_on(server) -> None:
    _presence(server)
    autonomy = server._turns.autonomy
    autonomous = SimpleNamespace(
        origin={"kind": "automation", "source": "autonomy"},
        memory_origin="automation",
        turn_id="t-auto",
    )
    owner = SimpleNamespace(origin=None, memory_origin="owner_channel", turn_id="t-owner")
    args = {"text": "vigila los conectores", "categories": ["system"]}
    with pytest.raises(InvalidUsageError):
        autonomy.call(autonomous, "orders.create", args, None)
    order = autonomy.call(owner, "orders.create", args, None)["order"]
    with pytest.raises(InvalidUsageError):
        autonomy.call(autonomous, "orders.update", {"id": order["id"], "status": "active"}, None)
    paused = autonomy.call(
        autonomous, "orders.update", {"id": order["id"], "status": "paused"}, None
    )
    assert paused["order"]["status"] == "paused"
    assert autonomy.call(autonomous, "autonomy.pause", {}, None) == {"paused": True}
    with pytest.raises(InvalidUsageError):
        autonomy.call(autonomous, "autonomy.pause", {"paused": False}, None)
    assert autonomy.call(owner, "autonomy.pause", {"paused": False}, None) == {"paused": False}


def test_a_note_from_any_turn_of_hers_tells_the_owner(server) -> None:
    """«Avísame cuando acabe» from the owner's message or a watched chat's report."""
    session_id = _presence(server)
    autonomy = server._turns.autonomy
    seen: list[dict] = []
    server._turns.add_observer(
        lambda frame: seen.append(frame) if frame.get("event") == "presence.attention" else None
    )
    report = SimpleNamespace(
        origin={"kind": "automation", "source": "chat_report"},
        memory_origin="automation",
        turn_id="t-report",
        session_id=session_id,
    )
    told = autonomy.call(
        report, "autonomy.note", {"attention": "now", "summary": "El panel ya terminó."}, None
    )
    assert told == {"noted": True, "attention": "now"}
    item = next(i for i in _inbox(server) if i["event"] == "presence.note")
    assert item["title"] == "El panel ya terminó."
    assert item["attention"] == "now"
    assert item["status"] == "filed"
    assert item["session_id"] == session_id
    assert [f["payload"]["item"]["title"] for f in seen] == ["El panel ya terminó."]

    owner = SimpleNamespace(origin=None, memory_origin="interactive", turn_id="t-owner")
    assert autonomy.call(owner, "autonomy.note", {"attention": "log", "summary": "nada"}, None) == {
        "noted": False,
        "attention": "log",
    }
    kept = autonomy.call(owner, "autonomy.note", {"attention": "later", "summary": "Mañana"}, None)
    assert kept == {"noted": True, "attention": "later"}
    assert len(seen) == 1
    with pytest.raises(InvalidUsageError):
        autonomy.call(owner, "autonomy.note", {"attention": "soon", "summary": "x"}, None)

    hour = _local_hour(autonomy._ctx.clock.now())
    _ok(
        _call(
            server,
            "presence.set",
            {
                "autonomy": {
                    "quiet_hours": {"start": f"{hour:02d}:00", "end": f"{(hour + 1) % 24:02d}:00"}
                }
            },
        )
    )
    quiet = autonomy.call(owner, "autonomy.note", {"attention": "now", "summary": "Tarde"}, None)
    assert quiet == {"noted": True, "attention": "later"}
    assert len(seen) == 1


def test_paused_nothing_wakes_her_and_the_events_wait_for_the_owner(server) -> None:
    _presence(server)
    started = _record_starts(server)
    _order(server)
    _ok(_call(server, "presence.set", {"autonomy": {"paused": True}}))
    _emit(server, "turn.failed", {"session_id": _chat(server), "error": "x"})
    server._turns.autonomy.tick()
    assert started == []
    [item] = _inbox(server)
    assert item["status"] == "filed" and item["attention"] == "later"
    assert _ok(_call(server, "presence.get"))["presence"]["autonomy"]["paused"] is True


def test_the_days_cap_stops_wakes(server, services) -> None:
    presence_id = _presence(server)
    started = _record_starts(server)
    _order(server)
    services.ctx.db.execute(
        "INSERT INTO presence_actions (id, session_id, trigger, status, cost_usd, started_at) "
        "VALUES ('act_old', ?, 'order', 'done', 2.5, ?)",
        (presence_id, presence.now_iso(services.ctx.clock)),
    )
    _ok(_call(server, "presence.set", {"autonomy": {"budget_day_usd": 1}}))
    assert _ok(_call(server, "presence.get"))["presence"]["autonomy"]["spent_today_usd"] == 2.5
    _emit(server, "turn.failed", {"session_id": _chat(server), "error": "x"})
    server._turns.autonomy.tick()
    assert started == []


def test_a_turn_over_its_cap_stops(server, monkeypatch) -> None:
    _presence(server)
    autonomy = server._turns.autonomy
    cancelled: list[str] = []
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, tid: cancelled.append(tid))
    monkeypatch.setattr(autonomy, "turn_usage", lambda turn_id: (1000, 100, 0.8))
    _ok(_call(server, "presence.set", {"autonomy": {"budget_turn_usd": 0.5}}))
    running = {"action_id": "act_x"}
    autonomy._check_turn_cap(running, "turn-x")
    assert cancelled == ["turn-x"] and running["ended_as"] == "over_budget"


def test_the_settings_are_checked(server) -> None:
    for bad in (
        {"pulse_minutes": 7},
        {"budget_day_usd": -1},
        {"quiet_hours": {"start": "25:00", "end": "07:00"}},
        {"paused": "yes"},
        {"surprise": True},
    ):
        error = _call(server, "presence.set", {"autonomy": bad})
        assert error["ok"] is False and error["error"]["code"] == "INVALID_PARAMS", bad
    state = _ok(
        _call(
            server,
            "presence.set",
            {
                "autonomy": {
                    "quiet_hours": {"start": "22:00", "end": "7:00"},
                    "budget_turn_usd": 0.25,
                    "pulse_minutes": 30,
                }
            },
        )
    )["presence"]["autonomy"]
    assert state["quiet_hours"] == {"start": "22:00", "end": "07:00"}
    assert state["budget_turn_usd"] == 0.25 and state["pulse_minutes"] == 30
    settings = presence.autonomy(server._services.ctx)
    assert presence.in_quiet_hours(settings, 23 * 60)
    assert presence.in_quiet_hours(settings, 6 * 60 + 59)
    assert not presence.in_quiet_hours(settings, 12 * 60)


# -- «Hice sola» ----------------------------------------------------------------------------


def test_a_scheduled_run_in_her_conversation_is_logged(server) -> None:
    presence_id = _presence(server)
    autonomy = server._turns.autonomy
    _emit(
        server,
        "turn.started",
        {
            "session_id": presence_id,
            "turn_id": "turn-s",
            "origin": {"kind": "schedule", "task_id": "task-1", "name": "Resumen de la mañana"},
        },
    )
    _emit(
        server,
        "model.content.completed",
        {"session_id": presence_id, "turn_id": "turn-s", "content": "Hoy hay dos PR."},
    )
    _emit(server, "turn.completed", {"session_id": presence_id, "turn_id": "turn-s"})
    autonomy.tick()
    [action] = _actions(server)
    assert (action["trigger"], action["reason"], action["status"]) == (
        "schedule",
        "Resumen de la mañana",
        "done",
    )
    assert action["summary"] == "Hoy hay dos PR." and action["attention"] == "later"


def test_an_action_counts_the_model_calls_of_her_turn(server, services) -> None:
    """ModelInvoked carries no turn id: her calls are found by time in her conversation."""
    presence_id = _presence(server)
    autonomy = server._turns.autonomy
    _emit(
        server,
        "turn.started",
        {"session_id": presence_id, "turn_id": "turn-c", "origin": {"kind": "schedule"}},
    )
    autonomy.tick()
    stamp = presence.now_iso(services.ctx.clock)
    for seq, (inputs, outputs) in enumerate(((1000, 50), (1200, 80)), start=900):
        services.ctx.db.execute(
            "INSERT INTO session_events (id, session_id, seq, type, payload_json, created_at, "
            "turn_id) VALUES (?, ?, ?, 'ModelInvoked', ?, ?, NULL)",
            (
                f"ev{seq}",
                presence_id,
                seq,
                json.dumps(
                    {
                        "context_anchor": {"model": "unknown-model"},
                        "usage": {"input_tokens": inputs, "output_tokens": outputs},
                    }
                ),
                stamp,
            ),
        )
    _emit(server, "turn.completed", {"session_id": presence_id, "turn_id": "turn-c"})
    autonomy.tick()
    [action] = _actions(server)
    assert (action["input_tokens"], action["output_tokens"]) == (2200, 130)


def test_what_she_did_can_be_undone(server) -> None:
    presence_id = _presence(server)
    autonomy = server._turns.autonomy
    undone: list[tuple[str, str]] = []
    autonomy.undoers = {
        "archive_chat": lambda ref: undone.append(("archive_chat", ref)),
        "forget_memory": lambda ref: undone.append(("forget_memory", ref)),
    }
    _emit(
        server,
        "turn.started",
        {"session_id": presence_id, "turn_id": "turn-u", "origin": {"kind": "schedule"}},
    )
    autonomy.tick()
    turn = SimpleNamespace(turn_id="turn-u")
    autonomy.chat_opened(turn, {"session_id": "chat-9", "title": "Arreglar login"})
    _emit(
        server,
        "memory.remembered",
        {"session_id": presence_id, "turn_id": "turn-u", "memory_id": "mem-1", "text": "x"},
    )
    _emit(server, "turn.completed", {"session_id": presence_id, "turn_id": "turn-u"})
    autonomy.tick()
    [action] = _actions(server)
    assert [(s["kind"], s["state"]) for s in action["undo"]] == [
        ("archive_chat", "can"),
        ("forget_memory", "can"),
    ]
    result = _ok(_call(server, "presence.action.undo", {"id": action["id"]}))["action"]
    assert [s["state"] for s in result["undo"]] == ["undone", "undone"]
    assert undone == [("archive_chat", "chat-9"), ("forget_memory", "mem-1")]
    again = _ok(_call(server, "presence.action.undo", {"id": action["id"]}))["action"]
    assert [s["state"] for s in again["undo"]] == ["undone", "undone"]
    assert len(undone) == 2


def test_an_action_left_running_by_a_restart_is_interrupted(server, services) -> None:
    presence_id = _presence(server)
    services.ctx.db.execute(
        "INSERT INTO presence_actions (id, session_id, trigger, status, started_at) "
        "VALUES ('act_r', ?, 'order', 'running', 'x')",
        (presence_id,),
    )
    server._turns.autonomy._recover()
    assert _actions(server)[0]["status"] == "interrupted"


def test_the_pulse_wakes_her_only_with_something_kept(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = time.time()
    autonomy.tick(now)
    _ok(_call(server, "presence.set", {"autonomy": {"pulse_minutes": 15}}))
    autonomy.tick(now)
    autonomy.tick(now + 16 * 60)
    assert started == []
    _emit(server, "turn.failed", {"session_id": _chat(server), "error": "x"})
    autonomy.tick(now + 17 * 60)
    autonomy.tick(now + 33 * 60)
    assert len(started) == 1 and started[0]["origin"]["trigger"] == "pulse"


MINUTE = 60.0


def _pulse_on(server, now: float, minutes: int = 15) -> None:
    _ok(_call(server, "presence.set", {"autonomy": {"pulse_minutes": minutes}}))
    server._turns.autonomy.tick(now)


def test_what_does_not_fit_in_a_look_comes_in_the_next_one(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = time.time()
    _pulse_on(server, now)
    names = [f"Chat {n:02}" for n in range(1, 44)]
    _fail(server, *names)
    for minutes in (1, 16, 32, 48, 64):
        autonomy.tick(now + minutes * MINUTE)
    # In the order they came in (they all came in the same instant), once each.
    assert _told(started) == [names[:20], names[20:40], names[40:]]
    left = [re.findall(r"^(\d+) more are kept", s["message"], flags=re.M) for s in started]
    assert left == [["23"], ["3"], []]


def test_what_comes_in_with_a_look_is_shown_once(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = time.time()
    _pulse_on(server, now)
    _fail(server, "Panel")
    # Kept and shown in the same pass, so it is as new as the look itself.
    for minutes in (16, 32, 48):
        autonomy.tick(now + minutes * MINUTE)
    assert _told(started) == [["Panel"]]


def test_a_look_that_does_not_start_loses_nothing(server) -> None:
    _presence(server)
    started = _record_starts(server)
    begin = server._turns.start_turn
    autonomy = server._turns.autonomy
    now = time.time()
    _pulse_on(server, now)
    _fail(server, "Panel")
    autonomy.tick(now + 1 * MINUTE)

    def closed(*_args, **_kwargs):
        raise EngineProtocolError(errors.SESSION_CLOSED, "closed")

    server._turns.start_turn = closed
    autonomy.tick(now + 16 * MINUTE)
    server._turns.start_turn = begin
    for minutes in (32, 48):
        autonomy.tick(now + minutes * MINUTE)
    assert _told(started) == [["Panel"]]


def test_what_was_left_for_the_next_look_outlives_a_restart(server, services, tmp_path) -> None:
    _presence(server)
    started = _record_starts(server)
    now = time.time()
    _pulse_on(server, now)
    names = [f"Chat {n:02}" for n in range(1, 24)]
    _fail(server, *names)
    for minutes in (1, 16):
        server._turns.autonomy.tick(now + minutes * MINUTE)
    again = EngineServer(services, user_home=tmp_path / "home")
    try:
        after = _record_starts(again)
        for minutes in (20, 36, 52):
            again._turns.autonomy.tick(now + minutes * MINUTE)
    finally:
        again.close()
    assert _told(started) == [names[:20]]
    assert _told(after) == [names[20:]]


def test_a_look_is_for_what_was_kept_while_it_is_on(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = time.time()
    _fail(server, "Antes")
    autonomy.tick(now)
    _pulse_on(server, now + 1 * MINUTE)
    autonomy.tick(now + 17 * MINUTE)
    assert started == []
    _fail(server, "Durante")
    autonomy.tick(now + 18 * MINUTE)
    # Off and on again: it starts over from that moment.
    _pulse_on(server, now + 19 * MINUTE, minutes=0)
    _pulse_on(server, now + 20 * MINUTE)
    autonomy.tick(now + 36 * MINUTE)
    assert started == []
    _fail(server, "Después")
    autonomy.tick(now + 52 * MINUTE)
    assert _told(started) == [["Después"]]


def test_her_own_notes_never_wake_her_pulse(server) -> None:
    _presence(server)
    started = _record_starts(server)
    autonomy = server._turns.autonomy
    now = autonomy._ctx.clock.now()
    _ok(_call(server, "presence.set", {"autonomy": {"pulse_minutes": 15}}))
    autonomy.tick(now - 60)
    owner = SimpleNamespace(origin=None, memory_origin="interactive", turn_id="t-owner")
    autonomy.call(owner, "autonomy.note", {"attention": "later", "summary": "Para después"}, None)
    autonomy.tick(now + 16 * 60)
    assert started == []


# -- the protocol -----------------------------------------------------------------------------


def test_the_owner_manages_orders_and_marks_the_inbox_seen(server) -> None:
    _presence(server)
    order = _order(server)
    paused = _ok(_call(server, "presence.order.update", {"id": order["id"], "status": "paused"}))
    assert paused["order"]["status"] == "paused"
    bad = _call(server, "presence.order.update", {"id": order["id"], "categories": ["nope"]})
    assert bad["ok"] is False
    _ok(_call(server, "presence.order.delete", {"id": order["id"]}))
    assert _ok(_call(server, "presence.orders.list"))["orders"] == []
    assert _call(server, "presence.order.delete", {"id": order["id"]})["ok"] is False

    _emit(server, "turn.failed", {"session_id": _chat(server), "error": "x"})
    server._turns.autonomy.tick()
    [item] = _inbox(server, unseen=True)
    _ok(_call(server, "presence.inbox.seen", {"ids": [item["id"]]}))
    assert _inbox(server, unseen=True) == []
    assert _inbox(server)[0]["status"] == "seen"


@pytest.mark.parametrize("brake", ["paused", "budget", "closed"])
def test_the_pulse_does_not_show_as_new_what_an_order_of_hers_already_took(server, brake) -> None:
    _presence(server)
    started = _record_starts(server)
    begin = server._turns.start_turn
    autonomy = server._turns.autonomy
    now = time.time()
    _pulse_on(server, now)
    _order(server, text="La primera")
    _order(server, text="La segunda")
    _fail(server, "Panel")
    autonomy.tick(now + 1)
    assert _told(started) == [["Panel"]]

    # The second order's turn does not start: the event is filed again.
    if brake == "paused":
        _ok(_call(server, "presence.set", {"autonomy": {"paused": True}}))
        autonomy.tick(now + 2)
        _ok(_call(server, "presence.set", {"autonomy": {"paused": False}}))
    elif brake == "budget":
        spent = autonomy.spent_today
        _ok(_call(server, "presence.set", {"autonomy": {"budget_day_usd": 1.0}}))
        autonomy.spent_today = lambda _now: 2.0
        autonomy.tick(now + 2)
        autonomy.spent_today = spent
    else:

        def closed(*_args, **_kwargs):
            raise EngineProtocolError(errors.SESSION_CLOSED, "closed")

        server._turns.start_turn = closed
        autonomy.tick(now + 2)
        server._turns.start_turn = begin
    [item] = _inbox(server)
    assert item["status"] == "filed" and item["action_id"]

    autonomy.tick(now + 17 * MINUTE)

    assert _told(started) == [["Panel"]]


def test_an_agents_direct_chat_is_no_news_of_hers_unless_she_was_asked(server) -> None:
    _presence(server)
    made = _ok(_call(server, "agency.agent.create", {"agent": {"name": "Writer"}}))["agent"]
    got = _ok(_call(server, "agency.agent.get", {"agent_id": made["id"]}))["agent"]
    direct, chat = got["session_id"], _chat(server)
    autonomy = server._turns.autonomy

    for session_id in (direct, chat):
        _emit(server, "turn.failed", {"session_id": session_id, "error": {"message": "boom"}})
        _emit(server, "approval.requested", {"session_id": session_id})
    autonomy.tick()
    assert {item["session_id"] for item in _inbox(server)} == {chat}

    _order(server, text="Tell me when the writer fails", categories=["chat_failed"], words=["boom"])
    _emit(server, "turn.failed", {"session_id": direct, "error": {"message": "boom"}})
    autonomy.tick()
    assert direct in {item["session_id"] for item in _inbox(server)}


@pytest.mark.parametrize(
    ("tool", "kind"),
    [
        ("owner.deliver", "hand something to the owner"),
        ("environment.errand", "another of the owner's computers"),
        ("message.send", "run a tool"),
    ],
)
def test_a_request_to_an_app_is_not_told_as_a_message_that_came_in(server, tool, kind) -> None:
    _presence(server)
    chat = _chat(server)
    starts = _record_starts(server)
    _order(server, text="Tell me about requests", categories=["channel", "system"])
    payload = {"session_id": chat, "binding_id": "b1", "tool": tool, "arguments": {}}
    _emit(server, "channel.requested", payload)
    server._turns.autonomy.tick()

    item = next(i for i in _inbox(server) if i["event"] == "channel.requested")
    assert (item["category"], item["detail"]) == ("system", tool)
    _wait(lambda: starts, tick=server._turns.autonomy.tick)
    assert kind in starts[0]["message"] and "no message came in" in starts[0]["message"]


def test_what_waits_for_the_owner_leaves_once_the_chat_no_longer_does(server, monkeypatch) -> None:
    _presence(server)
    chat = _chat(server)
    starts = _record_starts(server)
    waiting: dict[str, dict[str, int]] = {chat: {"approvals": 1, "questions": 1}}
    monkeypatch.setattr(server._turns, "waiting_counts", lambda: waiting)
    autonomy, said = server._turns.autonomy, []
    monkeypatch.setattr(autonomy, "_emit", lambda name, payload: said.append((name, payload)))
    for name in ("approval.requested", "question.requested", "turn.failed"):
        _emit(server, name, {"session_id": chat})

    def unseen() -> set[str]:
        autonomy.tick()
        return {item["event"] for item in _inbox(server, unseen=True)}

    assert unseen() == {"approval.requested", "question.requested", "turn.failed"}
    waiting[chat] = {"approvals": 0, "questions": 1}
    said.clear()
    assert unseen() == {"question.requested", "turn.failed"}
    assert ("presence.autonomy.changed", {"what": "inbox"}) in said
    waiting.clear()
    assert unseen() == {"turn.failed"}

    # Answered before she was told: an order of theirs does not wake her.
    _order(server, text="Tell me when a chat waits", categories=["chat_waiting"])
    _emit(server, "approval.requested", {"session_id": _chat(server)})
    autonomy.tick()
    assert starts == []
