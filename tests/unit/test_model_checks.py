"""What a test of a model finds out, one thing at a time (2026-12 review, phase 4).

The provider is a transport the test writes: it keeps what it was asked, so what
was never asked for can be checked too.
"""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from typer.testing import CliRunner

from rinari.application.model_service import ModelService, ModelTestResult
from rinari.cli.main import app
from rinari.engine_protocol import protocol
from rinari.providers.errors import invoke_with_retry
from tests.unit import test_model_catalog as catalog
from tests.unit import test_model_sync as sync

services = catalog.services
server = catalog.server
_call = catalog._call
_news = catalog._news
_said = catalog._said
_saved = catalog._saved


class Provider(catalog.Lists):
    """`says` can also be a function of what was asked. The list is only given
    to who signs in, unless `public`."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict] = []
        self.public = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            answer = super().__call__(request)
            signed = "authorization" in request.headers
            return answer if signed or self.public else _refused(401, "no key")
        self.calls.append(json.loads(request.content))
        return self.says(self.calls[-1]) if callable(self.says) else super().__call__(request)


@pytest.fixture
def lists(monkeypatch) -> Provider:
    monkeypatch.setitem(invoke_with_retry.__kwdefaults__, "sleep", lambda seconds: None)
    return Provider()


def _refused(status: int, message: str, **more) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, **more}})


def _calls_the_tool(arguments: str = "{}") -> httpx.Response:
    function = {"name": "confirm", "arguments": arguments}
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }
    return httpx.Response(
        200, json={"choices": [{"message": message, "finish_reason": "tool_calls"}]}
    )


def _cut() -> httpx.Response:
    choice = {"message": {"role": "assistant", "content": None}, "finish_reason": "length"}
    usage = {"prompt_tokens": 9, "completion_tokens": 256}
    return httpx.Response(200, json={"choices": [choice], "usage": usage})


def _without_tools(refusal: httpx.Response):
    """A model that answers, behind a server that does not take tools."""
    return lambda asked: refusal if asked.get("tools") else _said("OK")


def _told(found: dict) -> dict[str, str]:
    """Each thing as `result: reason`."""
    checks = found["checks"]
    return {thing: f"{check['result']}: {check['reason']}" for thing, check in checks.items()}


# -- a model that writes -------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "tools", "words"),
    [
        (_calls_the_tool(), "yes: called", "calls tools"),
        (_calls_the_tool("{not json"), "no: garbled", "cannot be read"),
        (_said("OK"), "no: not_called", "did not call"),
        (_cut(), "unknown: cut", "ran out of room"),
    ],
)
def test_one_call_tells_whether_it_answers_and_whether_it_calls_tools(
    services, lists, reply, tools, words
) -> None:
    services.models.add("main", "mx-a", "mx-a")
    lists.says = reply
    result = services.models.test("mx-a")
    assert result.ok and not result.failed
    assert result.detail.startswith("works · chat protocol · ") and words in result.detail
    assert _told(result.found) == {
        "reached": "yes: responded",
        "signed_in": "yes: accepted",
        "listed": "not_tried: not_needed",
        "answered": "yes: replied",
        "tools": tools,
    }
    (asked,) = lists.calls
    (offered,) = asked["tools"]
    assert offered["function"]["name"] == "confirm"
    assert lists.asked == []


@pytest.mark.parametrize(
    "refusal",
    [
        _refused(400, "registry/mx-a:latest does not support tools"),
        _refused(404, "No endpoints found that support tool use."),
        _refused(422, "tools: Extra inputs are not permitted"),
        _refused(500, "tools param requires a template flag"),
    ],
    ids=lambda refusal: str(refusal.status_code),
)
def test_a_refusal_of_tools_is_tried_once_without_them_and_told(services, lists, refusal) -> None:
    services.models.add("main", "mx-a", "mx-a")
    lists.says = _without_tools(refusal)
    result = services.models.test("mx-a")
    assert result.ok and not result.failed, result.detail
    assert result.detail.endswith("takes no tools")
    told = _told(result.found)
    assert (told["answered"], told["tools"]) == ("yes: replied", "no: refused")
    assert [bool(asked.get("tools")) for asked in lists.calls][-2:] == [True, False]
    # What is kept is how it went, not how it got there.
    model = services.models.resolve("mx-a")
    assert (model.check_kind, model.check_error) == ("test", None) and model.answered_at


def test_a_model_that_says_nothing_only_when_offered_a_tool_answers(services, lists) -> None:
    services.models.add("main", "mx-a", "mx-a")
    lists.says = _without_tools(_said(""))
    result = services.models.test("mx-a")
    assert result.ok and _told(result.found)["tools"] == "no: empty"
    lists.says = _said("")
    result = services.models.test("mx-a")
    assert not result.ok and result.failed
    assert _told(result.found)["answered"] == "no: EMPTY_RESPONSE"


def _breaks(error: type[Exception]):
    def fail(asked: dict) -> httpx.Response:
        raise error("no way there")

    return fail


@pytest.mark.parametrize(
    ("says", "reached", "signed_in", "answered"),
    [
        (_breaks(httpx.ConnectError), "no: NETWORK", "not_tried", "not_tried: not_reached"),
        (_breaks(httpx.ConnectTimeout), "no: TIMEOUT", "not_tried", "not_tried: not_reached"),
        # It may have got there: nobody knows.
        (_breaks(httpx.ReadTimeout), "unknown: TIMEOUT", "unknown", "no: TIMEOUT"),
        (_refused(401, "bad key"), "yes: responded", "no: AUTH", "not_tried: not_signed_in"),
        (_refused(402, "no credit"), "yes: responded", "yes", "no: QUOTA_EXHAUSTED"),
        (_refused(429, "slow down"), "yes: responded", "unknown", "no: RATE_LIMIT"),
        (_refused(503, "busy"), "yes: responded", "unknown", "no: SERVER_ERROR"),
        (
            _refused(404, "The model does not exist", code="model_not_found"),
            "yes: responded",
            "unknown",
            "no: MODEL_NOT_FOUND",
        ),
    ],
)
def test_a_failure_tells_how_far_the_test_got(
    services, lists, says, reached, signed_in, answered
) -> None:
    services.models.add("main", "mx-a", "mx-a")
    lists.says = says
    result = services.models.test("mx-a")
    assert not result.ok and result.failed
    told = _told(result.found)
    assert told["reached"] == reached
    assert told["signed_in"].startswith(signed_in)
    assert told["answered"] == answered
    assert told["tools"].startswith("not_tried")
    # None of these is about the tool: it is not asked again without it.
    assert all(asked.get("tools") for asked in lists.calls)
    assert services.models.resolve("mx-a").check_error == told["answered"].rpartition(" ")[2] or (
        told["answered"].startswith("not_tried")
    )


@pytest.mark.parametrize("status", [404, 405])
def test_an_address_with_nothing_there_is_not_blamed_on_the_model(services, lists, status) -> None:
    services.models.add("main", "mx-a", "mx-a")
    lists.says = httpx.Response(status, json={"detail": "Not Found"})
    result = services.models.test("mx-a")
    assert _told(result.found)["reached"] == "no: ROUTE_NOT_FOUND"
    assert _told(result.found)["answered"] == "not_tried: not_reached"
    assert services.models.resolve("mx-a").check_error == "ROUTE_NOT_FOUND"


def test_what_never_went_out_says_so_and_is_not_kept(services, lists) -> None:
    services.models.add("main", "mx-a", "mx-a")
    services.models.test("mx-a")
    before = services.models.resolve("mx-a").last_test
    services.providers.set_enabled("main", False)
    result = services.models.test("mx-a")
    assert result.failed and "turned off" in result.detail
    assert set(_told(result.found).values()) == {"not_tried: provider_off"}
    assert services.models.resolve("mx-a").last_test == before
    assert len(lists.calls) == 1


# -- a model whose answers are works -------------------------------------------


@pytest.mark.parametrize(
    ("makes", "purpose", "word"),
    [
        (["image"], "image", "pictures"),
        (["audio"], "audio", "sound"),
        (["video"], "video", "video"),
        (["embeddings"], "embedding", "embeddings"),
        (["rerank"], "other", "something other than text"),
    ],
)
def test_a_model_whose_answers_are_charged_is_never_asked_for_one(
    services, lists, makes, purpose, word
) -> None:
    lists.offer([{"id": "mx-a", "architecture": {"output_modalities": makes}}])
    services.models.discover("main")
    result = services.models.test("mx-a")
    assert lists.calls == []
    # Not an answer, and nothing wrong with it either.
    assert not result.ok and not result.failed
    assert result.found["purpose"] == purpose and f"it makes {word}," in result.detail
    assert _told(result.found) == {
        "reached": "yes: responded",
        "signed_in": "yes: accepted",
        "listed": "yes: listed",
        "answered": "not_tried: would_be_charged",
        "tools": "not_tried: would_be_charged",
    }
    model = services.models.resolve("mx-a")
    assert model.last_test == result.found
    # It was not called, so nothing is said of its calls.
    assert (model.check_at, model.answered_at) == (None, None)


def test_one_that_also_writes_is_asked_for_text(services, lists) -> None:
    lists.offer([{"id": "mx-a", "architecture": {"output_modalities": ["image", "text"]}}])
    services.models.discover("main")
    assert services.models.test("mx-a").ok
    assert len(lists.calls) == 1


def test_a_list_that_anybody_gets_proves_nothing_of_the_sign_in(services, lists) -> None:
    lists.public = True
    lists.offer([{"id": "mx-a", "architecture": {"output_modalities": ["image"]}}, "mx-b"])
    services.models.discover("main")
    told = _told(services.models.test("mx-a").found)
    assert told["signed_in"] == "unknown: public_list"
    # And one that left it out is what is wrong with the model.
    lists.offer(["mx-b"])
    result = services.models.test("mx-a")
    assert result.failed and _told(result.found)["listed"] == "no: unlisted"


@pytest.mark.parametrize(
    ("answer", "reached", "signed_in", "listed"),
    [
        (_refused(401, "bad key"), "yes: responded", "no: AUTH", "not_tried: not_signed_in"),
        (_refused(404, "not here"), "yes: responded", "unknown: not_told", "unknown: NO_LIST"),
        (httpx.Response(200, text="<html>"), "yes: responded", "unknown: not_told", "unknown"),
    ],
)
def test_a_list_that_cannot_be_read_tells_how_far_it_got(
    services, lists, answer, reached, signed_in, listed
) -> None:
    lists.offer([{"id": "mx-a", "architecture": {"output_modalities": ["image"]}}])
    services.models.discover("main")
    lists.offer(answer)
    result = services.models.test("mx-a")
    assert result.failed and lists.calls == []
    told = _told(result.found)
    assert (told["reached"], told["signed_in"]) == (reached, signed_in)
    assert told["listed"].startswith(listed)
    assert told["answered"] == told["tools"] == "not_tried: would_be_charged"


# -- what is kept, and what the clients read -----------------------------------


def test_a_test_is_kept_with_its_date_apart_from_what_is_announced(services, server, lists) -> None:
    lists.offer(["mx-a"])
    _call(server, "model.discover", provider="main")
    before = _saved(services)["mx-a"]
    _news(server)
    lists.says = _calls_the_tool()
    answer = _call(server, "model.test", ref="mx-a")
    assert (answer["ok"], answer["model"]["last_test"]) == (True, answer["test"])
    sync._fits(answer["test"], "modelTest")
    for check in answer["test"]["checks"].values():
        sync._fits(check, "modelTestCheck")
    after = _saved(services)["mx-a"]
    assert (after.settings, after.capabilities) == (before.settings, before.capabilities)
    assert [news["reason"] for news in _news(server)] == ["checked"]
    # The same found again is a new date and no news. Something else is.
    _call(server, "model.test", ref="mx-a")
    assert _news(server) == []
    lists.says = _without_tools(_refused(400, "no tools here"))
    _call(server, "model.test", ref="mx-a")
    assert [news["reason"] for news in _news(server)] == ["checked"]


def test_another_key_forgets_the_test(services, lists) -> None:
    services.models.add("main", "mx-a", "mx-a")
    services.models.test("mx-a")
    assert services.models.resolve("mx-a").last_test
    services.providers.set_auth("main", secret="sk-second-not-real")
    assert services.models.resolve("mx-a").last_test is None


def test_a_test_goes_by_a_conversation_of_its_own(app_ctx, tmp_path) -> None:
    """Some providers refuse a call that belongs to no conversation."""
    from rinari.application.provider_service import AddProviderInput
    from rinari.application.services import build_services

    seen: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-opencode-session"))
        return _said("OK") if seen[-1] else _refused(400, "a session is required")

    client = httpx.Client(transport=httpx.MockTransport(answer))
    services = build_services(app_ctx, http_client=client, user_home=tmp_path)
    endpoint = "https://opencode.ai/zen/v1"
    services.providers.add(
        AddProviderInput(alias="z", provider_type="custom", endpoint=endpoint, secret="sk-x")
    )
    services.models.add("z", "mx-a", "mx-a")
    assert services.models.test("mx-a").ok and seen[0]


def test_the_terminal_tells_a_failure_from_what_was_not_asked(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("RINARI_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)

    def run(*args: str):
        return CliRunner().invoke(app, list(args), catch_exceptions=False)

    run("providers", "add", "openai", "--name", "fake", "--api-key", "sk-not-real")
    run("models", "add", "--provider", "fake", "--model", "mx-a", "--name", "mx-a")

    def tested(**what):
        def test(self, ref, provider=None):
            model = self.resolve(ref)
            provider = self._providers.get(model.provider_id)
            return ModelTestResult(model=model, provider=provider, found={"checks": {}}, **what)

        monkeypatch.setattr(ModelService, "test", test)
        return run("models", "test", "mx-a")

    asked = tested(ok=True, detail="works · chat protocol · 0.1 s · calls tools")
    assert (asked.exit_code, asked.output[:3]) == (0, "OK ")
    left = tested(ok=False, detail="it makes pictures")
    assert left.exit_code == 0 and left.output.startswith("NOT ASKED mx-a on fake: it makes")
    assert json.loads(run("--json", "models", "test", "mx-a").output)["data"]["test"]
    broken = tested(ok=False, detail="bad key", failed=True)
    assert broken.exit_code == 11 and "FAIL mx-a: bad key" in broken.output


def test_the_clients_are_told_that_a_test_says_all_that() -> None:
    assert protocol.CAPABILITIES["model_test_checks_v1"] is True


def test_what_a_test_saw_of_the_tools_decides_if_it_may_go_on_with_a_turn(
    services, lists, tmp_path
) -> None:
    from rinari.cli import agent_runtime
    from rinari.models.roles import set_roles

    for name in ("mx-a", "mx-b"):
        services.models.add("main", name, name)
    services.models.use("mx-a")
    record = services.sessions.new(tmp_path, forced_chat=True)
    set_roles(services.ctx, services.models, fallback="mx-b")
    for says, calls in (
        (_without_tools(_refused(400, "no tools here")), False),
        (_calls_the_tool(), True),
    ):
        lists.says = says
        services.models.test("mx-b")
        assert agent_runtime._fallback_caller(services, record).calls_tools is calls


@pytest.mark.parametrize("declared", [None, False], ids=["", "its owner says it has none"])
def test_a_model_that_called_a_tool_in_its_test_gets_them(services, lists, declared) -> None:
    """Its list says that it has none: it was a fallback and an agent, and was sent none."""
    from rinari.application.model_selection import FALLBACK, SUBAGENT, uses

    model = services.models.add("main", "mx-a", "mx-a")
    settings = {**(model.settings or {}), "discovered_capabilities": {"tool_calls": False}}
    capabilities = None if declared is None else {"tool_calls": declared}
    services.ctx.model_repo.update(replace(model, settings=settings, capabilities=capabilities))

    def able() -> tuple:
        saved = catalog._saved(services)["mx-a"]
        served = uses(services.providers.get("main"), saved)
        return (
            catalog._caller(services, saved).capabilities().tool_calls,
            served[FALLBACK],
            served[SUBAGENT],
        )

    assert able() == (False,) * 3
    lists.says = _calls_the_tool()
    services.models.test("mx-a")
    assert able() == (declared is None,) * 3


def test_the_word_of_its_owner_goes_before_a_refusal(services, lists) -> None:
    from rinari.application.model_selection import FALLBACK, uses

    model = services.models.add("main", "mx-a", "mx-a")
    lists.says = _without_tools(_refused(400, "no tools here"))
    services.models.test("mx-a")
    for declared in (None, True):
        saved = replace(
            catalog._saved(services)["mx-a"],
            capabilities=None if declared is None else {"tool_calls": declared},
        )
        assert uses(services.providers.get(model.provider_id), saved)[FALLBACK] is bool(declared)
