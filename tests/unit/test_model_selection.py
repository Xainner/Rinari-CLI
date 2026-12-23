"""One rule to choose a model (2026-12 review, phase 2).

A model its provider listed and no longer does is no choice for new work: not
the active one, nor a default, a role or another conversation's. What already
has it keeps it and still calls it, and one real answer makes it a choice again.
Here `mx-a` is the one that leaves and `mx-b` the one that stays.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from rinari.application import model_selection as rule
from rinari.application.provider_service import AddProviderInput
from rinari.cli import agent_runtime
from rinari.models.roles import get_roles, role_caller, set_roles
from rinari.models.router import ModelRouter
from rinari.models.types import ModelResponse, ProviderCapabilities, StopReason
from rinari.providers import metadata
from rinari.providers.catalog import PROVIDER_CATALOG, product_for
from rinari.providers.errors import ProviderError
from rinari.runtime.model_caller import Unfit
from rinari.shared.errors import ModelNotListedError, ProviderDisabledError
from rinari.voice.settings import VoiceSettings
from tests.unit import test_agent_loop
from tests.unit import test_model_catalog as catalog

env = test_agent_loop.env
lists = catalog.lists
services = catalog.services
server = catalog.server
_saved = catalog._saved


def _ask(server, method: str, **params) -> dict:
    """The whole answer, for what may be refused."""
    line = {"id": f"s{next(catalog._numbers)}", "method": method, "params": params}
    return server.handle_line(json.dumps(line))


def _offer(services, lists, *ids: str) -> dict:
    lists.offer(list(ids))
    services.models.discover("main")
    return _saved(services)


def _choice(services, name: str, use: str = rule.CHAT, provider: str = "main") -> rule.Choice:
    model = _saved(services, provider)[name]
    return rule.choice(services.ctx, model, services.providers.get(provider), use)


def _chat(server, tmp_path) -> str:
    created = catalog._call(server, "session.create", cwd=str(tmp_path), chat=True)
    return created["session"]["id"]


def _active(services) -> str | None:
    model = services.providers.current().model
    return model.provider_model_id if model is not None else None


# -- a model that is gone ----------------------------------------------------------


def test_new_work_stays_on_the_default_that_left_the_list(
    services, server, lists, tmp_path
) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-a")
    mine = _chat(server, tmp_path)

    # The owner's choice is never swapped for another: it shows its state, and
    # a refusal goes to the fallback or fails by name.
    _offer(services, lists, "mx-b")
    assert _active(services) == "mx-a"
    assert services.providers.default_model(services.providers.get("main")).id == a.id
    assert services.sessions.show(_chat(server, tmp_path)).model_id == a.id
    assert services.sessions.show(mine).model_id == a.id

    back = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    assert (back.id, _active(services)) == (a.id, "mx-a")


def test_a_model_that_is_back_does_not_displace_a_later_choice(services, lists) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    services.models.use("mx-a")
    _offer(services, lists, "mx-b")
    services.models.use("mx-b")
    _offer(services, lists, "mx-a", "mx-b")
    assert _active(services) == "mx-b"


def _new_choices(a, chat: str) -> dict[str, tuple[str, dict]]:
    """Every way to choose a model through the protocol."""
    agents = {"explore": {"model": "mx-a"}}
    return {
        "active": ("model.use", {"ref": "mx-a"}),
        "fallback": ("models.roles.set", {"fallback": "mx-a"}),
        "auxiliary": ("models.roles.set", {"auxiliary": "mx-a"}),
        "conversation": ("session.model.set", {"ref": chat, "model": a.id}),
        "agent": ("agent.config.set", {"agent": "explore", "model": "mx-a"}),
        "agent fallback": ("agent.config.set", {"agent": "explore", "fallback": "mx-a"}),
        "profile": ("profile_bundle.create", {"name": "Other", "agents": agents}),
        "vision": ("vision.settings.set", {"mode": "dedicated", "model_id": "mx-a"}),
        "summaries": (
            "context.settings.set",
            {"enabled": True, "compact_at_percent": 80, "model_id": "mx-a"},
        ),
        "voice": ("voice.settings.update", {"settings": {"brain_model_id": a.id}}),
    }


WAYS = sorted(_new_choices(SimpleNamespace(id=""), ""))


@pytest.mark.parametrize("way", WAYS)
def test_a_model_that_is_gone_is_no_new_choice_until_it_answers(
    services, server, lists, tmp_path, way
) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-b")
    method, params = _new_choices(a, _chat(server, tmp_path))[way]
    _offer(services, lists, "mx-b")

    refused = _ask(server, method, **params)
    assert not refused["ok"], refused
    error = refused["error"]
    assert error["code"] == "MODEL_NOT_LISTED"
    assert error["message"] == "The provider 'main' no longer lists the model 'mx-a'"
    details = error["details"]
    assert details["reason"] == "unlisted" and details["actions"] == ["test", "choose_another"]
    assert (details["model"], details["model_id"]) == ("mx-a", a.id)
    assert details["provider_alias"] == "main" and details["unlisted_at"]
    assert "rinari models test mx-a --provider main" in details["hint"]
    assert get_roles(services.ctx)["fallback"] is None

    # The way out it names works: one answer is worth more than the list.
    assert catalog._call(server, "model.test", ref="mx-a")["ok"]
    accepted = _ask(server, method, **params)
    assert accepted["ok"], accepted


@pytest.mark.parametrize("way", [w for w in WAYS if w not in ("active", "profile")])
def test_what_already_has_a_model_that_is_gone_is_saved_as_before(
    services, server, lists, tmp_path, way
) -> None:
    """A client sends the whole form back: only what changes is a choice."""
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    method, params = _new_choices(a, _chat(server, tmp_path))[way]
    catalog._call(server, method, **params)
    _offer(services, lists, "mx-b")
    again = _ask(server, method, **params)
    assert again["ok"], again


def test_a_profile_keeps_the_models_it_had(services, server, lists) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    agents = {"explore": {"model": "mx-a"}}
    made = catalog._call(server, "profile_bundle.create", name="Other", agents=agents)["profile"]
    _offer(services, lists, "mx-b")
    agents["reviewer"] = {"model": "mx-b"}
    assert _ask(server, "profile_bundle.update", id=made["id"], agents=agents)["ok"]
    agents["reviewer"] = {"model": "mx-b", "fallback": "mx-a"}
    assert _ask(server, "profile_bundle.update", id=made["id"], agents=agents)["ok"]


def test_presence_opens_no_chat_on_a_model_that_is_gone(services, server, lists) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    services.models.use("mx-b")
    me = catalog._call(server, "presence.set", enabled=True)["presence"]["session"]["id"]
    _offer(services, lists, "mx-b")
    before = len(services.sessions.list())
    with pytest.raises(ModelNotListedError):
        server._turns.hands.open(me, {"title": "New", "message": "Hello.", "model": "mx-a"})
    assert len(services.sessions.list()) == before


def test_the_terminal_follows_the_same_rule(services, lists, tmp_path, monkeypatch) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-a")
    mine = services.sessions.new(tmp_path, forced_chat=True)
    services.models.use("mx-b")
    other = services.sessions.new(tmp_path, forced_chat=True)
    _offer(services, lists, "mx-b")
    monkeypatch.setattr(agent_runtime, "_apply_session", lambda _s, _session, record: record)

    with pytest.raises(ModelNotListedError):
        agent_runtime.switch_model(SimpleNamespace(services=services, record=other), "mx-a")
    kept = agent_runtime.switch_model(SimpleNamespace(services=services, record=mine), "mx-a")
    assert kept.model_id == a.id
    # `/provider main` goes to one it still offers.
    services.models.use("mx-b")
    services.providers.get("main")
    moved = agent_runtime.switch_provider(SimpleNamespace(services=services, record=mine), "main")
    assert moved.model_id == _saved(services)["mx-b"].id

    services.providers.set_enabled("main", False)
    with pytest.raises(ProviderDisabledError):
        agent_runtime.switch_provider(SimpleNamespace(services=services, record=other), "main")


def _roles(services, lists, tmp_path) -> tuple[dict, object]:
    """Every role put on `mx-a`, for a conversation on `mx-b`."""
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-b")
    record = services.sessions.new(tmp_path, forced_chat=True)
    services.models.set_vision(a.id, True)
    set_roles(services.ctx, services.models, fallback="mx-a", auxiliary="mx-a")
    services.agent_configs.set("explore", model="mx-a")
    from rinari.application.vision import configure
    from rinari.context.settings import save

    configure(services, {"mode": "dedicated", "model_id": "mx-a"})
    save(services, {"enabled": True, "compact_at_percent": 80, "model_id": "mx-a"})
    VoiceSettings(services).update({"brain_model_id": a.id})
    return a, record


def _who(services, server, record) -> dict[str, str | None]:
    """The model each role would call now, by its provider's name for it."""
    from rinari.application.vision import settings, specialist
    from rinari.context.settings import summarizer

    main = agent_runtime._caller_for(services, record).main
    router = ModelRouter(services.providers, services.models)
    callers = {
        "fallback": agent_runtime._fallback_caller(services, record),
        "auxiliary": role_caller(services.ctx, router, "auxiliary"),
        "agent": agent_runtime.caller_for_agent(services, record, "explore"),
        "vision": specialist(services, main, settings(services)),
        "summaries": summarizer(services.ctx, main),
        "voice": server._voice._brain(record, VoiceSettings(services).get()),
    }
    names = {m.id: name for name, m in _saved(services).items()}

    def name(caller) -> str | None:
        if caller is None or isinstance(caller, Unfit):
            return None
        caller = getattr(caller, "main", caller)
        return names[getattr(caller, "model_id", None) or caller.id]

    return {role: name(caller) for role, caller in callers.items()}


def test_a_role_passes_over_a_model_that_is_gone_until_it_answers(
    services, server, lists, tmp_path
) -> None:
    a, record = _roles(services, lists, tmp_path)
    everywhere = {
        role: "mx-a" for role in ("fallback", "auxiliary", "agent", "vision", "summaries", "voice")
    }
    assert _who(services, server, record) == everywhere

    _offer(services, lists, "mx-b")
    assert _who(services, server, record) == {
        **dict.fromkeys(everywhere),
        "summaries": "mx-b",  # the conversation's own model writes them
    }
    assert get_roles(services.ctx)["fallback"] == a.id  # what the owner chose stays written

    # Chosen on purpose, and it answers: it is used though the list lacks it.
    assert services.models.test("mx-a").ok
    assert _who(services, server, record) == everywhere


def _streamed(text: str) -> httpx.Response:
    said = [{"delta": {"content": text}}, {"delta": {}, "finish_reason": "stop"}]
    lines = [json.dumps({"choices": [piece]}) for piece in said] + ["[DONE]"]
    return httpx.Response(200, text="".join(f"data: {line}\n\n" for line in lines))


def test_a_conversation_keeps_its_model_and_still_calls_it(
    services, server, lists, tmp_path, monkeypatch
) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-a")
    chat = _chat(server, tmp_path)
    _offer(services, lists, "mx-b")
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return lists(request)
        body = json.loads(request.content)
        asked.append(body["model"])
        return _streamed("Hello.") if body.get("stream") else lists(request)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(agent_runtime, "ModelRouter", partial(ModelRouter, http_client=client))
    assert _ask(server, "session.turn.start", session_id=chat, message="hello")["ok"]
    seen: dict[str, dict] = {}
    deadline = time.time() + 30
    while time.time() < deadline and not {"turn.completed", "turn.failed"} & set(seen):
        seen |= {e["event"]: e["payload"] for e in server.drain_events()}
        time.sleep(0.02)
    assert "turn.completed" in seen, seen.get("turn.failed", list(seen))
    assert not {"approval.requested", "question.asked"} & set(seen)
    assert asked[0] == "mx-a"
    assert services.sessions.show(chat).model_id == a.id
    # That answer is also what makes it a choice again.
    assert _choice(services, "mx-a").reason == "works_unlisted"


# -- when the provider says that it has no such model ------------------------------------


def _refused(status: int, body: object, model: str | None = "mx-a"):
    from rinari.providers.errors import classify_http_error

    response = httpx.Response(status, json=body)
    return classify_http_error(response, f"{catalog.HOST}/chat/completions", model=model)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"error": {"message": "The model `mx-a` does not exist", "code": "model_not_found"}}),
        (404, {"error": {"type": "not_found_error", "message": "model: mx-a"}}),
        (404, [{"error": {"status": "NOT_FOUND", "message": "models/mx-a is not found for v1"}}]),
        (404, {"error": {"message": "model 'mx-a' not found", "code": None}}),
        (404, {"message": "The model `mx-a` does not exist.", "type": "NotFoundError"}),
        (404, {"error": {"message": "No endpoints found for mx-a.", "code": 404}}),
        (404, {"error": {"message": "Model not found, inaccessible or not deployed"}}),
        (404, {"error": {"message": "Not found the model mx-a or Permission denied"}}),
        (400, {"error": {"message": "mx-a is not a valid model ID", "code": 400}}),
        (400, {"error": {"message": "Model Not Exist", "code": "invalid_request_error"}}),
        (400, {"object": "error", "message": "Invalid model: mx-a", "type": "invalid_model"}),
        (400, {"code": 20012, "message": "Model does not exist. Please check it carefully."}),
        (400, {"error": {"message": "Unable to access it", "code": "model_not_available"}}),
        (400, {"error": {"message": "It was retired", "code": "model_decommissioned"}}),
        (400, {"error": {"message": "Invalid model name passed in model=mx-a"}}),
        (400, {"detail": "The model mx-a does not exist"}),
        (410, {"error": "mx-a is gone since May"}),
    ],
)
def test_a_provider_without_the_model_is_told_in_plain_words(status, body) -> None:
    from rinari.engine_protocol.errors import from_rinari_error
    from rinari.providers.errors import ProviderErrorCode

    failure = _refused(status, body)
    assert failure.error_code is ProviderErrorCode.MODEL_NOT_FOUND
    assert failure.message.startswith("The provider says it does not offer the model 'mx-a': ")
    assert "HTTP" not in failure.message and not failure.retryable
    told = from_rinari_error(failure).details
    assert told["model_missing"] is True and told["actions"] == ["test", "choose_another"]
    assert "rinari models test mx-a" in told["hint"] and "rinari models list" in told["hint"]
    assert (told["model"], told["http_status"]) == ("mx-a", status)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"detail": "Not Found"}),
        (404, {"error": {"message": "Unknown request URL: POST /v1/chat/completions"}}),
        (404, {"error": {"message": "POST /v1beta/models/mx-a:generateContent is no route"}}),
        (404, {"error": {"message": "This model is only supported in v1/responses"}}),
        (404, {"error": {"message": "No endpoints found that support tool use"}}),
        (404, {"error": {"message": "mx-a does not support tools"}}),
        (404, {"error": {"message": "mx-a is not supported in v1/chat/completions"}}),
        (404, {"error": {"message": "No endpoints found for mx-a that support image input"}}),
        (400, {"error": {"message": "mx-a does not support the parameter 'top_k'"}}),
        (
            400,
            {"error": {"message": "Invalid model output format", "code": "invalid_model_output"}},
        ),
        (400, {"error": {"message": "Unsupported parameter with this model", "code": "x"}}),
        (400, {"error": {"message": "Model does not support this protocol"}}),
        (400, {"detail": [{"loc": ["body"], "msg": "model not found"}]}),
        (503, {"error": {"message": "No channel for mx-a now", "code": "model_not_found"}}),
        (403, {"error": {"message": "You may not use the model mx-a"}}),
    ],
)
def test_another_refusal_is_not_blamed_on_the_model(status, body) -> None:
    failure = _refused(status, body)
    assert "model_missing" not in failure.details
    assert f"HTTP {status}" in failure.message


@pytest.mark.parametrize(
    ("status", "body", "refused", "kind"),
    [
        (400, {"error": {"message": "temperature is invalid"}}, "request", "INVALID_REQUEST"),
        (400, {"error": {"message": "bad input_schema"}}, "request", "INVALID_TOOL_SCHEMA"),
        (415, {"error": {"message": "send JSON"}}, "request", "INVALID_REQUEST"),
        (404, {"detail": "Not Found"}, "route", "ROUTE_NOT_FOUND"),
        (405, {"detail": "Method Not Allowed"}, "route", "ROUTE_NOT_FOUND"),
        (404, {"error": {"message": "model 'mx-a' not found"}}, "model", "MODEL_NOT_FOUND"),
        # Who asks, how much, or a server that fails: nothing was refused for what it is.
        (401, {"error": {"message": "bad key"}}, None, "AUTH"),
        (402, {"error": {"message": "no credit"}}, None, "QUOTA_EXHAUSTED"),
        (408, {}, None, "TIMEOUT"),
        (409, {}, None, "SERVER_ERROR"),
        (429, {}, None, "RATE_LIMIT"),
        (503, {}, None, "SERVER_ERROR"),
    ],
)
def test_a_wrong_request_a_missing_route_and_a_missing_model_are_three_things(
    status, body, refused, kind
) -> None:
    from rinari.engine_protocol.errors import from_rinari_error
    from rinari.providers.errors import failure_kind

    failure = _refused(status, body)
    assert from_rinari_error(failure).details.get("refused") == refused
    assert failure_kind(failure) == kind
    # A question that was not to a model, like a list, has nothing to tell apart.
    assert "refused" not in _refused(status, body, model=None).details


def test_what_is_not_found_inside_a_stream_is_not_its_address() -> None:
    """The answer had started, so something answers there."""
    from rinari.providers.errors import classify_stream_error

    failure = classify_stream_error(
        {"type": "not_found_error", "message": "No previous answer with that id"}, model="mx-a"
    )
    assert failure.details["refused"] == "request" and failure.hint is None


def test_a_missing_model_inside_a_stream_is_told_the_same_way() -> None:
    from rinari.providers.errors import classify_stream_error

    for said in (
        {"code": "model_not_found", "message": "no such thing"},
        {"type": "ModelNotFoundError", "message": "no such thing"},
        {"type": "invalid_model", "message": "Invalid model: mx-a"},
    ):
        failure = classify_stream_error(said, model="mx-a")
        assert failure.details["model_missing"] is True, said
        assert failure.message.startswith("The provider says it does not offer the model 'mx-a'")


def test_a_provider_without_the_model_gets_its_list_read_again_and_only_its_own(
    services, server, lists
) -> None:
    catalog._provider(services, "part", endpoint=catalog.OTHER)
    lists.offer(["mx-a", "mx-b"])
    lists.offer(["mx-seen"], catalog.OTHER)
    services.models.discover("main")
    services.models.discover("part")
    model = _saved(services)["mx-a"]
    waiting: list = []
    services.models.catalog.later = waiting.append
    lists.asked.clear()
    lists.offer(["mx-b"])
    services.ctx.clock.advance(3600)

    def call(status: int, message: str) -> None:
        lists.says = httpx.Response(status, json={"error": {"message": message}})
        with pytest.raises(ProviderError):
            catalog._ask(services, model)

    # Neither a wrong request nor an address with nothing there is about its models.
    call(400, "temperature is invalid")
    call(404, "Not Found")
    call(404, "mx-a does not support tools")
    assert waiting == []
    call(404, "The model `mx-a` does not exist")
    call(404, "The model `mx-a` does not exist")
    # Whoever called did not wait for it, and two calls read one list.
    assert lists.asked == [] and len(waiting) == 1
    waiting.pop()()
    assert [request.url.host for request in lists.asked] == [httpx.URL(catalog.HOST).host]
    assert _saved(services)["mx-a"].listed is False
    # It says the same for a while: the list was just read.
    call(404, "The model `mx-a` does not exist")
    assert waiting == []
    services.ctx.clock.advance(3600)
    call(404, "The model `mx-a` does not exist")
    assert len(waiting) == 1


def _loses_its_model(env):
    from tests.unit.test_model_roles import Scripted, _answer, _loop

    missing = _refused(404, {"error": {"message": "gone", "code": "model_not_found"}})
    primary = Scripted("main", [missing])
    backup = Scripted("backup", [_answer("Done with the backup.")])
    loop, activity, _ = _loop(env, primary, backup)
    return loop, backup, activity


@pytest.mark.parametrize(
    ("state", "moves"),
    [
        ({"unattended": True}, True),
        ({"attended": True}, False),
        ({}, False),
        ({"attended": True, "default_left_list": True}, True),
    ],
    ids=["nobody waits", "the owner waits", "a terminal", "the default left the list"],
)
def test_only_work_nobody_waits_for_moves_on_from_a_missing_model(env, state, moves) -> None:
    """With the owner there the turn says it and they choose: no other model
    gets the conversation on its own."""
    from rinari.tools.definition import TurnState

    turn_state = TurnState()
    for name, value in state.items():
        setattr(turn_state, name, value)
    env["ctx"].tool_ctx = replace(env["ctx"].tool_ctx, turn_state=turn_state)
    loop, backup, activity = _loses_its_model(env)
    if not moves:
        with pytest.raises(ProviderError, match="does not offer the model"):
            loop.turn(env["ctx"], "go")
        assert backup.requests == []
        return
    assert loop.turn(env["ctx"], "go").content == "Done with the backup."
    notice = next(payload for name, payload in activity if name == "model.fallback")
    assert notice["reason"] == "MODEL_NOT_FOUND" and notice["to_model"] == "backup"
    # An address that answers 404 says nothing of the model: nobody moves.
    from rinari.runtime.agent import _fallback_reason

    assert _fallback_reason(_refused(404, {"detail": "Not Found"}), unattended=True) is None


@pytest.mark.parametrize(
    ("said", "attended", "unattended"),
    [(True, True, False), (False, False, True), (None, False, False)],
)
def test_the_turn_knows_whether_somebody_waits_for_it(
    services, tmp_path, said, attended, unattended
) -> None:
    """The Engine says it of each turn, and a terminal says neither."""
    states = []

    class Model:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True)

        def invoke(self, request):
            state = session.context.tool_ctx.turn_state
            states.append((state.attended, state.unattended))
            return ModelResponse(content="ok", stop_reason=StopReason.END_TURN)

    services.models.add("main", "mx-mine", "mine")
    services.models.use("mine")
    record = services.sessions.new(tmp_path, forced_chat=True)
    session = agent_runtime.build_agent_session(
        services, record, interactive=False, model_caller=Model()
    )
    session.next_turn_attended = said
    agent_runtime.run_turn(session, "hello")
    agent_runtime.run_turn(session, "again")
    assert states[0] == (attended, unattended)
    assert states[-1] == (False, False)  # what was said was of that turn


# -- what nobody vouches for --------------------------------------------------------


def test_a_model_that_only_works_off_the_list_is_never_picked_unasked(services, lists) -> None:
    _offer(services, lists, "mx-b", "mx-a")
    _offer(services, lists, "mx-b")
    assert services.models.test("mx-a").ok
    choice = _choice(services, "mx-a")
    assert (choice.selectable, choice.reason, choice.verified) == (True, "works_unlisted", True)
    assert choice.actions == ("test",)
    services.models.remove("mx-b")
    assert _active(services) is None

    services.models.use("mx-a")
    assert _active(services) == "mx-a"


def test_a_later_absence_is_final_again_after_an_answer(services, lists) -> None:
    """It answered, came back to the list and left it again: that answer is old."""
    _offer(services, lists, "mx-a", "mx-b")
    _offer(services, lists, "mx-b")
    assert services.models.test("mx-a").ok
    _offer(services, lists, "mx-a", "mx-b")
    _offer(services, lists, "mx-b")
    assert _choice(services, "mx-a").reason == "unlisted"


def test_a_model_added_by_hand_is_a_choice_no_list_takes_away(services, lists) -> None:
    services.models.add("main", "mx-mine", "mine")
    services.models.use("mine")
    _offer(services, lists, "mx-b")
    choice = _choice(services, "mx-mine")
    assert (choice.selectable, choice.reason, choice.verified) == (True, "not_verified", False)
    assert choice.actions == ("test", "refresh")
    assert _saved(services)["mx-mine"].availability == "unavailable"  # for older clients
    assert _active(services) == "mx-mine"

    # Not even once it was listed: the owner put it there.
    _offer(services, lists, "mx-mine", "mx-b")
    assert _choice(services, "mx-mine").reason == "listed"
    _offer(services, lists, "mx-b")
    assert _choice(services, "mx-mine").reason == "not_verified"


def test_what_nobody_vouches_for_comes_after_what_the_provider_lists(services, lists) -> None:
    provider = services.providers.get("main")
    catalog._estimated(services.models, "mx-doc", "mx-doc-2")
    services.models.discover("main")
    choice = _choice(services, "mx-doc")
    assert (choice.selectable, choice.reason, choice.verified) == (True, "not_verified", False)
    assert rule.first_choice(services.ctx, provider).provider_model_id == "mx-doc"

    services.models.catalog._read = services.models._read_listing
    _offer(services, lists, "mx-b")
    assert rule.first_choice(services.ctx, provider).provider_model_id == "mx-b"
    services.models.remove("mx-b")
    assert rule.first_choice(services.ctx, provider).provider_model_id == "mx-doc"


def test_one_that_answered_comes_before_one_nobody_vouches_for(services, lists) -> None:
    catalog._estimated(services.models, "mx-doc", "mx-doc-2")
    services.models.discover("main")
    assert services.models.test("mx-doc-2").ok
    choice = _choice(services, "mx-doc-2")
    assert (choice.reason, choice.verified, choice.actions) == ("answered", True, ())
    provider = services.providers.get("main")
    assert rule.first_choice(services.ctx, provider).provider_model_id == "mx-doc-2"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"error": {"message": "bad key"}}),
        httpx.Response(503, text="busy"),
        httpx.Response(200, text="<html>login</html>"),
        httpx.Response(200, json={"data": [{"id": "mx-b"}, {"name": "no id"}]}),
    ],
    ids=["expired sign-in", "outage", "no list", "partial list"],
)
def test_a_problem_of_the_provider_takes_no_model_away(services, lists, answer) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    services.models.use("mx-a")
    lists.offer(answer)
    services.models.refresh("main")
    choice = _choice(services, "mx-a")
    assert (choice.selectable, choice.reason, choice.verified) == (True, "listed", True)
    assert _active(services) == "mx-a"


def test_another_account_settles_nothing_until_it_answers(services, lists) -> None:
    """What the previous account offered is neither a choice vouched for nor gone."""
    _offer(services, lists, "mx-a", "mx-b")
    _offer(services, lists, "mx-b")
    services.models.use("mx-b")
    services.providers.set_auth("main", secret="sk-second-not-real")
    for name in ("mx-a", "mx-b"):
        choice = _choice(services, name)
        assert (choice.selectable, choice.reason) == (True, "not_verified"), name
    assert _active(services) == "mx-b"


def test_profiles_saved_before_this_keep_their_meaning(services, lists) -> None:
    """Nobody noted where they came from nor whether the last list was whole."""
    _offer(services, lists, "mx-a", "mx-b", "mx-c")
    db = services.ctx.db
    db.execute("UPDATE models SET origin = NULL, listed = NULL, unlisted_at = NULL")
    db.execute("UPDATE models SET availability = 'unavailable' WHERE provider_model_id = 'mx-a'")
    db.execute(
        "UPDATE models SET availability = 'unavailable', listed_at = NULL "
        "WHERE provider_model_id = 'mx-c'"
    )
    db.execute("DELETE FROM provider_catalogs")
    assert _choice(services, "mx-b").reason == "listed"
    # An absence noted before may come from an answer that was no list.
    assert _choice(services, "mx-a").reason == "not_verified"
    assert _choice(services, "mx-c").reason == "not_verified"

    # The next whole list settles it for what the provider once listed.
    _offer(services, lists, "mx-b")
    assert _choice(services, "mx-a").reason == "unlisted"
    assert _choice(services, "mx-c").reason == "not_verified"


# -- a provider the owner turned off --------------------------------------------------


def test_a_provider_turned_off_is_respected_everywhere(services, server, lists, tmp_path) -> None:
    _a, _record = _roles(services, lists, tmp_path)
    catalog._provider(services, "second", catalog.OTHER)
    lists.offer(["mx-z"], catalog.OTHER)
    services.models.discover("second")
    services.models.use("mx-z")
    record = services.sessions.new(tmp_path, forced_chat=True)
    services.providers.set_enabled("main", False)

    choice = _choice(services, "mx-a")
    assert (choice.selectable, choice.reason) == (False, "provider_off")
    assert choice.actions == ("enable_provider", "choose_another")
    names = {m.id: name for name, m in _saved(services, "second").items()}
    main = agent_runtime._caller_for(services, record).main
    from rinari.application.vision import settings, specialist
    from rinari.context.settings import summarizer

    router = ModelRouter(services.providers, services.models)
    assert agent_runtime._fallback_caller(services, record) == Unfit(_a.id, "provider_off")
    assert role_caller(services.ctx, router, "auxiliary") is None
    assert agent_runtime.caller_for_agent(services, record, "explore") is None
    assert specialist(services, main, settings(services)) is None
    assert names[summarizer(services.ctx, main).model_id] == "mx-z"
    assert server._voice._brain(record, VoiceSettings(services).get()) is None
    refused = _ask(server, "models.roles.set", fallback="mx-b")
    assert refused["error"]["code"] == "PROVIDER_DISABLED"


def test_neither_the_voice_nor_an_image_connector_uses_a_provider_turned_off(
    services, server
) -> None:
    from rinari.images.connectors import ImageConnectorError
    from rinari.images.service import ImageService

    off = {}
    for alias, product in (("talks", "openai"), ("paints", "openrouter")):
        preset = next(preset for preset in PROVIDER_CATALOG if preset.key == product)
        off[alias] = services.providers.add(
            AddProviderInput(
                alias=alias,
                provider_type=preset.provider_type,
                secret="sk-not-real",
                endpoint=preset.base_url,
                settings={"product_id": product},
            )
        )
    images = ImageService(services)
    entry = {"id": "x", "label": "Painter", "kind": "openrouter", "model": "mx-paint"}
    entry["provider_id"] = off["paints"].id
    assert images.build(entry) is not None
    voice = server._voice
    config = {**voice.settings.get(), "layer": "gpt-live", "provider_id": off["talks"].id}
    assert voice._secret(config)[1] == "sk-not-real"
    assert [c["name"] for c in voice.settings.connections("gpt-live")] == ["talks"]

    for provider in off.values():
        services.providers.set_enabled(provider.id, False)
    with pytest.raises(ProviderDisabledError):
        voice._secret(config)
    assert voice.settings.connections("gpt-live") == []
    with pytest.raises(ImageConnectorError, match="turned off"):
        images.build(entry)


# -- what a model serves for -----------------------------------------------------------


@pytest.fixture
def public(services, monkeypatch) -> dict:
    """What the public catalog says of each model, written by the test."""
    entries: dict = {}
    snapshot = {"source": "test", "updated_at": "2026-01-01", "models": {}}
    snapshot["models"][product_for(services.providers.get("main"))] = entries
    monkeypatch.setattr(metadata, "catalog", lambda: snapshot)
    return entries


def _makes(*kinds: str) -> dict:
    return {"modalities": {"input": ["text"], "output": list(kinds)}}


def test_the_first_model_of_a_list_is_not_the_default_when_it_only_paints(
    services, lists, public
) -> None:
    public["mx-paint"] = _makes("image")
    saved = _offer(services, lists, "mx-paint", "mx-chat")
    assert services.providers.get("main").default_model_id == saved["mx-chat"].id
    services.providers.use("main")
    assert _active(services) == "mx-chat"
    # Chosen on purpose it is the owner's choice: a wrong note must not stop them.
    assert services.models.use("mx-paint").model.id == saved["mx-paint"].id
    assert _active(services) == "mx-paint"


def test_a_provider_with_nothing_to_talk_to_gets_its_default_when_there_is_one(
    services, lists, public
) -> None:
    public["mx-paint"] = _makes("image")
    _offer(services, lists, "mx-paint")
    assert services.providers.get("main").default_model_id is None
    saved = _offer(services, lists, "mx-paint", "mx-chat")
    assert services.providers.get("main").default_model_id == saved["mx-chat"].id


def test_a_model_known_to_use_tools_goes_first(services, lists, public) -> None:
    """A public catalog says of a model that only makes embeddings what it says
    of an old one that talks: text, and no tools."""
    public["mx-embed"] = {**_makes("text"), "tool_call": False}
    public["mx-tools"] = {**_makes("text"), "tool_call": True}
    _offer(services, lists, "mx-embed", "mx-plain", "mx-tools")
    provider = services.providers.get("main")
    order = []
    while (model := rule.first_choice(services.ctx, provider)) is not None:
        order.append(model.provider_model_id)
        services.models.remove(model.id)
    assert order == ["mx-tools", "mx-plain", "mx-embed"]


def test_what_a_model_serves_for_is_said_only_when_something_says_it(
    services, lists, public
) -> None:
    public["mx-paint"] = _makes("image")
    public["mx-both"] = _makes("text", "image")
    public["mx-tools"] = {"tool_call": True}
    public["mx-old"] = {**_makes("text"), "tool_call": False}
    _offer(services, lists, "mx-plain", "mx-paint", "mx-both", "mx-tools", "mx-old")
    provider = services.providers.get("main")

    def serves(name: str) -> dict:
        said = rule.uses(provider, _saved(services)[name])
        return {use: value for use, value in said.items() if value is not None}

    talks = ("chat", "auxiliary")
    works = ("subagent", "fallback")
    assert serves("mx-plain") == {}
    assert serves("mx-paint") == {
        **dict.fromkeys(talks + works, False),
        "vision": False,
        "image": True,
    }
    assert serves("mx-both") == {"vision": False, "image": True}
    assert serves("mx-tools") == dict.fromkeys(talks + works, True)
    assert serves("mx-old") == {**dict.fromkeys(works, False), "vision": False, "image": False}

    # A real answer settles that it writes, whatever a catalog says.
    assert services.models.test("mx-plain").ok
    catalog._ask(services, _saved(services)["mx-paint"])
    for name in ("mx-plain", "mx-paint"):
        assert serves(name)["chat"] is True
    # What the owner declared of its vision outranks what others say.
    services.models.set_vision("mx-both", True)
    assert serves("mx-both")["vision"] is True


def test_a_role_is_not_filled_by_a_model_that_cannot_do_it(
    services, lists, tmp_path, public
) -> None:
    public["mx-paint"] = _makes("image")
    _offer(services, lists, "mx-chat", "mx-paint")
    services.models.use("mx-chat")
    record = services.sessions.new(tmp_path, forced_chat=True)
    set_roles(services.ctx, services.models, fallback="mx-paint", auxiliary="mx-paint")
    router = ModelRouter(services.providers, services.models)
    paints = _saved(services)["mx-paint"].id
    assert agent_runtime._fallback_caller(services, record) == Unfit(paints, "not_for_text")
    assert role_caller(services.ctx, router, "auxiliary") is None
