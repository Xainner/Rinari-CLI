"""An image that was made, and paid for, is not lost nor asked for again:
a lost answer, a batch cut in the middle, a result that could not be downloaded."""

from __future__ import annotations

import base64
import io
import itertools
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol.server import EngineServer
from rinari.images import more_connectors
from rinari.images.connectors import (
    ChatGPTImagesConnector,
    ImageConnectorError,
    ImageJob,
    OpenAIImagesConnector,
)
from rinari.images.more_connectors import (
    ComfyUIConnector,
    FalImagesConnector,
    GoogleImagesConnector,
    McpImagesConnector,
    OpenRouterImagesConnector,
)
from rinari.shared.errors import InvalidUsageError
from rinari.tools.definition import ToolErrorCode, TurnState
from rinari.tools.native.image_create import ImageHost

MAY_BE_CHARGED = "may have been made, and charged, although its answer was lost"
LOST = {
    "slow": httpx.ReadTimeout("no answer"),
    "cut": httpx.RemoteProtocolError("peer closed connection"),
    "reset": httpx.ReadError("reset"),
}


def _png(color="purple") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(out, format="PNG")
    return out.getvalue()


def _b64(color="purple") -> str:
    return base64.b64encode(_png(color)).decode()


def _client(handler):
    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def _openai(handler) -> OpenAIImagesConnector:
    return OpenAIImagesConnector(
        id="openai",
        kind="openai",
        label="OpenAI",
        api_key="sk-test",
        client_factory=_client(handler),
    )


def _google(handler) -> GoogleImagesConnector:
    return GoogleImagesConnector(
        id="g", kind="google", label="Google", api_key="g1", client_factory=_client(handler)
    )


def _fal(handler) -> FalImagesConnector:
    return FalImagesConnector(
        id="fal", kind="fal", label="FAL", api_key="k1", client_factory=_client(handler)
    )


def _google_answer(color="gold") -> httpx.Response:
    part = {"inlineData": {"mimeType": "image/png", "data": _b64(color)}}
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(more_connectors, "FETCH_PAUSE_S", 0, raising=False)


@pytest.fixture
def make(app_ctx, tmp_path, monkeypatch):
    """`make(connector, operation, args)`: the image tool with that connector."""
    home = tmp_path / "home"
    home.mkdir()
    services = build_services(app_ctx, user_home=home)
    services.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    services.models.add("fake", "fake-model-1", "fake-one")
    services.providers.use("fake")
    engine = EngineServer(services)
    line = json.dumps({"id": "1", "method": "session.create", "params": {"chat": True}})
    session_id = engine.handle_line(line)["result"]["session"]["id"]
    events: list[tuple[str, dict]] = []

    def run(connector, operation="generate", **args):
        host = ImageHost(services)
        monkeypatch.setattr(host.service, "connector", lambda _operation: connector)
        ctx = SimpleNamespace(
            session_id=session_id,
            artifact_store=services.artifacts,
            tool_call_id="call_img",
            turn_state=TurnState(),
            activity_sink=lambda name, payload: events.append((name, payload)),
        )
        result = host.run(operation, {"prompt": "a moon", **args}, ctx)
        return result, events

    yield run
    engine.close()


# -- a lost answer ---------------------------------------------------------------------


@pytest.mark.parametrize("lost", LOST.values(), ids=LOST)
def test_a_paid_image_whose_answer_was_lost_is_not_said_to_be_worth_repeating(make, lost) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise lost

    result, events = make(_openai(handler))
    assert result.ok is False and result.error.retryable is False
    assert result.data == {"outcome": "unknown"}
    assert result.error.message.startswith("OpenAI did not answer (")
    assert MAY_BE_CHARGED in result.error.message
    assert events == []


def test_a_request_that_never_left_can_be_repeated(make) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    result, _ = make(_openai(handler))
    assert result.error.code is ToolErrorCode.NETWORK_ERROR
    assert result.error.retryable is True and result.data is None
    assert result.error.message == "OpenAI could not be reached (ConnectError)"


@pytest.mark.parametrize(
    ("status", "unknown"), [(502, True), (504, True), (524, True), (500, False), (503, False)]
)
def test_only_a_gateway_that_lost_the_answer_leaves_it_unknown(make, status, unknown) -> None:
    result, _ = make(_openai(lambda r: httpx.Response(status, text="upstream")))
    assert result.error.retryable is not unknown
    assert result.data == ({"outcome": "unknown"} if unknown else None)
    assert (MAY_BE_CHARGED in result.error.message) is unknown


def test_an_answer_nobody_can_read_may_have_been_charged(make) -> None:
    result, _ = make(_openai(lambda r: httpx.Response(200, text="<html>")))
    assert result.error.retryable is False and result.data == {"outcome": "unknown"}
    assert "could not be read" in result.error.message


def _chatgpt(handler, **kw) -> ChatGPTImagesConnector:
    return ChatGPTImagesConnector(
        id="codex",
        kind="chatgpt",
        label="ChatGPT",
        model="gpt-sub",
        client_factory=_client(handler),
        **{"token": lambda: "tok", **kw},
    )


@pytest.mark.parametrize("answer", ["cut", 504])
def test_an_image_of_the_subscription_is_simply_asked_for_again(make, answer) -> None:
    """It costs nothing more: stopping to ask the owner would only be in the way."""

    def handler(request: httpx.Request) -> httpx.Response:
        if answer == "cut":
            raise httpx.RemoteProtocolError("cut")
        return httpx.Response(answer, text="upstream")

    result, _ = make(_chatgpt(handler))
    assert result.error.retryable is True and result.data is None
    assert MAY_BE_CHARGED not in result.error.message


def test_a_sign_in_that_failed_says_its_own_words(make) -> None:
    def token() -> str:
        raise InvalidUsageError("Sign in to ChatGPT again")

    result, _ = make(_chatgpt(lambda r: httpx.Response(500), token=token))
    assert result.error.message == "ChatGPT: Sign in to ChatGPT again"
    assert result.error.retryable is False and result.data is None


# -- a batch cut in the middle ---------------------------------------------------------


def test_the_images_already_made_are_kept_when_a_later_one_fails(make) -> None:
    calls = itertools.count(1)

    def handler(request: httpx.Request) -> httpx.Response:
        if next(calls) == 3:
            raise httpx.ReadTimeout("no answer")
        return _google_answer()

    result, events = make(_google(handler), count=4)
    assert result.ok and len(result.data["images"]) == 2
    assert next(calls) == 4  # it stopped there: nothing more was spent
    assert result.data["missing"] == (
        "2 of the 4 images asked for came: Google did not answer (ReadTimeout). "
        "That one may have been made, and charged, anyway"
    )
    # Two were made: two are counted.
    assert events[0][1]["images"] == 2
    assert events[0][1]["cost_usd"] == pytest.approx(2 * 0.039)


def test_a_whole_batch_says_nothing_is_missing(make) -> None:
    result, _ = make(_google(lambda r: _google_answer()), count=3)
    assert result.ok and len(result.data["images"]) == 3 and "missing" not in result.data


def test_a_batch_that_fails_from_the_start_is_a_failure(make) -> None:
    result, events = make(_google(lambda r: httpx.Response(429, json={})), count=3)
    assert result.ok is False and result.error.code is ToolErrorCode.RATE_LIMITED
    assert result.error.retryable is True and events == []


def test_the_subscription_keeps_what_it_made_too() -> None:
    event = {
        "type": "response.output_item.done",
        "item": {"type": "image_generation_call", "result": _b64()},
    }
    calls = itertools.count(1)

    def handler(request: httpx.Request) -> httpx.Response:
        if next(calls) == 2:
            return httpx.Response(429, json={"detail": "slow down"})
        return httpx.Response(200, text="data: " + json.dumps(event))

    batch = _chatgpt(handler).run(ImageJob("generate", "a moon", count=3))
    assert len(batch.images) == 1
    assert batch.missing == (
        "1 of the 3 images asked for came: ChatGPT is rate limiting (429). slow down"
    )


# -- made, but left where it could not be fetched ----------------------------------------


def _fal_service(downloads):
    """A FAL that leaves two images at links; `downloads` answers each fetch."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            urls = [{"url": f"https://cdn.example/{n}.png"} for n in ("a", "b")]
            return httpx.Response(200, json={"images": urls})
        answer = downloads(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return handler, seen


def _png_answer() -> httpx.Response:
    return httpx.Response(200, content=_png(), headers={"content-type": "image/png"})


def test_a_download_that_fails_is_repeated_not_the_image(make) -> None:
    tries = itertools.count(1)
    handler, seen = _fal_service(
        lambda r: httpx.ReadError("reset") if next(tries) == 1 else _png_answer()
    )
    result, _ = make(_fal(handler), count=2)
    assert result.ok and len(result.data["images"]) == 2 and "missing" not in result.data
    assert [line for line in seen if line.startswith("POST")] == ["POST /fal-ai/flux/schnell"]


def test_an_image_that_cannot_be_downloaded_says_where_it_is(make) -> None:
    handler, seen = _fal_service(
        lambda r: httpx.Response(404) if r.url.path == "/b.png" else _png_answer()
    )
    result, _ = make(_fal(handler), count=2)
    assert result.ok and len(result.data["images"]) == 1
    assert "HTTP 404" in result.data["missing"]
    assert "https://cdn.example/b.png" in result.data["missing"]
    assert seen.count("GET /b.png") == 1  # it is not there: asking again changes nothing


def test_a_paid_batch_that_could_not_be_fetched_at_all_is_counted_and_not_repeated(make) -> None:
    handler, seen = _fal_service(lambda r: httpx.Response(503))
    result, events = make(_fal(handler), count=2)
    assert result.ok is False and result.error.retryable is False
    for name in ("a", "b"):
        assert f"https://cdn.example/{name}.png" in result.error.message
        assert seen.count(f"GET /{name}.png") == more_connectors.FETCH_ATTEMPTS
    assert "instead of asking for it again" in result.error.message
    # What it cost counts for the spend cap.
    assert events[0][0] == "media.generated"
    assert events[0][1]["images"] == 0 and events[0][1]["cost_usd"] == pytest.approx(0.006)


def test_openrouter_counts_what_it_charged_for_an_image_left_at_a_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(410)
        image = {"image_url": {"url": "https://cdn.example/x.png"}}
        return httpx.Response(
            200,
            json={"choices": [{"message": {"images": [image]}}], "usage": {"cost": 0.02}},
        )

    router = OpenRouterImagesConnector(
        id="or", kind="openrouter", label="OpenRouter", api_key="r", client_factory=_client(handler)
    )
    batch = router.run(ImageJob("generate", "a moon"))
    assert batch.images == () and batch.cost_usd == pytest.approx(0.02)
    assert "https://cdn.example/x.png" in batch.missing


# -- a local server that keeps working -----------------------------------------------------


def _comfy(handler, sleep=lambda _s: None) -> ComfyUIConnector:
    return ComfyUIConnector(
        id="comfy",
        kind="comfyui",
        label="ComfyUI",
        client_factory=_client(handler),
        workflows={"generate": {"3": {"inputs": {"text": "{{prompt}}"}}}},
        sleep=sleep,
    )


def _comfy_service(history, view=_png_answer):
    queued: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/prompt":
            queued.append("p")
            return httpx.Response(200, json={"prompt_id": "p1"})
        answer = history() if request.url.path == "/history/p1" else view()
        if isinstance(answer, Exception):
            raise answer
        return answer

    return handler, queued


def _done() -> httpx.Response:
    node = {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}
    return httpx.Response(200, json={"p1": {"outputs": {"9": node}}})


def test_a_look_that_failed_does_not_queue_the_work_again(make) -> None:
    looks = iter(
        [httpx.ReadTimeout("busy"), httpx.ConnectError("busy"), httpx.Response(200, json={})]
    )
    views = iter([httpx.ReadError("reset"), _png_answer()])
    handler, queued = _comfy_service(lambda: next(looks, None) or _done(), lambda: next(views))
    result, _ = make(_comfy(handler))
    assert result.ok, result.error
    assert queued == ["p"]


def test_a_server_that_closed_is_not_waited_for_a_quarter_of_an_hour(make) -> None:
    handler, _ = _comfy_service(lambda: httpx.ConnectError("refused"))
    slept: list[float] = []
    result, _ = make(_comfy(handler, slept.append))
    assert "stopped answering" in result.error.message and result.error.retryable is True
    assert len(slept) == more_connectors.MAX_UNANSWERED_LOOKS - 1


def test_work_that_goes_on_there_is_not_queued_twice(make, monkeypatch) -> None:
    clock = itertools.count(0, 400)
    monkeypatch.setattr(
        more_connectors,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _s: None),
    )
    handler, _ = _comfy_service(lambda: httpx.Response(200, json={}))
    result, _ = make(_comfy(handler))
    assert result.error.code is ToolErrorCode.TIMEOUT and result.error.retryable is False
    assert result.data == {"outcome": "unknown"}
    assert "still queued or running there" in result.error.message
    assert MAY_BE_CHARGED not in result.error.message  # it is the owner's own computer


# -- an MCP server -----------------------------------------------------------------------


def _mcp(call, handler=lambda r: httpx.Response(404)) -> McpImagesConnector:
    return McpImagesConnector(
        id="lab",
        kind="mcp",
        label="Visual",
        call=call,
        client_factory=_client(handler),
        tools={"generate": {"tool": "make", "prompt_arg": "prompt"}},
    )


@pytest.mark.parametrize("uncertain", [True, False])
def test_an_mcp_tool_that_went_quiet_may_have_made_it(make, uncertain) -> None:
    from rinari.mcp.client import McpError

    def call(tool, arguments):
        raise McpError("MCP_TIMEOUT", "no answer in 60 s", uncertain=uncertain)

    result, _ = make(_mcp(call))
    assert result.error.retryable is False
    assert result.data == ({"outcome": "unknown"} if uncertain else None)
    assert (MAY_BE_CHARGED in result.error.message) is uncertain


def test_an_mcp_result_rinari_cannot_open_is_told_by_its_links() -> None:
    link = "https://media.example/a.png"
    answer = {"content": [{"type": "text", "text": f"Done: {link}"}]}
    with pytest.raises(ImageConnectorError, match="no image Rinari can read") as failed:
        _mcp(lambda *_: answer).run(ImageJob("generate", "a moon"))
    assert link in str(failed.value)
