"""What a provider's answer to «which models are there» is worth (2026-12 review).

A list decides which saved models are gone, so an answer that is no list, or
only a part of one, must never read as the whole list.
"""

from __future__ import annotations

import httpx
import pytest

from rinari.application.model_service import ModelService
from rinari.application.provider_service import AddProviderInput, ProviderService
from rinari.providers.adapters.anthropic import AnthropicAdapter
from rinari.providers.adapters.base import COMPLETE, PARTIAL, UnreadableModelList
from rinari.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from rinari.providers.adapters.responses import OpenAIResponsesAdapter
from rinari.providers.adapters.subscriptions import ChatGPTAdapter, CopilotAdapter
from rinari.shared.errors import NetworkError, ProviderModelError

URL = "https://api.example.com/v1"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _answers(*answers) -> tuple[httpx.Client, list[httpx.Request]]:
    """A server that gives these answers in order, and what it was asked."""
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        answer = answers[len(asked)]
        asked.append(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    return _client(handler), asked


def _openai(client):
    return OpenAICompatibleAdapter(URL, client=client)


def _responses(client):
    return OpenAIResponsesAdapter(URL, client=client)


ADAPTERS = {
    "chat": (_openai, "data", "id"),
    "responses": (_responses, "data", "id"),
    "anthropic": (lambda client: AnthropicAdapter(client=client), "data", "id"),
    "chatgpt": (lambda client: ChatGPTAdapter(client=client), "models", "slug"),
    "copilot": (lambda client: CopilotAdapter(client=client), "data", "id"),
}


def _ids(listing) -> list[str]:
    return [model.provider_model_id for model in listing.models]


# -- the shape ----------------------------------------------------------------


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize(
    "payload",
    [
        {"message": "not a model list"},
        {"error": {"message": "try again later"}},
        {"data": "soon", "models": "soon"},
        {"data": {"mx-1": {}}, "models": {"mx-1": {}}},
        {"data": None, "models": None},
        {"data": [{"title": "mx-1"}], "models": [{"title": "mx-1"}]},
        {},
        httpx.Response(200, text="null"),
        "ok",
    ],
)
def test_an_answer_without_a_list_is_an_error_and_not_an_empty_list(name, payload) -> None:
    build, _, _ = ADAPTERS[name]
    client, _ = _answers(payload)
    with pytest.raises(UnreadableModelList) as raised:
        build(client).listing("sk-test", URL)
    assert "not with a list of models" in raised.value.message


@pytest.mark.parametrize("name", ADAPTERS)
def test_an_empty_list_is_an_answer(name) -> None:
    build, key, _ = ADAPTERS[name]
    client, _ = _answers({"object": "list", key: []})
    listing = build(client).listing("sk-test", URL)
    assert listing.models == () and listing.coverage == COMPLETE


def test_a_local_server_with_nothing_loaded_writes_its_empty_list_as_null() -> None:
    client, _ = _answers({"object": "list", "data": None})
    assert _openai(client).listing(None).models == ()


def test_the_error_repeats_what_the_provider_said_without_its_key() -> None:
    key = "sk-0123456789abcdefghijklmnop"
    client, _ = _answers({"error": {"message": f"{key} may not list models"}})
    with pytest.raises(UnreadableModelList) as raised:
        _openai(client).listing(key)
    assert "may not list models" in raised.value.message
    assert key not in raised.value.message


def test_an_entry_without_an_id_leaves_the_list_partial() -> None:
    client, _ = _answers({"data": [{"id": "mx-1"}, {"id": None}, {"name": "mx-3"}, "mx-4"]})
    listing = _openai(client).listing(None)
    assert _ids(listing) == ["mx-1", "mx-4"]
    assert listing.coverage == PARTIAL
    assert "2 of its entries" in listing.detail


def test_models_the_provider_lists_without_offering_them_do_not_make_it_partial() -> None:
    client, _ = _answers(
        {"models": [{"slug": "mx-1"}, {"slug": "mx-hidden", "visibility": "hide"}]}
    )
    listing = ChatGPTAdapter(client=client).listing("token", URL)
    assert _ids(listing) == ["mx-1"] and listing.coverage == COMPLETE


# -- the pages ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "parameter"), [("anthropic", "after_id"), ("chat", "after"), ("responses", "after")]
)
def test_a_list_in_pages_is_read_to_the_end(name, parameter) -> None:
    build, _, _ = ADAPTERS[name]
    client, asked = _answers(
        {"data": [{"id": "mx-1"}, {"id": "mx-2"}], "has_more": True, "last_id": "mx-2"},
        # No `last_id`: the last entry of the page is the cursor.
        {"data": [{"id": "mx-3"}], "has_more": True},
        {"data": [{"id": "mx-4"}], "has_more": False, "last_id": "mx-4"},
    )
    listing = build(client).listing("sk-test", URL)
    assert _ids(listing) == ["mx-1", "mx-2", "mx-3", "mx-4"]
    assert listing.coverage == COMPLETE and listing.detail == ""
    assert [request.url.params.get(parameter) for request in asked] == [None, "mx-2", "mx-3"]


@pytest.mark.parametrize(
    "second",
    [
        httpx.Response(503),
        httpx.Response(401),
        httpx.Response(200, text="<html>"),
        httpx.ConnectError("refused"),
        {"message": "not a model list"},
    ],
    ids=["503", "401", "no-json", "unreachable", "no-list"],
)
def test_a_page_that_fails_leaves_the_list_partial(second) -> None:
    client, _ = _answers({"data": [{"id": "mx-1"}], "has_more": True, "last_id": "mx-1"}, second)
    listing = AnthropicAdapter(client=client).listing("sk-test", URL)
    assert _ids(listing) == ["mx-1"]
    assert listing.coverage == PARTIAL and listing.detail


def test_a_first_page_that_fails_is_the_failure_it_was() -> None:
    client, _ = _answers(httpx.Response(503))
    with pytest.raises(ProviderModelError):
        AnthropicAdapter(client=client).listing("sk-test", URL)
    client, _ = _answers(httpx.ConnectError("refused"))
    with pytest.raises(NetworkError):
        _openai(client).listing(None)


def test_a_cursor_that_repeats_stops_and_leaves_the_list_partial() -> None:
    page = {"data": [{"id": "mx-1"}], "has_more": True, "last_id": "mx-1"}
    client, asked = _answers(page, page, page)
    listing = _openai(client).listing(None)
    assert _ids(listing) == ["mx-1"] and listing.coverage == PARTIAL
    assert len(asked) == 2


@pytest.mark.parametrize(
    "more", [{"next_page_token": "abc"}, {"next": "/v1/models?page=2"}, {"has_more": True}]
)
def test_a_next_page_nobody_knows_how_to_ask_for_leaves_the_list_partial(more) -> None:
    entries = [] if "has_more" in more else [{"id": "mx-1"}]
    client, asked = _answers({"data": entries, **more})
    listing = _openai(client).listing(None)
    assert listing.coverage == PARTIAL and len(asked) == 1


def test_a_list_that_never_ends_is_cut(monkeypatch) -> None:
    monkeypatch.setattr("rinari.providers.adapters.listing.MAX_PAGES", 3)
    pages = [{"data": [{"id": f"mx-{n}"}], "has_more": True} for n in range(9)]
    client, asked = _answers(*pages)
    listing = _openai(client).listing(None)
    assert _ids(listing) == ["mx-0", "mx-1", "mx-2"] and listing.coverage == PARTIAL
    assert len(asked) == 3


# -- what the saved models learn from it --------------------------------------


@pytest.fixture
def world(app_ctx):
    """One provider with two saved models, and answers set by the test."""
    answers: dict = {"now": {"data": [{"id": "mx-1"}, {"id": "mx-2"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        answer = answers["now"]
        if callable(answer):
            return answer(request)
        return httpx.Response(200, json=answer)

    client = _client(handler)
    providers = ProviderService(app_ctx, http_client=client)
    providers.add(
        AddProviderInput(alias="main", provider_type="custom", endpoint=URL, secret="sk-test")
    )
    models = ModelService(app_ctx, providers, http_client=client)
    models.refresh("main", add_new=True)
    return answers, models


def _available(models) -> dict[str, str]:
    return {m.provider_model_id: m.availability for m in models.list("main")}


@pytest.mark.parametrize(
    "answer",
    [{"message": "not a model list"}, {"data": None}, {"data": [{"title": "mx-1"}]}],
)
def test_an_answer_without_a_list_leaves_every_model_as_it_was(world, answer) -> None:
    """One odd 200 left every model of the provider unavailable."""
    answers, models = world
    answers["now"] = answer
    result = models.refresh("main")["main"]
    assert _available(models) == {"mx-1": "available", "mx-2": "available"}
    assert result.marked_unavailable == 0
    assert "not with a list of models" in result.error


def test_a_part_of_the_list_never_makes_a_model_unavailable(world) -> None:
    answers, models = world

    def paged(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("after"):
            return httpx.Response(503)
        entries = [{"id": "mx-1"}, {"id": "mx-9"}]
        return httpx.Response(200, json={"data": entries, "has_more": True})

    answers["now"] = paged
    result = models.refresh("main", add_new=True)["main"]
    assert _available(models) == {"mx-1": "available", "mx-2": "available", "mx-9": "available"}
    assert result.added == ("mx-9",) and result.marked_unavailable == 0


def test_a_provider_that_answers_without_a_list_is_connected_and_says_so(world) -> None:
    answers, models = world
    answers["now"] = {"message": "not a model list"}
    health = models._providers.test("main")
    assert health.connected is True and health.models_discovered == 0
    assert "not with a list of models" in health.detail
