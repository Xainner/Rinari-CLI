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
from rinari.context.settings import forget_deleted_summarizer, summarizer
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


@pytest.mark.parametrize(
    "method", ["model.refresh", "model.discover", "model.test", "provider.test", "context.status"]
)
def test_a_silent_provider_holds_no_other_request(services, server, lists, method) -> None:
    model = _offer(services, lists, "mx-a")["mx-a"]
    services.models.use("mx-a")
    windows.forget(services.ctx)
    params = {
        "context.status": {"model_id": model.id},
        "model.test": {"ref": model.id},
        "provider.test": {"ref": "main"},
    }.get(method, {})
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


# -- an empty list ------------------------------------------------------------------


def test_an_empty_list_marks_nothing_however_often_it_is_said(services, lists) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    lists.offer([])
    for _ in range(2):
        update = services.models.discover("main")
        assert update.listing.coverage == "partial" and not update.news
    assert {m.availability for m in _saved(services).values()} == {"available"}


# -- the owner's choice -------------------------------------------------------------


def test_the_owners_default_is_not_swapped_when_it_leaves_the_list(services, lists) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-a")
    _offer(services, lists, "mx-b")
    assert _active(services) == "mx-a"
    assert services.providers.default_model(services.providers.get("main")).id == a.id
    assert selection._choice(services, "mx-a").reason == "unlisted"


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "embedding"},
        {"capabilities": ["embedding"]},
        {"architecture": {"output_modalities": ["image"]}},
    ],
)
def test_what_the_list_says_is_no_chat_model_is_never_the_first_one(services, lists, entry) -> None:
    lists.offer([{"id": "mx-other", **entry}, "mx-chat"])
    services.models.discover("main")
    assert services.providers.get("main").default_model_id == _saved(services)["mx-chat"].id


@pytest.mark.parametrize(("listed", "gone"), [(["mx-b"], True), (["mx-a", "mx-b"], False)])
def test_a_turn_knows_its_default_left_the_list(services, lists, listed, gone) -> None:
    from rinari.cli import agent_runtime

    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    services.models.use("mx-a")
    _offer(services, lists, *listed)
    record = SimpleNamespace(model_id=a.id)
    assert agent_runtime._default_left_list(services, record) is gone


# -- the same model in another case ---------------------------------------------------


def test_a_list_that_changes_the_case_of_an_id_keeps_the_model(services, lists) -> None:
    model = _offer(services, lists, "Team/MX-Big", "mx-b")["Team/MX-Big"]
    services.models.use("Team/MX-Big")
    lists.offer(["team/mx-big", "mx-b"])
    update = services.models.discover("main")
    assert update.changes.unlisted == () and update.changes.new == ()
    assert update.changes.changed == (model.id,)
    assert _saved(services)["team/mx-big"].id == model.id
    assert _active(services) == "team/mx-big"


def test_ids_that_differ_only_by_case_stay_two_models(services, lists) -> None:
    before = _offer(services, lists, "mx-a", "MX-A")
    after = _offer(services, lists, "mx-a", "MX-A")
    assert {k: m.id for k, m in after.items()} == {k: m.id for k, m in before.items()}
    after = _offer(services, lists, "mx-a")
    assert after["MX-A"].listed is False and after["mx-a"].listed is True


# -- an answer that no longer counts --------------------------------------------------


def test_does_not_exist_cancels_that_the_model_answered(services, lists) -> None:
    _offer(services, lists, "mx-a", "mx-b")
    _offer(services, lists, "mx-b")
    assert services.models.test("mx-a").ok
    lists.says = _GONE
    assert not services.models.test("mx-a").ok
    assert selection._choice(services, "mx-a").selectable is False
    # Another kind of failure afterwards brings nothing back.
    lists.says = httpx.Response(503, json={"error": {"message": "busy"}})
    services.models.test("mx-a")
    with pytest.raises(ModelNotListedError):
        services.models.use("mx-a")


# -- agents and tasks ---------------------------------------------------------------


def _task(**more) -> dict:
    schedule = {"kind": "interval", "minutes": 600}
    return {"name": "night", "kind": "agent", "prompt": "do it", "schedule": schedule, **more}


def test_an_agent_and_a_task_refuse_a_model_that_is_gone_only_when_choosing_it(
    services, lists
) -> None:
    a = _offer(services, lists, "mx-a", "mx-b")["mx-a"]
    agent = services.agency.create({"name": "Ana", "model": "mx-a"})
    task = services.schedules.create(_task(model="mx-a"))
    other = services.agency.create({"name": "Demo"})
    plain = services.schedules.create(_task())
    _offer(services, lists, "mx-b")

    for choose in (
        lambda: services.agency.create({"name": "Eva", "model": a.id}),
        lambda: services.agency.update(other["id"], {"model": "mx-a"}),
        lambda: services.schedules.create(_task(model="mx-a")),
        lambda: services.schedules.update(plain["id"], {"model": "mx-a"}),
    ):
        with pytest.raises(ModelNotListedError):
            choose()
    assert services.agency.update(agent["id"], {"role": "watch"})["model"] == a.id
    assert services.schedules.update(task["id"], {"name": "day"})["model"] == "mx-a"


# -- added by hand ------------------------------------------------------------------


def test_a_model_can_be_added_with_the_google_protocol(services) -> None:
    model = services.models.add("main", "mx-g", "g", settings={"transport": "google"})
    assert model.settings["transport"] == "google"


# -- the summary model was deleted ----------------------------------------------------


def test_a_deleted_summary_model_is_said_once_and_the_conversation_writes(
    services, server, lists
) -> None:
    _offer(services, lists, "mx-a", "mx-sum")
    _call(server, "context.settings.set", enabled=True, compact_at_percent=80, model_id="mx-sum")
    services.models.remove("mx-sum")
    main = _main(services, "mx-a")
    assert summarizer(services.ctx, main) is main
    assert forget_deleted_summarizer(services.ctx) is True
    assert forget_deleted_summarizer(services.ctx) is False
    assert _call(server, "context.settings.get")["model_id"] is None
