"""Fallback and auxiliary models (plan 0.4.0 #80)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from rinari.context.preparation import ContextPreparationError
from rinari.models.types import (
    ChatMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
)
from rinari.providers.errors import ProviderError, ProviderErrorCode, classify_stream_error
from rinari.runtime.agent import AgentLoop, _cannot_take
from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits
from rinari.runtime.model_caller import SessionModelGateway, Unfit
from rinari.shared.errors import CancelledError
from tests.unit import test_agent_loop as base
from tests.unit.test_visual_context import image

env = base.env


@dataclass
class Scripted:
    model_id: str
    scripted: list
    requests: list[ModelRequest] = field(default_factory=list)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        item = self.scripted.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _answer(text: str) -> ModelResponse:
    return ModelResponse(content=text, stop_reason=StopReason.END_TURN)


def _error(code: ProviderErrorCode) -> ProviderError:
    return ProviderError(f"provider failed: {code}", code=code, retryable=False)


def _loop(env, primary, fallback):
    gateway = SessionModelGateway(primary)
    gateway.fallback_factory = lambda: fallback
    activity: list = []
    loop = AgentLoop(
        gateway,
        env["runtime"],
        env["assembler"],
        activity_sink=lambda n, p: activity.append((n, p)),
    )
    return loop, activity, gateway


def test_a_technical_failure_goes_on_with_the_fallback_and_says_so(env) -> None:
    primary = Scripted("main", [_error(ProviderErrorCode.SERVER_ERROR)])
    fallback = Scripted("backup", [_answer("Seguí con el respaldo.")])
    loop, activity, gateway = _loop(env, primary, fallback)
    result = loop.turn(env["ctx"], "hola")
    assert result.content == "Seguí con el respaldo."
    assert fallback.requests[0].model == "backup"
    notice = next(p for n, p in activity if n == "model.fallback")
    assert notice["to_model"] == "backup" and notice["reason"] == "SERVER_ERROR"

    # The next turn tries the conversation's own model again.
    primary.scripted.append(_answer("De vuelta al principal."))
    assert loop.turn(env["ctx"], "otra").content == "De vuelta al principal."
    assert not gateway.on_fallback


def test_out_of_quota_switches_at_once(env) -> None:
    primary = Scripted("main", [_error(ProviderErrorCode.QUOTA_EXHAUSTED)])
    fallback = Scripted("backup", [_answer("ok")])
    loop, _activity, _ = _loop(env, primary, fallback)
    assert loop.turn(env["ctx"], "hola").content == "ok"
    assert len(primary.requests) == 1


def test_a_content_refusal_never_uses_the_fallback(env) -> None:
    primary = Scripted("main", [_error(ProviderErrorCode.SAFETY_BLOCK)])
    fallback = Scripted("backup", [_answer("no debería")])
    loop, activity, _ = _loop(env, primary, fallback)
    with pytest.raises(ProviderError):
        loop.turn(env["ctx"], "hola")
    assert fallback.requests == []
    assert not any(n == "model.fallback" for n, _ in activity)


def test_two_empty_answers_switch_to_the_fallback(env) -> None:
    primary = Scripted("main", [_answer(""), _answer("")])
    fallback = Scripted("backup", [_answer("Aquí estoy.")])
    loop, activity, _ = _loop(env, primary, fallback)
    result = loop.turn(env["ctx"], "hola")
    assert result.kind == "answer" and result.content == "Aquí estoy."
    assert any(p["reason"] == "empty_response" for n, p in activity if n == "model.fallback")


def test_without_a_fallback_the_failure_is_the_turns(env) -> None:
    primary = Scripted("main", [_error(ProviderErrorCode.SERVER_ERROR)])
    gateway = SessionModelGateway(primary)
    loop = AgentLoop(gateway, env["runtime"], env["assembler"])
    with pytest.raises(ProviderError):
        loop.turn(env["ctx"], "hola")


def _http_error(status: int, message: str = "something went wrong") -> ProviderError:
    import httpx

    from rinari.providers.errors import classify_http_error

    url = "https://provider.test/v1/chat/completions"
    response = httpx.Response(
        status, json={"error": {"message": message}}, request=httpx.Request("POST", url)
    )
    return classify_http_error(response, url)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_http_error(500), id="500"),
        pytest.param(_http_error(503), id="503"),
        pytest.param(_http_error(408), id="408"),
        pytest.param(_http_error(429), id="429-rate"),
        pytest.param(_http_error(402), id="402-quota"),
        pytest.param(_http_error(400, "Your credit balance is too low"), id="400-no-credit"),
        pytest.param(_http_error(403, "insufficient balance on the account"), id="403-no-credit"),
        pytest.param(ProviderError("slow", code=ProviderErrorCode.TIMEOUT), id="timeout"),
        pytest.param(
            ProviderError("cut", code=ProviderErrorCode.STREAM_INTERRUPTED), id="stream-cut"
        ),
    ],
)
def test_an_outage_or_a_spent_quota_may_move_to_the_fallback(failure) -> None:
    from rinari.runtime.agent import _fallback_reason

    assert _fallback_reason(failure) is not None


def test_a_network_error_may_move_to_the_fallback() -> None:
    from rinari.runtime.agent import _fallback_reason
    from rinari.shared.errors import NetworkError

    assert _fallback_reason(NetworkError("connection reset")) == "NETWORK"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_http_error(400, "messages: unexpected field"), id="400-bad-request"),
        pytest.param(_http_error(401, "invalid api key"), id="401"),
        pytest.param(_http_error(403, "forbidden"), id="403"),
        pytest.param(_http_error(404, "no such model"), id="404"),
        pytest.param(_http_error(405, "method not allowed"), id="405"),
        pytest.param(
            classify_stream_error({"type": "invalid_request_error", "message": "bad field"}),
            id="400-inside-the-stream",
        ),
        pytest.param(
            classify_stream_error({"code": 401, "message": "User not found."}),
            id="401-inside-the-stream",
        ),
    ],
)
def test_a_refused_request_or_credential_never_moves_the_conversation(env, failure) -> None:
    from rinari.runtime.agent import _fallback_reason

    assert _fallback_reason(failure) is None
    primary = Scripted("main", [failure])
    fallback = Scripted("backup", [_answer("no debería")])
    loop, activity, _ = _loop(env, primary, fallback)
    with pytest.raises(ProviderError):
        loop.turn(env["ctx"], "hola")
    # The history never reached the other provider.
    assert fallback.requests == []
    assert not any(n == "model.fallback" for n, _ in activity)


# -- the settings ----------------------------------------------------------------------


def test_roles_are_set_by_alias_and_cleared(app_ctx, tmp_path) -> None:
    from rinari.application.provider_service import AddProviderInput
    from rinari.application.services import build_services
    from rinari.models.roles import get_roles, set_roles

    home = tmp_path / "home"
    home.mkdir()
    services = build_services(app_ctx, user_home=home)
    services.providers.add(
        AddProviderInput(alias="fake", provider_type="openai", secret="dummy-not-real")
    )
    model = services.models.add("fake", "cheap-model", "cheap")
    assert get_roles(app_ctx) == {
        "fallback": None,
        "auxiliary": None,
        "auxiliary_compaction": False,
    }
    roles = set_roles(app_ctx, services.models, auxiliary="cheap", auxiliary_compaction=True)
    assert roles["auxiliary"] == model.id and roles["auxiliary_compaction"] is True
    assert set_roles(app_ctx, services.models, auxiliary=None)["auxiliary"] is None

    from rinari.cli.agent_runtime import _auxiliary_caller

    sentinel = object()
    assert _auxiliary_caller(services, sentinel) is sentinel
    set_roles(app_ctx, services.models, auxiliary="cheap")
    assert _auxiliary_caller(services, sentinel).model_id == model.id


# -- a fallback that can go on with the turn (2026-12 review, phase 4) ------------


@dataclass
class Able(Scripted):
    """A model that says what it can do."""

    tools: bool = True
    vision: bool = False

    def capabilities(self) -> ProviderCapabilities:
        return replace(super().capabilities(), tool_calls=self.tools, vision=self.vision)


def _told(activity: list) -> list[dict]:
    return [payload for name, payload in activity if name == "model.fallback"]


@pytest.mark.parametrize(
    "code", [ProviderErrorCode.SERVER_ERROR, ProviderErrorCode.QUOTA_EXHAUSTED]
)
@pytest.mark.parametrize(
    ("backup", "why"),
    [
        (Able("backup", [], tools=False), "tools"),
        (Able("backup", []), "images"),
        (Unfit("backup", "unlisted"), "unlisted"),
    ],
    ids=["tools", "images", "unlisted"],
)
def test_a_fallback_that_cannot_go_on_is_skipped_and_the_failure_stays(
    env, code, backup, why
) -> None:
    ctx, down = env["ctx"], _error(code)
    ctx.model_ref = "main"
    primary = Able("main", [down, down], vision=True)
    loop, activity, gateway = _loop(env, primary, backup)
    for turn in (1, 2):
        ctx.pending_images = (image(0),) if why == "images" else ()
        with pytest.raises(ProviderError) as failed:
            loop.turn(ctx, "hola")
        # What failed is the model of the conversation, and it says so.
        assert failed.value is down and not gateway.on_fallback
        # Once in each turn that would have needed it.
        assert len(_told(activity)) == turn
    told = _told(activity)[0]
    assert (told["skipped"], told["skipped_model"], told["skip_reason"]) == (True, "backup", why)
    # The one the turn stays with, for who reads only where it went.
    assert told["from_model"] == told["to_model"] == ctx.model_ref == "main"
    assert told["reason"] == code and getattr(backup, "requests", []) == []


@pytest.mark.parametrize("proxy", [False, True], ids=["it sees", "another model sees for it"])
def test_a_fallback_goes_on_with_pictures_that_can_be_seen(env, proxy) -> None:
    primary = Able("main", [_error(ProviderErrorCode.SERVER_ERROR)], vision=True)
    backup = Able("backup", [_answer("A cat.")], vision=not proxy)
    if proxy:
        backup.visual_decision = lambda: SimpleNamespace(available=True, reason=None)
    loop, activity, _ = _loop(env, primary, backup)
    env["ctx"].pending_images = (image(0),)
    assert loop.turn(env["ctx"], "what is it?").content == "A cat."
    assert "skipped" not in _told(activity)[0]


def test_tools_only_matter_to_a_turn_that_has_them() -> None:
    backup = Able("backup", [], tools=False)
    asked = ModelRequest(model="main", messages=(ChatMessage.user("hi"),))
    assert _cannot_take(backup, asked) is None


@pytest.mark.parametrize("compacts", [True, False])
def test_what_the_fallback_gets_fits_its_window(env, compacts) -> None:
    ctx, down = env["ctx"], _error(ProviderErrorCode.SERVER_ERROR)
    ctx.model_ref = "main"
    prepared: list[str] = []

    def prepare(ctx, request, caller, rebuild, emit, cancel):
        prepared.append(caller.current.model_id)
        if caller.current.model_id == "main":
            return request
        if not compacts:
            raise ContextPreparationError("It does not fit, compacted or not.")
        return replace(request, messages=request.messages[-1:])

    primary, backup = Able("main", [down]), Able("backup", [_answer("Smaller.")])
    gateway = SessionModelGateway(primary)
    gateway.fallback_factory = lambda: backup
    activity: list = []
    loop = AgentLoop(
        gateway,
        env["runtime"],
        env["assembler"],
        activity_sink=lambda name, payload: activity.append((name, payload)),
        prepare_context=prepare,
    )
    if compacts:
        assert loop.turn(ctx, "hola").content == "Smaller."
        assert [len(request.messages) for request in backup.requests] == [1]
        assert backup.requests[0].model == "backup" and "skipped" not in _told(activity)[0]
    else:
        with pytest.raises(ProviderError) as failed:
            loop.turn(ctx, "hola")
        assert failed.value is down and backup.requests == []
        assert [told["skip_reason"] for told in _told(activity)] == ["window"]
        assert gateway.current is primary and ctx.model_ref == "main"
    assert prepared == ["main", "backup"]


def _summarizing(call):
    """The conversation does not fit the fallback, which is asked to summarize it."""

    def prepare(ctx, request, caller, rebuild, emit, cancel):
        if caller.current.model_id == "backup":
            call()
        return request

    return prepare


def _wrong_key(env) -> None:
    raise _error(ProviderErrorCode.AUTH)


def _nothing_left(env) -> None:
    BudgetMeter(TurnBudgetLimits(max_model_calls=0), env["clock"]).reserve_model_call()


@pytest.mark.parametrize(
    ("call", "said"),
    [(_wrong_key, "provider failed: AUTH"), (_nothing_left, "budget exhausted")],
)
def test_a_fallback_that_fails_before_it_answers_says_why(env, call, said) -> None:
    """It was told as a window too small, or took the place of what had failed."""
    ctx, down = env["ctx"], _error(ProviderErrorCode.SERVER_ERROR)
    ctx.model_ref = "main"
    loop, activity, gateway = _loop(env, Able("main", [down]), Able("backup", []))
    loop._prepare_context = _summarizing(lambda: call(env))
    with pytest.raises(ProviderError) as failed:
        loop.turn(ctx, "hola")
    assert failed.value is down and not gateway.on_fallback and ctx.model_ref == "main"
    (told,) = _told(activity)
    assert told["skipped"] and told["skip_reason"] == "failed" and said in told["skip_message"]


def test_a_turn_stopped_while_the_fallback_gets_ready_is_stopped(env) -> None:
    def stopped() -> None:
        raise CancelledError("Stopped.")

    ctx, down = env["ctx"], _error(ProviderErrorCode.SERVER_ERROR)
    ctx.model_ref = "main"
    loop, activity, gateway = _loop(env, Able("main", [down]), Able("backup", []))
    loop._prepare_context = _summarizing(stopped)
    with pytest.raises(CancelledError):
        loop.turn(ctx, "hola")
    assert _told(activity) == [] and not gateway.on_fallback and ctx.model_ref == "main"
