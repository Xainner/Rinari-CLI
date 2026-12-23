"""One reading of a provider's list, applied once (2026-12 review, phase 1).

The provider here is a list the test writes. Every case goes through the real
adapter, services and store, and most of them through the protocol, the way a
client sees them.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from rinari.application.model_service import ModelService
from rinari.application.provider_service import AddProviderInput, ProviderService
from rinari.application.services import build_services
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ChatMessage, ModelRequest
from rinari.providers.adapters.base import ESTIMATED, DiscoveredModel, ModelListing
from rinari.providers.catalog import PROVIDER_CATALOG
from rinari.providers.errors import ProviderError
from rinari.shared.errors import (
    CancelledError,
    NetworkError,
    NotFoundError,
    ProviderDisabledError,
)

HOST = "https://api.example.com/v1"
OTHER = "https://other.example.com/v1"


def _said(text: str) -> httpx.Response:
    message = {"role": "assistant", "content": text}
    choices = [{"message": message, "finish_reason": "stop"}]
    return httpx.Response(200, json={"choices": choices})


class Lists:
    """Providers by host. `offer` writes what the next queries answer, `says`
    what the next calls to a model do."""

    def __init__(self) -> None:
        self.offers: dict[str, object] = {}
        self.asked: list[httpx.Request] = []
        self.meanwhile: list = []
        self.says: object = _said("OK")

    def offer(self, models: object, endpoint: str = HOST) -> None:
        self.offers[httpx.URL(endpoint).host] = models

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            self.asked.append(request)
            answer = self.offers.get(request.url.host, [])
        else:
            answer = self.says
        if isinstance(answer, Answers):
            answer = answer.next()
        if self.meanwhile:
            # What happens elsewhere between the question and its answer.
            self.meanwhile.pop(0)()
        if isinstance(answer, httpx.Response):
            return answer
        entries = [{"id": item} if isinstance(item, str) else item for item in answer]
        return httpx.Response(200, json={"data": entries})


class Answers:
    """One answer per query, the last one from then on."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)

    def next(self) -> object:
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture
def lists() -> Lists:
    return Lists()


@pytest.fixture
def services(app_ctx, tmp_path, lists):
    home = tmp_path / "home"
    home.mkdir()
    client = httpx.Client(transport=httpx.MockTransport(lists))
    built = build_services(app_ctx, http_client=client, user_home=home)
    _provider(built, "main")
    return built


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


def _provider(services, alias: str, endpoint: str = HOST, secret: str = "sk-first-not-real"):
    return services.providers.add(
        AddProviderInput(alias=alias, provider_type="custom", endpoint=endpoint, secret=secret)
    )


_numbers = itertools.count()


def _call(server: EngineServer, method: str, **params) -> dict:
    line = {"id": f"q{next(_numbers)}", "method": method, "params": params}
    answer = server.handle_line(json.dumps(line))
    assert "error" not in answer, answer
    return answer["result"]


def _news(server: EngineServer) -> list[dict]:
    return [e["payload"] for e in server.drain_events() if e["event"] == "models.changed"]


def _saved(services, provider: str = "main") -> dict:
    return {m.provider_model_id: m for m in services.models.list(provider)}


def _state(services, provider: str = "main"):
    return services.ctx.catalog_repo.state(services.providers.get(provider).id)


# -- what changed, told once ---------------------------------------------------


@pytest.mark.parametrize("how", ["model.discover", "model.refresh"])
def test_a_model_that_leaves_and_comes_back_is_told_once_each_way(
    services, server, lists, how
) -> None:
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    a, b = _saved(services)["mx-a"], _saved(services)["mx-b"]
    services.models.alias(a.id, "favourite")
    services.models.set_vision(a.id, True)
    server.drain_events()

    told, shown = [], []
    for offer in (["mx-b"], ["mx-b"], ["mx-a", "mx-b"]):
        lists.offer(offer)
        _call(server, how, provider="main")
        told.append(_news(server))
        shown.append(_saved(services)["mx-a"].availability)
    assert shown == ["unavailable", "unavailable", "available"]
    assert [len(news) for news in told] == [1, 0, 1]

    (left,), _, (back,) = told
    assert left["changes"] == {"new": [], "unlisted": [a.id], "recovered": [], "changed": []}
    assert left["counts"] == {"new": 0, "unlisted": 1, "recovered": 0, "changed": 0}
    assert left["reason"] == "refreshed" and left["provider"] == "main"
    assert back["changes"] == {"new": [], "unlisted": [], "recovered": [a.id], "changed": []}
    assert back["revision"] > left["revision"]
    again = _saved(services)["mx-a"]
    assert (again.id, again.alias, again.availability) == (a.id, "favourite", "available")
    assert again.capabilities["vision"] is True
    assert _saved(services)["mx-b"].id == b.id


def test_only_a_new_date_is_no_news(services, server, lists) -> None:
    lists.offer(["mx-a"])
    _call(server, "model.discover", provider="main")
    before = _saved(services)["mx-a"]
    revision = services.ctx.catalog_repo.revision()
    server.drain_events()

    _call(server, "model.refresh", provider="main", add_new=True)
    after = _saved(services)["mx-a"]
    assert _news(server) == []
    assert services.ctx.catalog_repo.revision() == revision
    assert after.updated_at == before.updated_at
    assert after.listed_at > before.listed_at


@pytest.mark.parametrize("how", ["model.discover", "model.refresh"])
def test_a_window_that_grew_reaches_a_model_already_saved(services, server, lists, how) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64000}])
    _call(server, "model.discover", provider="main")
    (model,) = _saved(services).values()
    server.drain_events()

    lists.offer([{"id": "mx-a", "context_length": 128000}])
    _call(server, how, provider="main")
    (news,) = _news(server)
    assert news["changes"]["changed"] == [model.id]
    saved = _saved(services)["mx-a"].settings["discovered_capabilities"]
    assert saved["max_context_tokens"] == 128000


def test_what_the_owner_set_by_hand_stays_over_what_the_provider_says(services, lists) -> None:
    services.models.add("main", "mx-a", "mine", capabilities={"max_context_tokens": 32000})
    lists.offer([{"id": "mx-a", "context_length": 128000}])
    services.models.discover("main")
    model = _saved(services)["mx-a"]
    assert model.capabilities == {"max_context_tokens": 32000}
    assert model.origin == "manual" and model.alias == "mine"
    assert model.settings["discovered_capabilities"]["max_context_tokens"] == 128000


def test_an_entry_that_says_nothing_leaves_what_it_said_last(services, lists) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64000}])
    services.models.discover("main")
    lists.offer(["mx-a"])
    update = services.models.discover("main")
    assert update.changes.ids()["changed"] == []
    saved = _saved(services)["mx-a"].settings["discovered_capabilities"]
    assert saved["max_context_tokens"] == 64000


def test_an_added_model_the_provider_never_offered_does_not_leave(services, server, lists) -> None:
    lists.offer(["mx-b"])
    mine = services.models.add("main", "mx-mine", "mine")
    _call(server, "model.refresh", provider="main", add_new=True)
    (news,) = _news(server)
    assert news["changes"]["unlisted"] == []
    kept = _saved(services)["mx-mine"]
    assert kept.id == mine.id and kept.availability == "unavailable"
    assert kept.listed is False and kept.listed_at is None


# -- before believing that a model is gone ---------------------------------------


def test_a_list_that_drops_every_model_is_asked_for_again(services, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    asked = len(lists.asked)

    lists.offer(Answers([], ["mx-a", "mx-b"]))
    update = services.models.discover("main")
    assert len(lists.asked) == asked + 2
    assert not update.news and update.marked_unavailable == 0

    lists.offer(Answers([], httpx.Response(503, json={"error": {"message": "busy"}})))
    update = services.models.discover("main")
    assert update.listing.coverage == "partial"
    assert "every model at once" in update.listing.detail
    assert {m.availability for m in _saved(services).values()} == {"available"}

    # Said twice it is still no proof: a server with nothing loaded answers so.
    lists.offer([])
    update = services.models.discover("main")
    assert update.listing.coverage == "partial" and update.changes.unlisted == ()
    assert {m.availability for m in _saved(services).values()} == {"available"}


def test_a_provider_that_fails_keeps_its_last_list(services, server, lists) -> None:
    lists.offer(["mx-a"])
    services.models.discover("main")
    good = _state(services)
    server.drain_events()

    lists.offer(httpx.Response(503, json={"error": {"message": "sk-first-not-real is busy"}}))
    result = services.models.refresh("main")["main"]
    assert result.error and result.changes.ids()["unlisted"] == []
    assert _news(server) == []
    assert _saved(services)["mx-a"].listed is True
    state = _state(services)
    assert state.complete_at == good.complete_at and state.coverage == "complete"
    assert state.checked_at > good.checked_at
    # The kind of the failure, never what it said.
    assert state.error == "SERVER_ERROR"

    lists.offer(["mx-a"])
    services.models.discover("main")
    assert _state(services).error is None


def _estimated(models: ModelService, *ids: str) -> None:
    listing = ModelListing(
        tuple(DiscoveredModel(i, availability="unknown") for i in ids), ESTIMATED, "aliases"
    )
    models.catalog._read = lambda provider: listing


def test_documented_names_are_saved_without_saying_they_are_offered(services) -> None:
    _estimated(services.models, "mx-large", "mx-small")
    update = services.models.discover("main")
    assert update.added == ("mx-large", "mx-small")
    for model in _saved(services).values():
        assert (model.availability, model.origin) == ("unknown", "estimated")
        assert model.listed is None and model.listed_at is None
    assert _state(services).complete_at is None


def test_documented_names_never_replace_the_list_the_provider_gave(services, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    lists.offer(["mx-a"])
    services.models.discover("main")

    _estimated(services.models, "mx-b", "mx-c")
    update = services.models.discover("main")
    assert not update.news and update.added == ()
    saved = _saved(services)
    assert set(saved) == {"mx-a", "mx-b"}
    assert saved["mx-a"].listed is True and saved["mx-b"].listed is False


# -- the owner's list --------------------------------------------------------------


def test_a_model_the_owner_took_out_stays_out_until_added_by_hand(services, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    services.models.remove("mx-b")
    services.models.discover("main")
    services.models.refresh("main", add_new=True)
    assert set(_saved(services)) == {"mx-a"}

    services.models.add("main", "mx-b", "mx-b")
    assert services.models.hidden("main") == []


def test_two_accounts_with_the_same_model_do_not_touch_each_other(services, lists) -> None:
    _provider(services, "second", OTHER)
    lists.offer(["mx-a", "mx-b"])
    lists.offer(["mx-a", "mx-b"], OTHER)
    services.models.refresh(add_new=True)
    services.models.remove("mx-b", "second")

    lists.offer(["mx-b"])
    services.models.refresh(add_new=True)
    assert _saved(services)["mx-a"].listed is False
    assert _saved(services, "second")["mx-a"].listed is True
    assert set(_saved(services, "second")) == {"mx-a"}


# -- an answer about another setup, or older than another ----------------------------


def test_an_answer_of_the_previous_account_is_thrown_away(services, lists) -> None:
    lists.offer(["old-1", "old-2"])
    lists.offer(["new-1"], OTHER)
    lists.meanwhile.append(
        lambda: services.providers.apply_update("main", endpoint=OTHER, secret="sk-second-not-real")
    )
    update = services.models.discover("main")
    assert update.added == ("new-1",)
    assert set(_saved(services)) == {"new-1"}
    assert [r.url.host for r in lists.asked] == ["api.example.com", "other.example.com"]


def test_a_failure_of_the_previous_key_is_not_one_of_the_new(services, lists) -> None:
    lists.offer(Answers(httpx.Response(401, json={"error": {"message": "bad key"}}), ["mx-a"]))
    lists.meanwhile.append(lambda: services.providers.set_auth("main", secret="sk-second-not-real"))
    assert services.models.discover("main").added == ("mx-a",)
    assert _state(services).error is None


def test_a_provider_turned_off_while_it_answers_is_left_as_it_was(services, lists) -> None:
    lists.offer(["mx-a"])
    lists.meanwhile.append(lambda: services.providers.set_enabled("main", False))
    with pytest.raises(ProviderDisabledError):
        services.models.discover("main")
    assert _saved(services) == {}


def test_a_provider_removed_while_it_answers_saves_nothing(services, lists) -> None:
    lists.offer(["mx-a"])
    _provider(services, "second", OTHER)
    lists.meanwhile.append(lambda: services.providers.remove("main", switch_to="second"))
    with pytest.raises(NotFoundError):
        services.models.discover("main")
    assert services.ctx.model_repo.list() == []


def test_an_older_answer_never_replaces_a_newer_one(services, lists) -> None:
    """Two processes on one home: the slow one arrives last with the old list."""
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    other = ModelService(
        services.ctx, services.providers, httpx.Client(transport=httpx.MockTransport(lists))
    )

    def newer() -> None:
        lists.offer(["mx-b", "mx-c"])
        other.discover("main")

    lists.offer(["mx-a", "mx-b"])
    lists.meanwhile.append(newer)
    asked = len(lists.asked)
    update = services.models.discover("main")
    assert not update.news and update.added == ()
    # The late one, the one that overtook it, and the late one asked again.
    assert len(lists.asked) == asked + 3
    saved = _saved(services)
    assert {i: m.listed for i, m in saved.items()} == {"mx-a": False, "mx-b": True, "mx-c": True}


def test_who_asks_while_it_is_being_asked_gets_that_answer(services, server, lists) -> None:
    lists.offer(["mx-a"])
    asked, answer = threading.Event(), threading.Event()

    def slow() -> None:
        asked.set()
        assert answer.wait(10)

    lists.meanwhile.append(slow)
    updates: list = []

    def ask(**options) -> None:
        updates.append(services.models.catalog.refresh(provider_id, **options))

    provider_id = services.providers.get("main").id
    first = threading.Thread(target=ask)
    first.start()
    assert asked.wait(10)
    # The second also wants the models that are not saved yet.
    second = threading.Thread(target=ask, kwargs={"add_new": True})
    second.start()
    (flight,) = services.models.catalog._flights.values()
    for _ in range(500):
        if flight.add_new:
            break
        time.sleep(0.01)
    answer.set()
    first.join(10)
    second.join(10)
    assert len(lists.asked) == 1
    assert [update.added for update in updates] == [("mx-a",), ("mx-a",)]
    assert len(_news(server)) == 1


# -- the setup in use ------------------------------------------------------------------


def test_another_account_settles_again_which_models_are_gone(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    lists.offer(["mx-b"])
    services.models.discover("main")
    before = _state(services)

    services.providers.set_auth("main", secret="sk-second-not-real")
    after = _state(services)
    assert after.generation > before.generation and after.complete_at is None
    models = _saved(services)
    assert {m.listed for m in models.values()} == {None}
    assert models["mx-a"].unlisted_at is None and models["mx-a"].listed_at

    # The new account has it too: it came back.
    lists.offer(["mx-a"])
    update = services.models.discover("main")
    assert update.changes.recovered == (models["mx-a"].id,)
    assert update.changes.unlisted == (models["mx-b"].id,)


def test_off_and_on_starts_over_without_forgetting_the_list(services, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    lists.offer(["mx-b"])
    services.models.discover("main")
    before = _state(services)
    services.providers.set_enabled("main", False)
    services.providers.set_enabled("main", True)
    after = _state(services)
    assert after.generation == before.generation + 2
    assert after.complete_at == before.complete_at
    assert _saved(services)["mx-a"].listed is False


def test_a_renamed_provider_and_its_call_settings_are_the_same_setup(services, lists) -> None:
    lists.offer(["mx-a"])
    services.models.discover("main")
    before = _state(services)
    services.providers.rename("main", "office")
    services.providers.update("office", settings={"stream_read_timeout_s": 90})
    assert _state(services, "office") == before


def test_a_renewed_token_keeps_the_list_and_another_sign_in_does_not(app_ctx) -> None:
    renewals: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        renewals.append(request)
        return httpx.Response(200, json={"access_token": "second", "expires_in": 3600})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    providers = ProviderService(app_ctx, http_client=client)
    product = next(preset for preset in PROVIDER_CATALOG if preset.key == "chatgpt")
    record = providers.add(
        AddProviderInput(
            alias="main",
            provider_type=product.provider_type,
            endpoint=product.base_url,
            auth_method="oauth",
            settings={"product_id": "chatgpt"},
        )
    )
    expired = {"access_token": "first", "refresh_token": "more", "expires_at": 0}
    providers.set_oauth(record.id, expired)
    signed_in = app_ctx.catalog_repo.state(record.id).generation
    assert providers.secret_for_call(providers.get(record.id)) == "second"
    assert len(renewals) == 1
    assert app_ctx.catalog_repo.state(record.id).generation == signed_in

    providers.set_oauth(record.id, {"access_token": "third", "expires_at": 9999999999})
    assert app_ctx.catalog_repo.state(record.id).generation > signed_in


def test_no_secret_is_kept_with_the_list(services, lists) -> None:
    lists.offer(["mx-a"])
    services.models.discover("main")
    services.providers.set_auth("main", secret="sk-second-not-real")
    lists.offer(httpx.Response(401, json={"error": {"message": "sk-second-not-real is wrong"}}))
    services.models.refresh("main")
    rows = [dict(r) for r in services.ctx.db.query("SELECT * FROM provider_catalogs")]
    rows += [dict(r) for r in services.ctx.db.query("SELECT * FROM models")]
    assert "not-real" not in repr(rows)


# -- what else reads the list or writes the model -----------------------------------------


def _caller(services, model):
    from rinari.models.router import ModelRouter
    from rinari.runtime.model_caller import ModelCaller

    router = ModelRouter(services.providers, services.models, services.models._client)
    return ModelCaller(router, services.providers.get(model.provider_id), model.id)


def _window(services, model) -> int:
    return _known_window(services, model)["window_tokens"]


def _known_window(services, model) -> dict:
    from rinari.context.settings import window

    return window(services.ctx, _caller(services, model))


def test_a_turn_and_the_model_list_see_the_same_window(services, server, lists) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64000}])
    services.models.discover("main")
    (model,) = _saved(services).values()
    assert _window(services, model) == 64000
    server.drain_events()

    # The turn is the first to hear of it, and the saved model learns it too.
    from rinari.context import windows

    lists.offer([{"id": "mx-a", "context_length": 128000}])
    windows.forget(services.ctx)
    assert _window(services, model) == 128000
    saved = _saved(services)["mx-a"].settings["discovered_capabilities"]
    assert saved["max_context_tokens"] == 128000
    assert [news["changes"]["changed"] for news in _news(server)] == [[model.id]]


@pytest.mark.parametrize("change", ["key", "endpoint", "off and on"])
def test_a_window_of_another_setup_is_not_used(services, lists, change) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64000}])
    services.models.discover("main")
    (model,) = _saved(services).values()
    assert _window(services, model) == 64000
    lists.offer([{"id": "mx-a", "context_length": 128000}])
    lists.offer([{"id": "mx-a", "context_length": 128000}], OTHER)
    assert _window(services, model) == 64000
    if change == "key":
        services.providers.set_auth("main", secret="sk-second-not-real")
    elif change == "endpoint":
        services.providers.update("main", endpoint=OTHER)
    else:
        services.providers.set_enabled("main", False)
        services.providers.set_enabled("main", True)
    assert _window(services, model) == 128000


def test_a_model_the_list_leaves_out_keeps_the_window_it_said_last(services, lists) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64000}, "mx-b"])
    services.models.discover("main")
    model = _saved(services)["mx-a"]
    lists.offer(["mx-b"])
    services.models.discover("main")
    known = _known_window(services, model)
    assert known["window_tokens"] == 64000
    # With the date it was said on, not that of the list that left it out.
    assert known["discovered_at"] == model.settings["discovered_at"]


def test_a_check_does_not_undo_what_changed_while_it_ran(services, lists) -> None:
    lists.offer(["mx-a"])
    lists.meanwhile.append(lambda: services.providers.rename("main", "office"))
    assert services.providers.test("main").connected
    record = services.providers.get("office")
    assert record.status_connected is True and record.alias == "office"

    # And its result is not one of the endpoint that took its place.
    lists.meanwhile.append(lambda: services.providers.update("office", endpoint=OTHER))
    services.providers.test("office")
    record = services.providers.get("office")
    assert record.endpoint == OTHER and record.status_connected is None


def test_learning_a_protocol_does_not_undo_what_changed_meanwhile(app_ctx) -> None:
    from rinari.models.router import ModelRouter

    providers = ProviderService(app_ctx)
    models = ModelService(app_ctx, providers)
    providers.add(
        AddProviderInput(alias="main", provider_type="custom", endpoint=HOST, secret="sk-not-real")
    )
    model = models.add("main", "mx-a", "mx-a")
    renamed: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/messages"):
            message = "Model does not support this protocol"
            return httpx.Response(400, json={"error": {"message": message}})
        if not renamed:
            renamed.append(models.alias(model.id, "favourite"))
        text = {"type": "text", "text": "OK"}
        return httpx.Response(200, json={"content": [text], "stop_reason": "end_turn"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    router = ModelRouter(providers, models, http_client=client)
    request = ModelRequest(model="mx-a", messages=(ChatMessage.user("hi"),))
    router.invoke(providers.get("main"), model.id, request)
    saved = app_ctx.model_repo.get(model.id)
    assert saved.settings["transport"] == "anthropic" and saved.alias == "favourite"


# -- a real call -------------------------------------------------------------------------


def _ask(services, model, **request) -> None:
    messages = (ChatMessage.user("hi"),)
    _caller(services, model).invoke(ModelRequest(model="", messages=messages, **request))


def test_a_model_that_answers_though_it_left_the_list_is_told_once(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    lists.offer(["mx-b"])
    services.models.discover("main")
    model = _saved(services)["mx-a"]
    server.drain_events()

    _ask(services, model)
    _ask(services, model)
    (news,) = _news(server)
    assert (news["reason"], news["model_id"]) == ("checked", model.id)
    after = services.models.resolve(model.id)
    assert after.check_kind == "call" and after.check_error is None
    assert after.answered_at == after.check_at > after.unlisted_at
    # What the provider's list says of it is another matter.
    assert after.availability == "unavailable" and after.listed is False


def test_a_call_that_fails_keeps_its_kind_and_the_last_answer(services, server, lists) -> None:
    lists.offer(["mx-a"])
    services.models.discover("main")
    model = _saved(services)["mx-a"]
    _ask(services, model)
    good = services.models.resolve(model.id)
    server.drain_events()

    lists.says = httpx.Response(401, json={"error": {"message": "sk-first-not-real is wrong"}})
    with pytest.raises(ProviderError):
        _ask(services, model)
    after = services.models.resolve(model.id)
    assert after.check_error == "AUTH" and after.check_at > good.check_at
    assert after.answered_at == good.answered_at
    # One bad call reloads nothing.
    assert _news(server) == []
    assert after.updated_at == good.updated_at


def test_an_empty_answer_is_not_one(services, lists) -> None:
    model = services.models.add("main", "mx-a", "mx-a")
    lists.says = _said("")
    _ask(services, model)
    after = services.models.resolve(model.id)
    assert after.check_error == "EMPTY_RESPONSE" and after.answered_at is None


def test_a_cancelled_call_says_nothing_of_the_model(services, lists) -> None:
    from rinari.runtime.cancellation import CancellationToken

    model = services.models.add("main", "mx-a", "mx-a")
    token = CancellationToken()
    token.cancel()
    with pytest.raises(CancelledError):
        _ask(services, model, cancellation=token)
    assert services.models.resolve(model.id).check_at is None


def test_a_call_to_the_previous_endpoint_says_nothing_of_the_new_one(services, lists) -> None:
    model = services.models.add("main", "mx-a", "mx-a")
    lists.meanwhile.append(lambda: services.providers.update("main", endpoint=OTHER))
    _ask(services, model)
    assert services.models.resolve(model.id).answered_at is None

    _ask(services, model)
    assert services.models.resolve(model.id).answered_at
    # Nor does an answer of the account that was there before.
    services.providers.set_auth("main", secret="sk-second-not-real")
    assert services.models.resolve(model.id).answered_at is None


def test_a_test_is_kept_and_told_when_it_goes_another_way(services, server, lists) -> None:
    model = services.models.add("main", "mx-a", "mx-a")
    assert _call(server, "model.test", ref=model.id)["ok"] is True
    assert services.models.resolve(model.id).check_kind == "test"
    assert [news["reason"] for news in _news(server)] == ["checked"]
    _call(server, "model.test", ref=model.id)
    assert _news(server) == []

    lists.says = httpx.Response(503, json={"error": {"message": "busy"}})
    assert _call(server, "model.test", ref=model.id)["ok"] is False
    assert services.models.resolve(model.id).check_error == "SERVER_ERROR"
    assert [news["reason"] for news in _news(server)] == ["checked"]


def test_a_provider_synced_from_another_place_brings_no_hidden_model(services) -> None:
    from rinari.library.kinds import ProviderKind

    services.models.add("main", "mx-a", "mx-a")
    services.models.remove("mx-a")
    kind = ProviderKind(SimpleNamespace(ctx=services.ctx, services=services, now=lambda: "t1"))
    (piece,) = kind.read()[0].values()
    value = {**piece.value, "models": [{"model": "mx-a", "alias": "a"}, {"model": "mx-b"}]}
    kind.apply(piece.key, value)
    assert set(_saved(services)) == {"mx-b"}


def test_a_network_failure_is_kept_by_its_kind(services) -> None:
    def cut(provider):
        raise NetworkError("the connection was cut")

    services.models.catalog._read = cut
    with pytest.raises(NetworkError):
        services.models.discover("main")
    assert _state(services).error == "NETWORK"
