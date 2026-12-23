"""One allowance for all that asks again, and waits that are respected
(2026-12 review, phase 4).

The provider is a transport the test writes and no wait is real: each one is
kept, and the clocks move by it.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace

import httpx
import pytest

from rinari.models.types import ChatMessage, ModelRequest, ModelResponse
from rinari.providers import patience
from rinari.providers.adapters import openai_compatible
from rinari.providers.errors import (
    ProviderError,
    ProviderErrorCode,
    classify_http_error,
    classify_stream_error,
    invoke_with_retry,
)
from rinari.runtime import agent
from rinari.runtime.agent import AgentLoop
from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.runtime.model_caller import SessionModelGateway
from rinari.shared.clock import iso_utc
from tests.unit import test_agent_loop as loops
from tests.unit import test_model_catalog as catalog
from tests.unit import test_model_checks as checks

env = loops.env
lists = checks.lists
services = catalog.services
Answers = catalog.Answers
_said = catalog._said
_saved = catalog._saved

SCHEDULE = (2.0, 4.0, 8.0, 16.0, 30.0, 30.0)


class Waits(list):
    """The waits that were taken, in seconds."""

    def __init__(self, clock) -> None:
        super().__init__()
        self.clock = clock
        self.now = 1000.0

    def go_by(self, seconds: float) -> None:
        self.now += seconds
        self.clock.advance(seconds)

    def __call__(self, seconds: float, *_) -> None:
        self.append(round(seconds, 2))
        self.go_by(seconds)


@pytest.fixture
def waits(services, monkeypatch) -> Waits:
    monkeypatch.setattr(services.ctx.clock, "_step", 0.0)
    taken = Waits(services.ctx.clock)
    monkeypatch.setitem(invoke_with_retry.__kwdefaults__, "sleep", taken)
    monkeypatch.setattr(agent, "_cancellable_wait", taken)
    monkeypatch.setattr(agent, "MODEL_RETRY_DELAYS_S", SCHEDULE)
    monkeypatch.setattr(patience.HOLDS, "clock", lambda: taken.now)
    # What a server refused is remembered by its address, the same in every test.
    monkeypatch.setattr(openai_compatible, "_SYSTEM_FOLD", {})
    for name in ("mx-a", "mx-b"):
        services.models.add("main", name, name)
    return taken


def _wait(seconds: float, status: int = 503) -> httpx.Response:
    body = {"error": {"message": "busy"}}
    return httpx.Response(status, headers={"Retry-After": str(seconds)}, json=body)


def _streamed(text: str) -> httpx.Response:
    choice = {"index": 0, "delta": {"content": text}, "finish_reason": "stop"}
    body = f"data: {json.dumps({'choices': [choice]})}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def _ask(services, name: str = "mx-a", provider: str = "main", **request) -> ModelResponse:
    messages = (ChatMessage.system("be brief"), ChatMessage.user("hi"))
    caller = catalog._caller(services, _saved(services, provider)[name])
    return caller.invoke(ModelRequest(model="", messages=messages, **request))


def _turn(
    env, services, name: str = "mx-a", fallback: str | None = None, through=lambda c: c, **more
):
    """One turn of the loop over the real router, and what it told."""
    saved = _saved(services)
    gateway = SessionModelGateway(through(catalog._caller(services, saved[name])))
    if fallback is not None:
        gateway.fallback_factory = lambda: catalog._caller(services, saved[fallback])
    activity: list = []
    loop = AgentLoop(
        gateway,
        env["runtime"],
        env["assembler"],
        activity_sink=lambda event, payload: activity.append((event, payload)),
    )
    env["ctx"].model_ref = saved[name].id
    return lambda: loop.turn(env["ctx"], "hello", **more), activity


def _told(activity: list, event: str) -> list[dict]:
    return [payload for name, payload in activity if name == event]


# -- the wait a provider asks for ------------------------------------------------


@pytest.mark.parametrize("status", [429, 503, 500, 409])
def test_a_wait_is_taken_whole_whatever_the_status_that_brings_it(
    services, lists, waits, status
) -> None:
    lists.says = Answers(_wait(45, status), _said("OK"))
    assert _ask(services).content == "OK"
    # Neither cut to what a wait of its own takes, nor lost, nor asked before by
    # a road that corrects the request.
    assert waits == [45.0] and len(lists.calls) == 2


def test_a_moment_is_counted_on_the_clock_of_who_gave_it() -> None:
    headers = {
        "Date": "Wed, 21 Oct 2015 07:28:00 GMT",
        "Retry-After": "Wed, 21 Oct 2015 07:29:30 GMT",
    }
    error = classify_http_error(httpx.Response(503, headers=headers), "https://x.test")
    assert error.retry_after == 90.0


@pytest.mark.parametrize(
    "raw",
    ["1766500000000", "1e400", "nan", "Fri, 31 Dec 9999 23:59:59 GMT"],
)
def test_what_is_no_wait_is_not_taken_for_one(services, lists, waits, raw) -> None:
    """A moment in milliseconds was kept as a wait of thousands of years: the model
    failed in every call from then on, without being asked, until a restart."""
    busy = httpx.Response(503, headers={"Retry-After": raw}, json={"error": {"message": "busy"}})
    lists.says = Answers(busy, _said("OK"))
    assert _ask(services).content == "OK" and _ask(services).content == "OK"
    assert waits == [1.0] and len(lists.calls) == 3


def test_a_wait_told_to_a_corrected_request_is_not_lost(services, lists, waits) -> None:
    """The refusal it was corrected for would end the call at once."""
    refused = httpx.Response(400, json={"error": {"message": "no"}})
    lists.says = Answers(refused, _wait(20), _said("OK"))
    assert _ask(services).content == "OK"
    assert waits == [20.0] and len(lists.calls) == 3
    # A server that was busy settled nothing of the correction.
    assert openai_compatible._SYSTEM_FOLD == {}


def test_a_search_for_the_protocol_that_is_told_to_wait_says_so(services, lists, waits) -> None:
    refused = {"error": {"message": "mx-a does not support this protocol"}}
    lists.says = Answers(httpx.Response(404, json=refused), _wait(20))
    with pytest.raises(ProviderError) as failed:
        _ask(services)
    assert failed.value.retry_after == 20 and failed.value.details["retry_at"]
    # The other protocols are not asked for before that.
    assert len(lists.calls) == 2


def test_a_wait_that_does_not_fit_ends_the_call_and_says_when(services, lists, waits) -> None:
    lists.says = _wait(600, 429)
    with pytest.raises(ProviderError) as failed:
        _ask(services)
    assert waits == [] and len(lists.calls) == 1
    at = iso_utc(services.ctx.clock.now() + 600)
    assert failed.value.details["retry_at"] == at and at in failed.value.hint


def test_a_wait_counts_from_the_answer_that_brought_it(services, lists, waits) -> None:
    def slow(_asked) -> httpx.Response:
        waits.go_by(30)
        return _wait(600, 429)

    lists.says = slow
    with pytest.raises(ProviderError) as failed:
        _ask(services)
    assert failed.value.details["retry_at"] == iso_utc(services.ctx.clock.now() + 600)


def test_a_turn_waits_as_long_as_it_is_asked_to(env, services, lists, waits) -> None:
    lists.says = Answers(_wait(120), _streamed("Done."))
    turn, activity = _turn(env, services)
    assert turn().content == "Done."
    assert waits == [120.0]
    (told,) = _told(activity, "model.retrying")
    # It took the place of two waits of a minute, so that many less are left.
    assert (told["delay_s"], told["attempt"], told["max_attempts"]) == (120.0, 2, 6)


def test_waiting_whole_takes_no_longer_in_all_than_asking_too_soon_did(
    env, services, lists, waits
) -> None:
    lists.says = _wait(120)
    turn, activity = _turn(env, services)
    with pytest.raises(ProviderError):
        turn()
    assert waits == [120.0] * 3 and sum(waits) <= len(SCHEDULE) * agent.MAX_RETRY_AFTER_S
    assert len(lists.calls) == 4
    (failed,) = _told(activity, "model.failed")
    assert failed["error"]["details"]["retry_at"] == iso_utc(services.ctx.clock.now() + 120)


def test_a_turn_that_cannot_wait_goes_on_with_the_fallback_at_once(
    env, services, lists, waits
) -> None:
    lists.says = lambda asked: _streamed("Backup.") if asked["model"] == "mx-b" else _wait(600)
    turn, activity = _turn(env, services, fallback="mx-b")
    assert turn().content == "Backup."
    assert waits == [] and [call["model"] for call in lists.calls] == ["mx-a", "mx-b"]
    assert len(_told(activity, "model.fallback")) == 1


def test_a_wait_longer_than_what_is_left_of_the_turn_does_not_fit(
    env, services, lists, waits
) -> None:
    lists.says = _wait(120)
    whole = BudgetMeter(TurnBudgetLimits(max_wall_time_s=100), env["clock"])
    turn, _ = _turn(env, services, budget=whole.spawn_child(TurnBudgetLimits()))
    with pytest.raises(ProviderError):
        turn()
    assert waits == [] and len(lists.calls) == 1


# -- what one call was told holds for the others ---------------------------------


def test_what_one_call_was_told_holds_for_the_others_until_it_is_over(
    services, lists, waits
) -> None:
    catalog._provider(services, "second", secret="sk-second-not-real")
    services.models.add("second", "mx-a", "mx-a")
    lists.says = _wait(600, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.says = _said("OK")

    # Another model has a limit of its own, and so has another account.
    assert _ask(services, "mx-b").content == _ask(services, provider="second").content == "OK"
    assert waits == []
    lists.calls.clear()
    waits.go_by(580)
    # What is left of it is waited for, and a little more than by who was told first.
    assert _ask(services).content == "OK"
    assert len(waits) == 1 and 20 < waits[0] < 20 + patience.SPREAD_S and len(lists.calls) == 1


def test_the_wait_of_another_call_never_ends_one_without_asking(services, lists, waits) -> None:
    """A limit can be lifted before its time: whoever pays for more expects it to work."""
    lists.says = _wait(600, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.calls.clear()
    lists.says = _wait(300, 429)
    with pytest.raises(ProviderError) as again:
        _ask(services)
    # Too long to wait for, so one request finds out, and its answer is the one told.
    assert len(lists.calls) == 1 and waits == []
    assert again.value.details["retry_at"] == iso_utc(services.ctx.clock.now() + 300)
    assert "held" not in again.value.details

    lists.says = _said("OK")
    waits.go_by(270)
    # The newest word is the one that holds: 30 seconds are left of it, not 330.
    assert _ask(services).content == "OK" and 30 <= waits.pop() < 30 + patience.SPREAD_S


def test_a_long_wait_of_another_call_is_asked_about(env, services, lists, waits) -> None:
    """The title of a conversation was told to wait five minutes, and the next message
    of its owner waited them before its first request: it fitted in its turn."""
    lists.says = _wait(300, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.calls.clear()
    lists.says = _streamed("Done.")
    turn, activity = _turn(env, services)
    assert turn().content == "Done."
    assert waits == [] and len(lists.calls) == 1 and _told(activity, "model.retrying") == []

    # The same for a call with less patience than a turn.
    lists.says = _wait(100, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    waits.go_by(55)
    lists.says = _said("OK")
    assert _ask(services).content == "OK" and waits == []


def test_a_wait_told_to_a_call_without_streaming_is_taken_whole(
    env, services, lists, waits
) -> None:
    """The router, which waits less, had already tried: the turn ended after one request."""

    class Whole:
        """The same model, whose answers come at once."""

        def __init__(self, caller) -> None:
            self.caller, self.model_id = caller, caller.model_id

        def capabilities(self):
            return replace(self.caller.capabilities(), streaming=False)

        def invoke(self, request):
            return self.caller.invoke(request)

    lists.says = Answers(_wait(90, 429), _said("Done."))
    turn, activity = _turn(env, services, through=Whole)
    assert turn().content == "Done."
    assert waits == [90.0] and len(lists.calls) == 2
    assert [told["wait_source"] for told in _told(activity, "model.retrying")] == ["provider"]

    # Without one, the router's attempts are all there are.
    lists.calls.clear()
    lists.says = httpx.Response(503, json={"error": {"message": "busy"}})
    turn, activity = _turn(env, services, through=Whole)
    with pytest.raises(ProviderError):
        turn()
    assert len(lists.calls) == 3 and _told(activity, "model.retrying") == []


def test_once_it_answers_nobody_waits_any_more(env, services, lists, waits) -> None:
    lists.says = _wait(3600, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.calls.clear()
    lists.says = lambda asked: _streamed("Done.") if asked.get("stream") else _said("OK")
    turn, activity = _turn(env, services)
    assert turn().content == "Done."
    assert len(lists.calls) == 1 and _told(activity, "model.retrying") == []
    waits.go_by(3590)
    assert _ask(services).content == "OK" and waits == []


def test_a_test_of_a_model_does_not_wait_for_what_another_call_was_told(
    services, lists, waits
) -> None:
    lists.says = _wait(600, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    waits.go_by(580)
    lists.says = _said("OK")
    assert services.models.test("mx-a").ok and waits == []


def test_a_call_that_was_cancelled_while_it_waited_does_not_ask_again(
    services, lists, waits, monkeypatch
) -> None:
    cancellation = CancellationToken()

    def cancelled_meanwhile(seconds: float) -> None:
        waits.go_by(seconds)
        cancellation.cancel()

    monkeypatch.setitem(invoke_with_retry.__kwdefaults__, "sleep", cancelled_meanwhile)
    lists.says = _wait(20)
    with pytest.raises(ProviderError):
        _ask(services, cancellation=cancellation)
    assert len(lists.calls) == 1


def test_a_new_key_is_not_held_by_what_the_other_was_told(services, lists, waits) -> None:
    lists.says = _wait(600, 429)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.says = _said("OK")
    services.providers.set_auth("main", secret="sk-another-not-real")
    assert _ask(services).content == "OK" and waits == []


def test_those_who_waited_for_the_same_moment_go_one_after_another() -> None:
    holds = patience.Holds(clock=lambda: 100.0)
    limited = {"code": ProviderErrorCode.RATE_LIMIT, "retryable": True, "retry_after": 20.0}
    told = [ProviderError("busy", **limited) for _ in range(3)]
    for failure in told:
        holds.learn("account", failure)
    held = [holds.refusal("account", "mx-a") for _ in range(9)]
    moments = [failure.retry_after + failure.spread_s for failure in (*told, *held)]
    assert min(moments) == 20 and len(set(moments)) == len(moments)
    assert max(moments) < 20 + patience.SPREAD_S
    assert holds.refusal("another", "mx-a") is None


def test_a_call_that_was_not_made_is_none_of_the_budget(env, services, lists, waits) -> None:
    lists.says = _wait(600)
    with pytest.raises(ProviderError):
        _ask(services)
    lists.calls.clear()
    lists.says = _streamed("Done.")
    waits.go_by(550)
    budget = BudgetMeter(TurnBudgetLimits(), env["clock"])
    turn, activity = _turn(env, services, budget=budget)
    assert turn().content == "Done."
    assert len(lists.calls) == 1 and budget.own_model_calls == 1
    assert len(_told(activity, "model.retrying")) == 1


# -- one allowance per answer ----------------------------------------------------


@pytest.mark.parametrize(
    ("refusal", "asked"),
    [
        (httpx.Response(503, json={"error": {"message": "busy"}}), {}),
        (
            httpx.Response(402, json={"error": {"message": "can only afford 4000"}}),
            {"max_tokens": 8000},
        ),
        (
            httpx.Response(404, json={"error": {"message": "mx-a does not support this protocol"}}),
            {},
        ),
        (httpx.Response(400, json={"error": {"message": "no"}}), {}),
        (httpx.Response(401, json={"error": {"message": "expired"}}), {}),
    ],
    ids=["a retry", "fewer tokens", "another protocol", "no system message", "a new sign-in"],
)
def test_every_road_that_asks_again_draws_from_the_same_allowance(
    services, lists, waits, monkeypatch, refusal, asked
) -> None:
    from rinari.providers import auth

    monkeypatch.setattr(auth, "token_for", lambda *_a, **_k: "renewed-not-real")
    monkeypatch.setattr(services.providers, "secret_for_call", lambda provider: "old-not-real")
    lists.says = refusal
    caller = catalog._caller(services, _saved(services)["mx-a"])
    adapter = caller.router.adapter(caller.provider)
    monkeypatch.setattr(caller.router, "adapter", lambda _provider: adapter)
    caller = replace(caller, provider=replace(caller.provider, auth_method="oauth"))
    messages = (ChatMessage.system("be brief"), ChatMessage.user("hi"))

    def calls(left: int) -> int:
        lists.calls.clear()
        allowance = patience.Allowance()
        allowance.requests = left
        request = ModelRequest(model="", messages=messages, allowance=allowance, **asked)
        with pytest.raises(ProviderError) as failed:
            caller.invoke(request)
        assert failed.value.details["http_status"] == refusal.status_code
        return len(lists.calls)

    assert calls(left=1) == 1
    assert calls(left=2) == 2


def test_the_fallback_goes_on_with_what_is_left(env, services, lists, waits) -> None:
    lists.says = httpx.Response(503, json={"error": {"message": "busy"}})
    turn, activity = _turn(env, services, fallback="mx-b")
    with pytest.raises(ProviderError):
        turn()
    asked = [call["model"] for call in lists.calls]
    assert asked == ["mx-a"] * 7 + ["mx-b"] * patience.FALLBACK_ATTEMPTS
    retries = _told(activity, "model.retrying")
    assert [r["attempt"] for r in retries] == [2, 3, 4, 5, 6, 7, 2, 3]
    assert [r["max_attempts"] for r in retries] == [7] * 6 + [3] * 2


# -- a message that cannot wait ----------------------------------------------------


def test_a_message_sent_now_does_not_wait_for_the_provider(env) -> None:
    busy = ProviderError(
        "busy", code=ProviderErrorCode.SERVER_ERROR, retryable=True, retry_after=50.0
    )
    model = loops.FlakyStreamModel(
        scripted=[ModelResponse(content="done")], streaming=True, failures=[busy]
    )
    loop, _ = loops._activity_loop(env, model)
    ctx, now = env["ctx"], threading.Event()
    ctx.step_interrupt = now
    ctx.collect_steering = lambda: [ChatMessage.user("this first")] if now.is_set() else []
    timer = threading.Timer(0.2, now.set)
    began = time.monotonic()
    timer.start()
    result = loop.turn(ctx, "hello", on_delta=lambda _t: None)
    assert result.content == "done" and time.monotonic() - began < 10
    # The text of the attempt that failed was dropped when the wait began.
    assert not any("partial answer" in (message.content or "") for message in ctx.history)


# -- what is told of each attempt ---------------------------------------------------


def test_each_attempt_tells_how_it_went_and_never_what_was_said(
    env, services, lists, waits
) -> None:
    busy = httpx.Response(503, json={"error": {"message": "busy"}})
    lists.says = Answers(busy, _wait(20), _wait(600))
    turn, activity = _turn(env, services)
    with pytest.raises(ProviderError):
        turn()
    retries = _told(activity, "model.retrying")
    assert [retry["wait_source"] for retry in retries] == ["schedule", "provider"]
    assert all(retry["transport"] == "chat" and retry["duration_ms"] >= 0 for retry in retries)
    (failed,) = _told(activity, "model.failed")
    assert (failed["category"], failed["attempt"], failed["requests"]) == ("SERVER_ERROR", 3, 3)
    assert failed["transport"] == "chat" and failed["waited_s"] == pytest.approx(
        sum(waits), abs=0.02
    )
    told = json.dumps([payload for event, payload in activity if event.startswith("model.")])
    assert "hello" not in told and "not-real" not in told and "authorization" not in told.lower()


def test_a_wait_that_another_call_was_told_says_so(env, services, lists, waits) -> None:
    lists.says = _wait(100)
    with pytest.raises(ProviderError):
        _ask(services)
    waits.go_by(50)
    lists.says = _streamed("Done.")
    turn, activity = _turn(env, services)
    turn()
    (retry,) = _told(activity, "model.retrying")
    # It did not go out by any road.
    assert retry["wait_source"] == "account" and "transport" not in retry


def test_the_change_of_model_tells_how_much_was_tried_with_the_one_before(
    env, services, lists, waits
) -> None:
    says = Answers(_wait(20), _wait(600))
    lists.says = lambda asked: _streamed("Backup.") if asked["model"] == "mx-b" else says.next()
    turn, activity = _turn(env, services, fallback="mx-b")
    assert turn().content == "Backup."
    (moved,) = _told(activity, "model.fallback")
    assert (moved["reason"], moved["attempts"], moved["transport"]) == ("SERVER_ERROR", 2, "chat")
    assert moved["waited_s"] == 20 and moved["duration_ms"] >= 0


def test_what_went_out_counts_the_requests_that_were_corrected(env, services, lists, waits) -> None:
    refused = httpx.Response(400, json={"error": {"message": "no"}})
    lists.says = Answers(refused, _wait(600))
    turn, activity = _turn(env, services)
    with pytest.raises(ProviderError):
        turn()
    (failed,) = _told(activity, "model.failed")
    # The same attempt, once more with the instructions in another place.
    assert (failed["attempt"], failed["requests"]) == (1, 2)


def test_the_event_of_a_failure_leaves_out_the_error_of_the_provider_whole(env) -> None:
    """It may quote what it was sent."""
    said = {"type": "invalid_request_error", "message": "bad value", "input": "my own words"}
    model = loops.FlakyStreamModel(
        scripted=[], streaming=True, failures=[classify_stream_error(said, model="mx-a")]
    )
    loop, activity = loops._activity_loop(env, model)
    with pytest.raises(ProviderError) as raised:
        loop.turn(env["ctx"], "hello", on_delta=lambda _t: None)
    (failed,) = _told(activity, "model.failed")
    assert failed["error"]["details"]["provider_error_type"] == "invalid_request_error"
    assert "bad value" in failed["error"]["message"] and "my own words" not in json.dumps(failed)
    # Nor what the turn itself says of it.
    assert "my own words" not in json.dumps(raised.value.details)
