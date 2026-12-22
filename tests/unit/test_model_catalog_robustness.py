"""What a provider's list of models may not do: hold the Engine, empty itself,
swap the owner's model, or lose it over a detail."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from rinari.context import windows
from rinari.context.settings import summarizer
from rinari.models.router import ModelRouter
from rinari.runtime.model_caller import ModelCaller
from rinari.shared.errors import ModelNotListedError
from tests.unit import test_model_catalog as catalog
from tests.unit import test_model_selection as selection

lists = catalog.lists
services = catalog.services
server = catalog.server
_call = catalog._call
_saved = catalog._saved
_offer = selection._offer
_active = selection._active

_GONE = httpx.Response(404, json={"error": {"message": "gone", "code": "model_not_found"}})


def _main(services, name: str) -> ModelCaller:
    model = services.models.resolve(name)
    router = ModelRouter(services.providers, services.models)
    return ModelCaller(router, services.providers.get("main"), model.id)


# -- nobody waits on a silent provider ----------------------------------------------


def test_every_list_request_has_a_time_limit(services, lists) -> None:
    _offer(services, lists, "mx-a")
    limits = lists.asked[-1].extensions["timeout"]
    assert limits and all(value is not None for value in limits.values())


@pytest.mark.parametrize("method", ["model.refresh", "model.discover", "context.status"])
def test_a_silent_provider_holds_no_other_request(services, server, lists, method) -> None:
    model = _offer(services, lists, "mx-a")["mx-a"]
    services.models.use("mx-a")
    windows.forget(services.ctx)
    params = {"model_id": model.id} if method == "context.status" else {}
    server.answer_slow_requests_later()
    release = threading.Event()
    lists.meanwhile.append(lambda: release.wait(10))
    out: list = []
    line = json.dumps({"id": "slow", "method": method, "params": params})
    asking = threading.Thread(target=lambda: out.append(server.handle_line(line)), daemon=True)
    asking.start()
    asking.join(5)
    held = asking.is_alive()
    other = None if held else _call(server, "model.list")
    release.set()
    asking.join(5)
    assert not held and out == [None] and other["models"]
    answered, deadline = [], time.time() + 10
    while time.time() < deadline and not answered:
        answered = [e for e in server.drain_events() if e.get("id") == "slow"]
        time.sleep(0.02)
    assert answered and "result" in answered[0], answered


def test_a_turn_does_not_wait_for_a_query_in_progress(services, lists) -> None:
    lists.offer([{"id": "mx-a", "context_length": 32000}])
    services.models.discover("main")
    main = _main(services, "mx-a")
    windows.forget(services.ctx)
    asked, release = threading.Event(), threading.Event()
    lists.meanwhile.append(lambda: (asked.set(), release.wait(10)))
    query = threading.Thread(target=lambda: services.models.discover("main"), daemon=True)
    query.start()
    assert asked.wait(5)
    out: list = []
    turn = threading.Thread(
        target=lambda: out.append(windows.capacity(services.ctx, main)), daemon=True
    )
    turn.start()
    turn.join(5)
    waited = turn.is_alive()
    release.set()
    query.join(5)
    assert not waited
    assert out[0]["limits"]["max_context_tokens"] == 32000
