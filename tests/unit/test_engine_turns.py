"""Engine Protocol slice 2: live turns, streaming, cancel, approvals (TDD)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.server import EngineServer
from rinari.engine_protocol.transports.stdio import run_stdio
from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
)
from rinari.policy.approvals import ApprovalRequest
from rinari.providers.errors import ProviderError, ProviderErrorCode
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.errors import CancelledError


@dataclass
class FakeModel:
    scripted: list[ModelResponse]
    requests: list[ModelRequest] = field(default_factory=list)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0)


class FakeStreamModel(FakeModel):
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=True, tool_calls=True, structured_output=True)

    def invoke_stream(self, request, on_delta):
        self.requests.append(request)
        on_delta("he")
        on_delta("llo")
        return self.scripted.pop(0)


class FakeBlockingModel(FakeModel):
    def __init__(self, scripted, gate: threading.Event, abort: threading.Event) -> None:
        super().__init__(scripted)
        self._gate = gate
        self._abort = abort

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        while not self._abort.wait(0.05):
            if self._gate.wait(0.05):
                break
        if self._abort.is_set():
            raise CancelledError("test abort")
        return self.scripted.pop(0)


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


def _req(request_id, method, params=None):
    line: dict = {"id": request_id, "method": method}
    if params is not None:
        line["params"] = params
    return json.dumps(line)


def _create_chat(server, tmp_path, tag="t"):
    response = server.handle_line(
        _req(f"{tag}-c", "session.create", {"cwd": str(tmp_path), "chat": True})
    )
    assert response is not None and response["ok"] is True
    return response["result"]["session"]["id"]


def test_workspace_search_and_text_attachment_reach_model(server, tmp_path, monkeypatch) -> None:
    note = tmp_path / "hardware.txt"
    note.write_text("CPU: test-chip", encoding="utf-8")
    session_id = _create_chat(server, tmp_path, tag="att")
    search = server.handle_line(
        _req("att-s", "workspace.file.search", {"session_id": session_id, "query": "hardware"})
    )
    assert search is not None and search["ok"] is True
    assert search["result"]["files"][0]["name"] == "hardware.txt"

    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    started = server.handle_line(
        _req(
            "att-t",
            "session.turn.start",
            {
                "session_id": session_id,
                "message": "inspect",
                "attachments": [
                    {"id": "a1", "path": str(note), "name": note.name, "source": "workspace"}
                ],
            },
        )
    )
    assert started is not None and started["ok"] is True
    _collect_until(server, session_id)
    assert fake.requests
    assert "CPU: test-chip" in "\n".join(m.content or "" for m in fake.requests[0].messages)


def _collect_until(server, session_id, timeout=30.0):
    terminal = {"turn.completed", "turn.cancelled", "turn.failed", "turn.stopped"}
    seen: list = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            payload = evt.get("payload", {})
            if payload.get("session_id") != session_id:
                continue
            seen.append(evt)
            if evt.get("event") in terminal:
                return seen
        time.sleep(0.02)
    return seen


def _answer() -> ModelResponse:
    return ModelResponse(content="hola", stop_reason=StopReason.END_TURN)


def test_declared_visual_attachments_and_tool_need_no_consent(
    server, services, tmp_path, monkeypatch
):
    from PIL import Image

    from rinari.application.vision_consent import confirmed
    from rinari.models.types import ToolCall

    sid = _create_chat(server, tmp_path, "consent")
    path = tmp_path / "rinari.png"
    Image.new("RGB", (40, 30), "purple").save(path)

    class VisualModel(FakeModel):
        def capabilities(self):
            return ProviderCapabilities(vision=True, tool_calls=True)

    fake = VisualModel([_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    started = server.handle_line(
        _req(
            "consent-first",
            "session.turn.start",
            {
                "session_id": sid,
                "message": "Que ves?",
                "attachments": [{"path": str(path)}],
            },
        )
    )
    assert started["ok"], started
    assert any(e["event"] == "turn.completed" for e in _collect_until(server, sid))
    original = next(m.images[0] for m in fake.requests[0].messages if m.images)
    path.unlink()
    fake.scripted.extend(
        [
            ModelResponse(
                content="Voy a ello.",
                tool_calls=(ToolCall("view-again", "fs.read_image", {"path": original.uri}),),
            ),
            _answer(),
        ]
    )
    assert server.handle_line(
        _req(
            "consent-second",
            "session.turn.start",
            {
                "session_id": sid,
                "message": "Usa la herramienta",
            },
        )
    )["ok"]
    events = _collect_until(server, sid)
    assert any(
        e["event"] == "tool.completed" and e["payload"].get("tool") == "fs.read_image"
        for e in events
    ), events
    assert any(m.tool_call_id == "view-again" and m.images for m in fake.requests[-1].messages)
    record = services.sessions.show(sid)
    assert not confirmed(services, record)
    services.models.set_vision(record.model_id, True)
    support = server.handle_line(
        _req("consent-support", "session.image_support", {"session_id": sid})
    )
    assert support["result"]["vision"] is True
    assert support["result"]["confirmed_for_session"] is False
    assert support["result"]["available"] is True


def test_local_image_turn_persists_pixels_and_large_preview(
    server, services, tmp_path, monkeypatch
):
    from PIL import Image

    from rinari.models.images import expand_tool_images
    from rinari.models.types import ToolCall

    path = tmp_path / "imagen con espacios.png"
    Image.new("RGB", (1800, 1000), "purple").save(path)
    session_id = _create_chat(server, tmp_path, "visual")
    services.sessions.set_permission(session_id, "full-access")

    class VisionModel(FakeModel):
        def capabilities(self):
            return ProviderCapabilities(vision=True, tool_calls=True)

    fake = VisionModel(
        [
            ModelResponse(
                content="Voy a ello.",
                tool_calls=(ToolCall("view", "fs.read_image", {"path": str(path)}),),
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    response = server.handle_line(
        _req(
            "visual-turn",
            "session.turn.start",
            {
                "session_id": session_id,
                "message": "Mira la imagen de esta carpeta",
            },
        )
    )
    assert response["ok"], response
    events = _collect_until(server, session_id)
    assert any(e["event"] == "turn.completed" for e in events), events
    assert any(e["event"] == "tool.completed" for e in events), [
        e["payload"].get("error") for e in events if e["event"] == "tool.failed"
    ]
    viewed = next(
        e["payload"]["presentation"]["image"]
        for e in events
        if e["event"] == "tool.completed" and e["payload"]["tool"] == "fs.read_image"
    )
    path.unlink()
    moved = services.sessions.move(session_id, None)
    assert moved.current_cwd != str(tmp_path)
    restored = agent_runtime._restore_history(services, services.sessions.show(session_id))
    image_message = next(m for m in restored if m.tool_call_id == "view")
    assert image_message.role == "tool" and image_message.images[0].encoded()
    assert any(m.images for m in expand_tool_images(restored))
    for dimension in (512, 2048):
        preview = server.handle_line(
            _req(
                f"preview-{dimension}",
                "attachment.preview",
                {
                    "uri": viewed["uri"],
                    "max_dimension": dimension,
                },
            )
        )
        assert preview["ok"], preview
        assert preview["result"]["width"] == min(dimension, 1800)
    invalid = server.handle_line(
        _req(
            "bad-preview",
            "attachment.preview",
            {
                "uri": viewed["uri"],
                "max_dimension": 100000,
            },
        )
    )
    assert not invalid["ok"]
    snapshot = server.handle_line(_req("timeline", "session.timeline", {"ref": session_id}))
    assert snapshot["ok"], snapshot
    assert any(
        item.get("presentation", {}).get("image", {}).get("uri") == viewed["uri"]
        for turn in snapshot["result"]["turns"]
        for item in turn["items"]
    )


# -- live turns -------------------------------------------------------------


def test_channel_request_uses_normal_runtime_and_private_resolution(server, tmp_path, monkeypatch):
    from rinari.models.types import ToolCall

    session_id = _create_chat(server, tmp_path, tag="channel")
    fake = FakeModel(
        scripted=[
            ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="find", name="capability.search", arguments={"query": "channel reply"}
                    ),
                ),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="send", name="channel.reply", arguments={"text": "Respuesta sintética"}
                    ),
                ),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    started = server.handle_line(
        _req(
            "start",
            "operation.start",
            {
                "operation_id": "channel-test",
                "session_id": session_id,
                "message": "Responde citando",
                "channel": {"binding_id": "channel-test", "capabilities": ["channel.reply"]},
            },
        )
    )
    assert started["ok"], started
    requested = None
    deadline = time.time() + 8
    while time.time() < deadline:
        result = server.handle_line(_req(str(time.monotonic_ns()), "channel.pending"))
        assert result["ok"], result
        if result["result"]["requests"]:
            requested = result["result"]["requests"][0]
            break
        time.sleep(0.02)
    assert requested, [m.content for r in fake.requests for m in r.messages if m.role == "tool"]
    resolved = server.handle_line(
        _req(
            "resolve",
            "channel.resolve",
            {
                "request_id": requested["request_id"],
                "binding_id": "channel-test",
                "result": {"ok": True, "data": {"state": "sent", "delivery_id": "synthetic"}},
            },
        )
    )
    assert resolved["ok"]
    events = _collect_until(server, session_id)
    assert any(e["event"] == "turn.completed" for e in events), events


def _channel_turn():
    from types import SimpleNamespace

    return SimpleNamespace(
        channel={"binding_id": "chat-1", "capabilities": ["channel.reply", "channel.info"]},
        operation_id="op-1",
        turn_id="turn-1",
        session_id="ses-1",
        cancel_requested=threading.Event(),
        done=threading.Event(),
    )


@pytest.mark.parametrize("tool", ["channel.reply", "channel.info"])
def test_a_channel_call_cancelled_after_it_left_says_what_is_not_known(tool) -> None:
    from types import SimpleNamespace

    from rinari.engine_protocol.channels import ChannelBroker
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    turn = _channel_turn()
    seen: list[str] = []

    def emit(name, payload):
        seen.append(name)
        if name == "channel.requested":
            # The owner stops the turn while the host is sending it.
            turn.cancel_requested.set()

    ctx = SimpleNamespace(tool_call_id="call-1", deadline_at=None, cancellation=None)
    result = ChannelBroker().call(turn, emit, tool, {"text": "hola"}, ctx)

    assert result.ok is False and result.error.code.value == "CANCELLED"
    assert result.error.retryable is False
    assert seen == ["channel.requested", "channel.cancelled"]
    if tool == "channel.reply":
        # The host had it: the message may be out already.
        assert MAY_HAVE_HAPPENED in result.error.message
        assert result.data["outcome"] == "unknown" and result.data["state"] == "uncertain"
    else:
        # A read changes nothing outside.
        assert MAY_HAVE_HAPPENED not in result.error.message
        assert result.data is None


def test_image_protocol_preserves_reference_and_reaches_model(
    server, services, tmp_path, monkeypatch
):
    from PIL import Image

    path = tmp_path / "synthetic.png"
    Image.new("RGB", (24, 24), "blue").save(path)
    session_id = _create_chat(server, tmp_path, tag="vision")
    configured = server.handle_line(
        _req(
            "vision-config",
            "model.vision.set",
            {"ref": services.sessions.show(session_id).model_id, "enabled": True},
        )
    )
    assert configured["ok"], configured
    imported = server.handle_line(
        _req(
            "image-import", "artifact.receive_image", {"session_id": session_id, "path": str(path)}
        )
    )
    assert imported["ok"], imported
    attachment = imported["result"]["attachment"]

    class Visual(FakeModel):
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, vision=True)

    fake = Visual([_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: fake)
    started = server.handle_line(
        _req(
            "vision-start",
            "operation.start",
            {
                "operation_id": "vision-test",
                "session_id": session_id,
                "message": "Describe",
                "attachments": [attachment],
            },
        )
    )
    assert started["ok"], started
    events = _collect_until(server, session_id)
    assert any(e["event"] == "turn.completed" for e in events)
    user = next(m for m in fake.requests[0].messages if m.images)
    assert user.images[0].uri == attachment["uri"]
    # The model also gets a handle to reuse the image, not only its pixels.
    assert user.content.endswith("User request:\nDescribe")
    assert attachment["uri"] in user.content
    listed = server.handle_line(
        _req("image-list", "artifact.media_list", {"session_id": session_id})
    )
    assert listed["result"]["count"] == 1
    deleted = server.handle_line(
        _req("image-delete", "artifact.delete_media", {"uri": attachment["uri"]})
    )
    assert deleted["ok"], deleted


def test_turn_start_streams_and_completes(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    monkeypatch.setattr(
        agent_runtime, "_caller_for", lambda services, rec: FakeModel(scripted=[_answer()])
    )
    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    assert started["result"]["status"] == "started"
    turn_id = started["result"]["turn_id"]

    events = _collect_until(server, session_id)
    kinds = [e["event"] for e in events]
    assert kinds[0] == "turn.started"
    assert kinds[-1] == "turn.completed"
    completed = events[-1]["payload"]
    assert completed["turn_id"] == turn_id
    assert completed["kind"] == "answer"
    assert completed["content"] == "hola"


def test_turn_streams_content_deltas_in_order(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    monkeypatch.setattr(
        agent_runtime,
        "_caller_for",
        lambda services, rec: FakeStreamModel(scripted=[_answer()]),
    )
    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True

    events = _collect_until(server, session_id)
    delta_events = [e for e in events if e["event"] == "model.content.delta"]
    deltas = [e["payload"]["delta"] for e in delta_events]
    assert deltas == ["he", "llo"]
    assert {e["payload"]["model_call_id"] for e in delta_events} == {"model_1"}
    completed_content = next(e for e in events if e["event"] == "model.content.completed")
    assert completed_content["payload"]["model_call_id"] == "model_1"
    assert completed_content["payload"]["output_kind"] == "final"
    assert completed_content["payload"]["content"] == "hola"
    assert events[-1]["event"] == "turn.completed"


def test_the_answer_a_fallback_starts_again_takes_the_place_of_the_cut_one(
    server, tmp_path, monkeypatch
) -> None:
    """Whoever opened the window meanwhile read both, one after the other."""
    shown: list[str] = []

    class Cut(FakeStreamModel):
        model_id = "main"

        def invoke_stream(self, request, on_delta):
            on_delta("Half an ans")
            raise ProviderError("no credit", code=ProviderErrorCode.QUOTA_EXHAUSTED)

    class Backup(FakeStreamModel):
        model_id = "backup"

        def invoke_stream(self, request, on_delta):
            on_delta("ho")
            (turn,) = server._turns.runtime_state()["active_turns"]
            shown.extend(item["content"] for item in turn["items"] if item.get("content"))
            return self.scripted.pop(0)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: Cut(scripted=[]))
    monkeypatch.setattr(agent_runtime, "_fallback_caller", lambda *_: Backup(scripted=[_answer()]))
    session_id = _create_chat(server, tmp_path)
    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    events = _collect_until(server, session_id)
    assert events[-1]["event"] == "turn.completed" and events[-1]["payload"]["content"] == "hola"
    assert shown == ["ho"]


def test_persisted_timeline_replays_visible_model_content(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path, tag="timeline")
    monkeypatch.setattr(
        agent_runtime,
        "_caller_for",
        lambda services, rec: FakeStreamModel(scripted=[_answer()]),
    )
    started = server.handle_line(
        _req("timeline-start", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    turn_id = started["result"]["turn_id"]
    _collect_until(server, session_id)

    replay = server.handle_line(_req("timeline-read", "session.timeline", {"ref": session_id}))
    assert replay is not None and replay["ok"] is True
    turn = replay["result"]["turns"][0]
    assert turn["turn_id"] == turn_id
    assert turn["user_message"] == "hi"
    assert turn["status"] == "completed"
    assert turn["final_response"] == "hola"
    assert not any(item["event"] == "model.content.delta" for item in turn["items"])
    model = next(item for item in turn["items"] if item["event"] == "model.content.completed")
    assert model["model_call_id"] == "model_1"
    assert model["activity_seq"] > 0


def test_turn_forwards_reasoning_effort_to_model(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)

    started = server.handle_line(
        _req(
            "t1",
            "session.turn.start",
            {"session_id": session_id, "message": "hi", "reasoning_effort": "high"},
        )
    )
    assert started is not None and started["ok"] is True

    events = _collect_until(server, session_id)
    assert fake.requests[0].reasoning_effort == "high"
    assert events[0]["payload"]["reasoning_effort"] == "high"


def test_turn_start_accepts_before_runtime_preparation_finishes(
    server, tmp_path, monkeypatch
) -> None:
    session_id = _create_chat(server, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    real_build = turns_module.build_agent_session

    def delayed_build(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(turns_module, "build_agent_session", delayed_build)
    monkeypatch.setattr(
        agent_runtime, "_caller_for", lambda services, rec: FakeModel(scripted=[_answer()])
    )

    started_at = time.monotonic()
    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    elapsed = time.monotonic() - started_at

    assert started is not None and started["ok"] is True
    assert elapsed < 1
    assert entered.wait(1)
    release.set()
    assert _collect_until(server, session_id)[-1]["event"] == "turn.completed"


def test_runtime_preparation_timeout_becomes_terminal_failure(
    server, tmp_path, monkeypatch
) -> None:
    session_id = _create_chat(server, tmp_path, tag="prep-timeout")
    entered = threading.Event()
    release = threading.Event()
    real_build = turns_module.build_agent_session

    def blocked_build(*args, **kwargs):
        entered.set()
        release.wait(5)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(turns_module, "build_agent_session", blocked_build)
    monkeypatch.setattr(turns_module, "PREPARATION_TIMEOUT_S", 0.1)

    started = server.handle_line(
        _req("prep-timeout-t", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    assert entered.wait(1)
    events = _collect_until(server, session_id, timeout=1)
    release.set()

    assert events[-1]["event"] == "turn.failed"
    assert events[-1]["payload"]["error"]["code"] == "TURN_PREPARATION_TIMEOUT"


def test_an_image_the_agent_downloaded_has_a_thumbnail(server, tmp_path) -> None:
    # 23-oct: an image downloaded with http and presented showed «Only
    # attachment artifacts can be previewed» instead of its card.
    import io

    from PIL import Image

    session_id = _create_chat(server, tmp_path, tag="download-preview")
    buffer = io.BytesIO()
    Image.new("RGB", (900, 600), "red").save(buffer, format="PNG")
    store = server._services.artifacts
    image = store.create(
        session_id, "downloads", "picture.png", buffer.getvalue(), content_type="image/png"
    )
    preview = server.handle_line(
        _req("download-preview", "attachment.preview", {"uri": image.uri()})
    )
    assert preview["ok"], preview
    assert preview["result"]["width"] == 512

    # A file that is not an image still needs to be an attachment.
    text = store.create(session_id, "runtime", "out.json", b"{}")
    refused = server.handle_line(_req("runtime-preview", "attachment.preview", {"uri": text.uri()}))
    assert refused["error"]["code"] == "INVALID_PARAMS"


def test_a_preparation_that_keeps_moving_is_not_cut(server, tmp_path, monkeypatch) -> None:
    # SOIN, 23-oct: on a slow machine every stage took a few seconds and their
    # sum passed the limit; only a stage that does not move is stalled.
    session_id = _create_chat(server, tmp_path, tag="prep-moving")
    real_build = turns_module.build_agent_session

    def slow_stages(*args, **kwargs):
        sink = kwargs.get("activity_sink")
        for stage in ("runtime", "model", "agents", "tools", "context"):
            sink("turn.preparing", {"stage": stage})
            time.sleep(0.3)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(turns_module, "build_agent_session", slow_stages)
    # Each fake stage takes 0.3 s and all five 1.5 s, past the limit. The limit
    # also covers the real stages that follow, which on a busy CI runner took
    # longer than the 0.3 s it used to be.
    monkeypatch.setattr(turns_module, "PREPARATION_TIMEOUT_S", 1.0)
    started = server.handle_line(
        _req("prep-moving-t", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    events = _collect_until(server, session_id)
    # The test model is unreachable: what matters is that the turn got past
    # its preparation, not how the call ended.
    failed = [e for e in events if e["event"] == "turn.failed"]
    assert all(e["payload"]["error"]["code"] != "TURN_PREPARATION_TIMEOUT" for e in failed), failed
    assert any(
        e["event"] == "turn.preparing" and e["payload"].get("stage") == "context" for e in events
    )


def test_cancel_interrupts_runtime_preparation(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path, tag="prep-cancel")
    entered = threading.Event()
    release = threading.Event()
    real_build = turns_module.build_agent_session

    def blocked_build(*args, **kwargs):
        entered.set()
        release.wait(5)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(turns_module, "build_agent_session", blocked_build)
    started = server.handle_line(
        _req("prep-cancel-t", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert started is not None and started["ok"] is True
    assert entered.wait(1)

    cancelled = server.handle_line(
        _req("prep-cancel-stop", "session.turn.cancel", {"session_id": session_id})
    )
    assert cancelled is not None and cancelled["ok"] is True
    events = _collect_until(server, session_id, timeout=1)
    release.set()

    assert events[-1]["event"] == "turn.cancelled"


def test_second_start_while_running_is_rejected(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel(scripted=[_answer()], gate=gate, abort=abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)

    first = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "one"})
    )
    assert first is not None and first["ok"] is True
    second = server.handle_line(
        _req("t2", "session.turn.start", {"session_id": session_id, "message": "two"})
    )
    assert second is not None and second["ok"] is False
    assert second["error"]["code"] == "TURN_RUNNING"

    gate.set()
    events = _collect_until(server, session_id)
    assert events[-1]["event"] == "turn.completed"


def test_an_engine_that_closes_says_that_nobody_stopped_the_turn(
    server, tmp_path, monkeypatch
) -> None:
    session_id = _create_chat(server, tmp_path)
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel(scripted=[_answer()], gate=gate, abort=abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "slow"})
    )
    assert started is not None and started["ok"] is True
    deadline = time.time() + 10
    while not fake.requests and time.time() < deadline:
        time.sleep(0.02)
    threading.Timer(0.2, abort.set).start()
    server._turns.close()
    [ended] = server._services.ctx.event_repo.list(session_id, types=("turn.cancelled",))
    assert ended.payload["reason"] == "engine_exited"


def test_cancel_reports_requested_then_cancelled(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel(scripted=[_answer()], gate=gate, abort=abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)

    started = server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "slow"})
    )
    assert started is not None and started["ok"] is True
    deadline = time.time() + 10
    while not server.has_active_turns() and time.time() < deadline:
        time.sleep(0.02)
    assert server.has_active_turns()

    def cancel(turn_id: str) -> dict:
        params = {"session_id": session_id, "turn_id": turn_id}
        return server.handle_line(_req(f"cancel-{turn_id}", "session.turn.cancel", params))

    # The one that was going on when it was asked is over: this one is not it.
    late = cancel("turn_before")
    assert late["ok"] is False and late["error"]["code"] == "NO_ACTIVE_TURN"
    assert cancel("")["error"]["code"] == "INVALID_PARAMS"
    assert server.has_active_turns()

    cancelled = cancel(started["result"]["turn_id"])
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancel_requested"

    terminal_started = time.monotonic()
    events = _collect_until(server, session_id)
    abort.set()
    assert time.monotonic() - terminal_started < 1
    assert events[-1]["event"] == "turn.cancelled"
    assert "reason" not in events[-1]["payload"]


def test_cancel_without_turn_is_an_error(server) -> None:
    response = server.handle_line(_req("t1", "session.turn.cancel", {"session_id": "ses_missing"}))
    assert response is not None and response["ok"] is False
    assert response["error"]["code"] == "NO_ACTIVE_TURN"


def test_turn_start_validates_params(server) -> None:
    missing = server.handle_line(_req("t1", "session.turn.start", {"message": "hi"}))
    assert missing is not None and missing["ok"] is False
    assert missing["error"]["code"] == "INVALID_PARAMS"
    unknown = server.handle_line(
        _req("t2", "session.turn.start", {"session_id": "ses_missing", "message": "hi"})
    )
    assert unknown is not None and unknown["ok"] is False
    assert unknown["error"]["code"] == "NOT_FOUND"
    invalid_effort = server.handle_line(
        _req(
            "t3",
            "session.turn.start",
            {"session_id": "ses_missing", "message": "hi", "reasoning_effort": "invalid-effort"},
        )
    )
    assert invalid_effort is not None and invalid_effort["ok"] is False
    assert invalid_effort["error"]["code"] == "INVALID_PARAMS"


# -- approvals --------------------------------------------------------------


def _wait_event(server, session_id, name, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            if evt.get("event") == name and evt.get("payload", {}).get("session_id") == session_id:
                return evt
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {name}")


def test_approval_requested_and_resolved(server) -> None:
    manager = server.turns
    request = ApprovalRequest(
        capability="shell.exec",
        description="run test suite",
        target="pytest",
        risk="medium",
        session_id="ses_x",
    )
    answer: dict = {}
    thread = threading.Thread(
        target=lambda: answer.setdefault("v", manager._answer_approval(request)),
        daemon=True,
    )
    thread.start()
    try:
        requested = _wait_event(server, "ses_x", "approval.requested")["payload"]
        assert requested["tool"] == "shell.exec"
        assert requested["target"] == "pytest"
        assert requested["choices"] == ["deny", "allow_once", "allow_session"]

        unknown = server.handle_line(
            _req("a0", "approval.resolve", {"approval_id": "apr_nope", "decision": "deny"})
        )
        assert unknown is not None and unknown["ok"] is False
        assert unknown["error"]["code"] == "APPROVAL_NOT_FOUND"

        bad = server.handle_line(
            _req(
                "a1",
                "approval.resolve",
                {"approval_id": requested["approval_id"], "decision": "always"},
            )
        )
        assert bad is not None and bad["ok"] is False
        assert bad["error"]["code"] == "INVALID_PARAMS"

        resolved = server.handle_line(
            _req(
                "a2",
                "approval.resolve",
                {"approval_id": requested["approval_id"], "decision": "allow_once"},
            )
        )
        assert resolved is not None and resolved["ok"] is True
        assert resolved["result"]["status"] == "resolved"
    finally:
        thread.join(timeout=10)
    assert answer.get("v") == "y"
    repeated = server.handle_line(
        _req(
            "a3",
            "approval.resolve",
            {"approval_id": requested["approval_id"], "decision": "allow_once"},
        )
    )
    assert repeated is not None and repeated["ok"] is True
    assert repeated["result"]["status"] == "resolved"
    assert manager.drain_events() or True


def test_approval_cancelled_while_waiting(server) -> None:
    manager = server.turns
    request = ApprovalRequest(
        capability="shell.exec",
        description="x",
        session_id="ses_y",
    )
    token = CancellationToken()
    token.cancel()
    with pytest.raises(CancelledError):
        manager._answer_approval(request, token)


def test_pending_approval_expires_cleanly_when_cancelled(server) -> None:
    manager = server.turns
    request = ApprovalRequest(
        capability="shell.exec",
        description="waiting command",
        session_id="ses_cancel",
    )
    token = CancellationToken()
    outcome: dict[str, object] = {}

    def wait_for_answer() -> None:
        try:
            manager._answer_approval(request, token)
        except Exception as exc:  # assertion inspects the worker result
            outcome["error"] = exc

    thread = threading.Thread(target=wait_for_answer, daemon=True)
    thread.start()
    requested = _wait_event(server, "ses_cancel", "approval.requested")["payload"]
    token.cancel()
    expired = _wait_event(server, "ses_cancel", "approval.expired")["payload"]
    thread.join(timeout=5)

    assert isinstance(outcome.get("error"), CancelledError)
    assert expired["approval_id"] == requested["approval_id"]
    assert expired["reason"] == "turn_cancelled"
    repeated = server.handle_line(
        _req(
            "a4",
            "approval.resolve",
            {"approval_id": requested["approval_id"], "decision": "deny"},
        )
    )
    assert repeated is not None and repeated["ok"] is True
    assert repeated["result"]["status"] == "expired"


# -- providers / models ------------------------------------------------------


def test_provider_list_is_redacted(server) -> None:
    response = server.handle_line(_req("p1", "provider.list"))
    assert response is not None and response["ok"] is True
    result = response["result"]
    assert result["active_alias"] == "fake"
    assert len(result["providers"]) == 1
    provider = result["providers"][0]
    assert provider["alias"] == "fake"
    assert provider["has_credential"] is True
    assert "dummy-secret-not-real" not in json.dumps(result)


def test_model_list(server) -> None:
    response = server.handle_line(_req("m1", "model.list"))
    assert response is not None and response["ok"] is True
    models = response["result"]["models"]
    assert len(models) == 1
    assert models[0]["alias"] == "fake-one"
    assert models[0]["provider"] == "fake"
    assert models[0]["active"] is True


# -- stdio with live events ----------------------------------------------------


def test_stdio_flushes_async_events(server, tmp_path, monkeypatch) -> None:
    import io

    session_id = _create_chat(server, tmp_path, tag="e")
    # Created before the stdio loop: its session.created must not race the hello
    # through this test's own pump (run_stdio itself always greets first).
    server.drain_events()
    monkeypatch.setattr(
        agent_runtime, "_caller_for", lambda services, rec: FakeModel(scripted=[_answer()])
    )
    # The client stays connected until the turn is over: closing stdin means
    # it left, and that cancels the turn (see the test below).
    finished = threading.Event()
    stdin = _HeldStdin(
        _req("e1", "session.turn.start", {"session_id": session_id, "message": "hi"}) + "\n",
        finished,
    )
    stdout, stderr = io.StringIO(), io.StringIO()

    def _pump() -> None:
        deadline = time.time() + 30
        while time.time() < deadline:
            for evt in server.drain_events():
                stdout.write(json.dumps(evt) + "\n")
            if '"turn.completed"' in stdout.getvalue() and not server.has_active_turns():
                break
            time.sleep(0.02)
        finished.set()

    code_holder: dict = {}

    def _run() -> None:
        code_holder["code"] = run_stdio(server, stdin=stdin, stdout=stdout, stderr=stderr)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    _pump()
    thread.join(timeout=15)

    assert code_holder.get("code") == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["type"] == "hello"
    by_event = [line.get("event", line.get("id")) for line in lines[1:]]
    assert "turn.started" in by_event
    assert "turn.completed" in by_event
    assert "e1" in by_event
    assert stderr.getvalue() == ""


class _HeldStdin:
    """Stdin of a client that sends `lines` and closes only once `until` is set."""

    def __init__(self, lines: str, until: threading.Event) -> None:
        self._lines = lines.splitlines(keepends=True)
        self._until = until

    def __iter__(self):
        yield from self._lines
        self._until.wait(30)


def test_stdin_closing_mid_turn_cancels_it_and_frees_the_engine(
    server, tmp_path, monkeypatch
) -> None:
    """The desktop quitting mid-turn: the Engine must leave within seconds.

    It used to wait up to 60 s for the turn, so a dev Engine under `uv run`
    kept the home lock after the app closed and the next start failed.
    """
    import io

    session_id = _create_chat(server, tmp_path, tag="eof")
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel(scripted=[_answer()], gate=gate, abort=abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    leave = threading.Event()
    stdin = _HeldStdin(
        _req("s1", "session.turn.start", {"session_id": session_id, "message": "slow"}) + "\n",
        leave,
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    code_holder: dict = {}

    def _run() -> None:
        code_holder["code"] = run_stdio(server, stdin=stdin, stdout=stdout, stderr=stderr)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not fake.requests and time.time() < deadline:
        time.sleep(0.02)
    assert fake.requests, "the turn never reached the model"

    left_at = time.monotonic()
    leave.set()
    thread.join(timeout=10)
    abort.set()

    assert not thread.is_alive()
    assert code_holder.get("code") == 0
    assert time.monotonic() - left_at < 3
    assert not server.has_active_turns()
    events = [json.loads(line).get("event") for line in stdout.getvalue().splitlines()]
    assert "turn.cancelled" in events


def test_durable_operation_replay_and_restart(server, services, tmp_path, monkeypatch):
    fake = FakeModel([ModelResponse(content="done", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_a, **_kw: fake)
    session_id = _create_chat(server, tmp_path, tag="durable")
    params = {"operation_id": "durable-test", "session_id": session_id, "message": "hello"}
    first = server.handle_line(_req("op1", "operation.start", params))
    assert first["ok"], first
    second = server.handle_line(_req("op2", "operation.start", params))
    assert second["result"]["turn_id"] == first["result"]["turn_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = server._turns.operations.get("durable-test")
        if result["state"] == "completed":
            break
        time.sleep(0.02)
    assert result["state"] == "completed", result
    assert len(fake.requests) == 1
    conflict = server.handle_line(_req("op3", "operation.start", {**params, "message": "changed"}))
    assert not conflict["ok"]
    from rinari.engine_protocol.operations import OperationStore

    restarted = OperationStore(services.ctx.layout.root)
    assert restarted.get("durable-test")["state"] == "completed"
    restarted.claim("crash-test", session_id, "private message", None, "never-started")
    after_crash = OperationStore(services.ctx.layout.root)
    assert after_crash.get("crash-test")["state"] == "uncertain"
    replay, claimed = after_crash.claim("crash-test", session_id, "private message", None, "new")
    assert not claimed and replay["turn_id"] == "never-started"
    assert b"private message" not in after_crash.path.read_bytes()


def test_operation_memory_origin_is_explicit_and_validated(server, tmp_path, monkeypatch):
    session_id = _create_chat(server, tmp_path, tag="origin")
    calls = []

    def capture(*args, **kwargs):
        calls.append((args, kwargs))
        return {"operation_id": args[0], "state": "running"}

    monkeypatch.setattr(server._turns, "start_operation", capture)
    started = server.handle_line(
        _req(
            "origin-start",
            "operation.start",
            {
                "operation_id": "origin-test",
                "session_id": session_id,
                "message": "hello",
                "channel": {"binding_id": "owner", "capabilities": ["channel.reply"]},
                "memory_origin": "interactive",
            },
        )
    )
    assert started["ok"], started
    assert calls[-1][1]["memory_origin"] == "interactive"

    defaulted = server.handle_line(
        _req(
            "origin-default",
            "operation.start",
            {
                "operation_id": "origin-default",
                "session_id": session_id,
                "message": "scheduled",
                "channel": {"binding_id": "owner", "capabilities": ["channel.reply"]},
            },
        )
    )
    assert defaulted["ok"], defaulted
    assert calls[-1][1]["memory_origin"] == "automation"

    rejected = server.handle_line(
        _req(
            "origin-invalid",
            "operation.start",
            {
                "operation_id": "origin-invalid",
                "session_id": session_id,
                "message": "hello",
                "memory_origin": "owner",
            },
        )
    )
    assert not rejected["ok"]


def test_operation_origin_fingerprint_and_legacy_replay(tmp_path):
    import hashlib
    import json
    import sqlite3

    from rinari.engine_protocol.errors import EngineProtocolError
    from rinari.engine_protocol.operations import OperationStore

    store = OperationStore(tmp_path)
    first, claimed = store.claim(
        "origin-persisted",
        "session",
        "hello",
        None,
        "turn-1",
        memory_origin="interactive",
    )
    assert claimed and first["memory_origin"] == "interactive"
    replay, claimed = store.claim(
        "origin-persisted",
        "session",
        "hello",
        None,
        "turn-2",
        memory_origin="interactive",
    )
    assert not claimed and replay["turn_id"] == "turn-1"
    with pytest.raises(EngineProtocolError, match="identity conflict"):
        store.claim(
            "origin-persisted",
            "session",
            "hello",
            None,
            "turn-3",
            memory_origin="automation",
        )

    _legacy, claimed = store.claim(
        "origin-legacy",
        "session",
        "hello",
        None,
        "legacy-turn",
        memory_origin="automation",
    )
    assert claimed
    legacy_fingerprint = hashlib.sha256(
        json.dumps(["session", "hello", None], ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    with sqlite3.connect(store.path) as db:
        db.execute(
            "UPDATE operations SET fingerprint=?, memory_origin=NULL WHERE operation_id=?",
            (legacy_fingerprint, "origin-legacy"),
        )
    legacy_replay, claimed = store.claim(
        "origin-legacy",
        "session",
        "hello",
        None,
        "new-turn",
        memory_origin="owner_channel",
    )
    assert not claimed
    assert legacy_replay["turn_id"] == "legacy-turn"
    assert legacy_replay["memory_origin"] is None


def test_owner_memory_tool_receives_persisted_source_before_loop(
    server, services, tmp_path, monkeypatch
):
    from rinari.models.types import ToolCall

    session_id = _create_chat(server, tmp_path, tag="memory-source")
    fake = FakeModel(
        scripted=[
            ModelResponse(
                content="Voy a ello.",
                tool_calls=(
                    ToolCall(
                        id="remember",
                        name="memory.remember",
                        arguments={
                            "scope": "user",
                            "topic": "idioma",
                            "text": "Prefiero usar español",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: fake)
    started = server.handle_line(
        _req(
            "memory-source-start",
            "session.turn.start",
            {"session_id": session_id, "message": "Prefiero usar español"},
        )
    )
    assert started["ok"], started
    events = _collect_until(server, session_id)
    assert events[-1]["event"] == "turn.completed", events
    records = services.memory.list_user()
    assert [row["text"] for row in records] == ["Prefiero usar español"]
    messages = services.ctx.message_repo.list(session_id)
    owner = [row for row in messages if (row.origin or {}).get("kind") != "harness"]
    assert [row.role for row in owner].count("user") == 1


def test_owner_turn_keeps_a_memory_in_the_models_own_words(server, services, tmp_path, monkeypatch):
    # «Guarda en memoria: …» or any other wording: the model distils what to
    # keep, and the record points at the owner message. Before, the text had
    # to equal the whole message and match a fixed grammar, and the refusal
    # said APPROVAL_REQUIRED, so the model retried until the loop detector
    # stopped the turn.
    from rinari.models.types import ToolCall

    session_id = _create_chat(server, tmp_path, tag="memory-own-words")
    fake = FakeModel(
        scripted=[
            ModelResponse(
                content="Voy a ello.",
                tool_calls=(
                    ToolCall(
                        id="remember",
                        name="memory.remember",
                        arguments={
                            "scope": "user",
                            "kind": "fact",
                            "topic": "homebox",
                            "text": "El bot de Discord de homebox es el stack Docker Together.",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: fake)
    message = "Guarda en memoria: el bot de discord de homebox es Together"
    started = server.handle_line(
        _req(
            "memory-own-start", "session.turn.start", {"session_id": session_id, "message": message}
        )
    )
    assert started["ok"], started
    events = _collect_until(server, session_id)
    assert events[-1]["event"] == "turn.completed", events
    completed = [
        e
        for e in events
        if e["event"] == "tool.completed" and e["payload"].get("tool") == "memory.remember"
    ]
    assert completed and completed[0]["payload"]["ok"] is True, events
    records = services.memory.list_user()
    assert [row["text"] for row in records] == [
        "El bot de Discord de homebox es el stack Docker Together."
    ]
    owner = [row for row in services.ctx.message_repo.list(session_id) if row.role == "user"]
    assert records[0]["provenance"] == f"session:{session_id}/message:{owner[0].id}"


def test_owner_source_preserves_attachment_metadata(server, services, tmp_path, monkeypatch):
    note = tmp_path / "reference.txt"
    note.write_text("synthetic attachment", encoding="utf-8")
    session_id = _create_chat(server, tmp_path, tag="memory-attachment")
    fake = FakeModel([_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: fake)
    started = server.handle_line(
        _req(
            "memory-attachment-start",
            "session.turn.start",
            {
                "session_id": session_id,
                "message": "Recuerda que prefiero español",
                "attachments": [
                    {"id": "reference", "path": str(note), "name": note.name, "source": "workspace"}
                ],
            },
        )
    )
    assert started["ok"], started
    assert _collect_until(server, session_id)[-1]["event"] == "turn.completed"
    user = next(row for row in services.ctx.message_repo.list(session_id) if row.role == "user")
    assert user.attachments and user.attachments[0]["name"] == "reference.txt"


def test_cancelled_owner_turn_clears_source_and_does_not_duplicate_user(services, tmp_path):
    record = services.sessions.new(tmp_path, title="cancel source", forced_chat=True)
    session = agent_runtime.build_agent_session(
        services,
        record,
        interactive=False,
        user_home=tmp_path / "home",
        model_caller=FakeModel([_answer()]),
    )
    session.token.cancel()
    try:
        result = agent_runtime.run_turn(
            session,
            "Prefiero respuestas breves",
            turn_id="cancel-source",
            memory_origin="interactive",
        )
        assert result.kind == "cancelled"
        assert session.context.tool_ctx.memory_source is None
        users = [
            row
            for row in services.ctx.message_repo.list(record.id)
            if row.role == "user" and (row.origin or {}).get("kind") != "harness"
        ]
        assert len(users) == 1
    finally:
        session.end()


def test_operation_cancellation_is_persisted(server, tmp_path, monkeypatch):
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel([], gate, abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_a, **_kw: fake)
    session_id = _create_chat(server, tmp_path, tag="op-cancel")
    started = server.handle_line(
        _req(
            "oc1",
            "operation.start",
            {"operation_id": "cancel-operation", "session_id": session_id, "message": "hello"},
        )
    )
    assert started["ok"]
    try:
        deadline = time.monotonic() + 5
        while not fake.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert fake.requests
        result = server.handle_line(
            _req("oc2", "operation.cancel", {"operation_id": "cancel-operation"})
        )
        assert result["result"]["state"] == "cancelling"
        abort.set()
        while time.monotonic() < deadline:
            operation = server._turns.operations.get("cancel-operation")
            if operation["state"] == "cancelled":
                break
            time.sleep(0.01)
        assert operation["state"] == "cancelled"
    finally:
        abort.set()


def test_remote_operation_exposes_only_bound_ssh(server, services, tmp_path, monkeypatch):
    import base64

    from rinari.application.ssh_targets import TargetStore

    key = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"x" * 32).decode()
    target = TargetStore(services.ctx.layout.root).add(
        {
            "id": "remote",
            "name": "Remote",
            "host": "192.0.2.10",
            "port": 22,
            "username": "test",
            "identity": "fixture",
            "host_key": "ssh-ed25519 " + key,
        }
    )
    session_id = _create_chat(server, tmp_path, tag="remote")
    fake = FakeModel([ModelResponse(content="done", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_a, **_kw: fake)
    session = agent_runtime.build_agent_session(
        services,
        services.sessions.show(session_id),
        interactive=False,
        user_home=tmp_path / "home",
        remote_target=target,
    )
    try:
        assert session.loop.tool_registry.names() == ["ssh.inspect"]
        schema = session.loop.tool_registry.get("ssh.inspect").input_schema
        assert schema["properties"]["target_id"]["enum"] == ["remote"]
    finally:
        session.end()
    params = {
        "operation_id": "remote-id",
        "session_id": session_id,
        "message": "inspect",
        "target_id": "remote",
        "target_revision": "wrong",
    }
    result = server.handle_line(_req("remote-wrong", "operation.start", params))
    assert not result["ok"]
    assert server._turns.operations.get("remote-id") is None
    channel_session = agent_runtime.build_agent_session(
        services,
        services.sessions.show(session_id),
        interactive=False,
        user_home=tmp_path / "home",
        remote_target=target,
        channel_host=lambda *_: None,
    )
    try:
        names = set(channel_session.loop.tool_registry.names())
        assert {"ssh.inspect", "artifact.import", "channel.send_attachment"} <= names
        assert not {"shell.exec", "fs.read", "fs.write", "process.start"} & names
    finally:
        channel_session.end()


@pytest.mark.parametrize("cancel", [False, True])
def test_child_approval_routes_to_parent_turn_without_threadlocals(server, tmp_path, cancel):
    from types import SimpleNamespace

    session_id = _create_chat(server, tmp_path, tag="child-approval")
    token = CancellationToken()
    turn = turns_module._ActiveTurn(
        "parent-turn", session_id, SimpleNamespace(token=token), threading.Event()
    )
    server.turns._turns[turn.turn_id] = turn
    child_token = CancellationToken()
    request = ApprovalRequest(
        "shell.exec", "[explore · a] inspect SSH", session_id=session_id, cancellation=child_token
    )
    answers = []

    def ask():
        try:
            answers.append(server.turns._answer_approval(request))
        except CancelledError:
            answers.append("cancelled")

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    try:
        payload = _wait_event(server, session_id, "approval.requested")["payload"]
        assert payload["turn_id"] == turn.turn_id
        assert "explore" in payload["description"]
        if cancel:
            child_token.cancel()
        else:
            response = server.handle_line(
                _req(
                    "approve-child",
                    "approval.resolve",
                    {"approval_id": payload["approval_id"], "decision": "allow_once"},
                )
            )
            assert response["ok"]
        worker.join(timeout=5)
        assert answers == ["cancelled" if cancel else "y"]
    finally:
        child_token.cancel()
        worker.join(timeout=5)
        turn.done.set()


def test_browser_view_observes_owned_page_without_launching(server, tmp_path):
    class Browser:
        connected = True
        profile_dir = "browser-instance"
        closed = False

        def status(self):
            return {"state": "connected"}

        def targets(self):
            return [{"target_id": "target", "url": "http://127.0.0.1:8123/", "title": "Game"}]

        def call(self, target, method, params, **kwargs):
            assert target == "target" and method == "Page.captureScreenshot"
            return {"data": "/9j/"}

        def close(self):
            self.closed = True

    session_id = _create_chat(server, tmp_path, tag="browser-view")
    browser = Browser()
    server.turns._desktop_browsers[session_id] = browser
    response = server.handle_line(_req("view", "browser.view.get", {"session_id": session_id}))
    assert response["ok"]
    assert response["result"]["image"] == "data:image/jpeg;base64,/9j/"
    assert response["result"]["url"] == "http://127.0.0.1:8123/"
    server.turns.close_browser(session_id)
    assert browser.closed
    response = server.handle_line(
        _req("view-closed", "browser.view.get", {"session_id": session_id})
    )
    assert response["result"]["state"] == "disconnected"


def test_background_server_remains_visible_after_turn_and_stop_frees_port(
    server, tmp_path, monkeypatch
):
    import socket
    import sys

    from rinari.tools.native.process import ProcessRegistry

    session_id = _create_chat(server, tmp_path, tag="background-server")
    registry = ProcessRegistry()
    server.turns._desktop_processes[session_id] = registry
    handle_id = registry.start(
        [
            sys.executable,
            "-u",
            "-c",
            "from http.server import HTTPServer,SimpleHTTPRequestHandler; "
            "s=HTTPServer(('127.0.0.1',0),SimpleHTTPRequestHandler); "
            "print(s.server_port,flush=True); s.serve_forever()",
        ],
        cwd=str(tmp_path),
    )
    handle = registry.get(handle_id)
    params = {"session_id": session_id, "id": f"process:{handle_id}"}
    try:
        deadline = time.monotonic() + 5
        while not handle.stdout.text().strip() and time.monotonic() < deadline:
            time.sleep(0.01)
        port = int(handle.stdout.text().strip())
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        fake = FakeModel([_answer()])
        monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
        assert server.handle_line(
            _req(
                "background-turn",
                "session.turn.start",
                {
                    "session_id": session_id,
                    "message": "Hello",
                },
            )
        )["ok"]
        _collect_until(server, session_id)
        assert server.turns._desktop_processes[session_id] is registry
        output = server.handle_line(_req("background-read", "workspace.process.read", params))
        assert output["ok"] and str(port) in output["result"]["stdout"]
        stopped = server.handle_line(_req("background-stop", "workspace.process.stop", params))
        assert stopped["ok"] and not stopped["result"]["running"]
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.3)
    finally:
        if handle.process.poll() is None:
            registry.kill(handle)
        registry.wait(handle, 3)


@pytest.mark.skipif(
    __import__("os").environ.get("RINARI_TEST_REAL_BROWSER") != "1", reason="opt-in real browser"
)
def test_desktop_observes_real_browser_and_retains_it_across_turns(server, tmp_path, monkeypatch):
    import base64

    from rinari.browser.manager import BrowserManager

    session_id = _create_chat(server, tmp_path, tag="real-browser-view")
    browser = BrowserManager(session_id=session_id, home_root=tmp_path)
    server.turns._desktop_browsers[session_id] = browser
    try:
        browser.launch()
        target = browser.new_page()["target_id"]
        browser.evaluate(
            target,
            (
                "document.body.innerHTML='<h1>Rinari browser view</h1><p id=count>0</p>'; "
                "window.hits=0; addEventListener('keydown',()=>{document.querySelector('#count')"
                ".textContent=++window.hits});"
            ),
        )
        first = server.handle_line(
            _req("real-view-1", "browser.view.get", {"session_id": session_id, "target_id": target})
        )
        assert first["ok"] and first["result"]["image"].startswith("data:image/jpeg;base64,")
        assert base64.b64decode(first["result"]["image"].split(",", 1)[1]).startswith(b"\xff\xd8")
        browser.call(
            target,
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "key": " ", "code": "Space", "windowsVirtualKeyCode": 32},
        )
        assert browser.evaluate(target, "window.hits")["value"] == 1
        second = server.handle_line(
            _req("real-view-2", "browser.view.get", {"session_id": session_id, "target_id": target})
        )
        assert first["result"]["image"] != second["result"]["image"]
        fake = FakeModel([_answer(), _answer()])
        monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
        for index in range(2):
            started = server.handle_line(
                _req(
                    f"retain-{index}",
                    "session.turn.start",
                    {"session_id": session_id, "message": "Hello"},
                )
            )
            assert started["ok"]
            _collect_until(server, session_id)
            assert browser.connected
            assert server.turns._desktop_browsers[session_id] is browser
        browser.evaluate(target, "window.hits")
    finally:
        server.turns.close_browser(session_id)
    assert not browser.connected


def test_failed_turn_preserves_tool_exchange_and_restores_without_replay(
    server, services, tmp_path, monkeypatch
):
    from rinari.models.types import ToolCall
    from rinari.shared.errors import NetworkError

    sid = _create_chat(server, tmp_path, "durable")
    services.sessions.set_permission(sid, "full-access")

    class FailAfterTool(FakeModel):
        def invoke(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                return ModelResponse(
                    content="Consulto",
                    tool_calls=(ToolCall("durable-list", "fs.list", {"path": str(tmp_path)}),),
                )
            # The tool exchange must already be durable BEFORE the failing request.
            rows = services.ctx.message_repo.list(sid)
            assert any(r.role == "tool" and r.tool_call_id == "durable-list" for r in rows)
            raise NetworkError(
                "synthetic disconnect",
                details={"partial_text": "avance parcial", "phase": "between_chunks"},
            )

    model = FailAfterTool([])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    assert server.handle_line(
        _req("durable-start", "session.turn.start", {"session_id": sid, "message": "lista"})
    )["ok"]
    events = _collect_until(server, sid)
    failure = next(e for e in events if e["event"] == "turn.failed")
    assert failure["payload"]["error"]["details"]["history_preserved"] is True
    rows = services.ctx.message_repo.list(sid)
    assert sum(r.role == "tool" for r in rows) == 1
    assert any("avance parcial" in (r.content or "") for r in rows)
    before = [r.id for r in rows]
    restored = agent_runtime._restore_history(services, services.sessions.show(sid))
    assert sum(m.tool_call_id == "durable-list" for m in restored) == 1
    assert [r.id for r in services.ctx.message_repo.list(sid)] == before
    continuation = FakeModel([_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: continuation)
    assert server.handle_line(
        _req("durable-continue", "session.turn.start", {"session_id": sid, "message": "continua"})
    )["ok"]
    next_events = _collect_until(server, sid)
    assert any(e["event"] == "turn.completed" for e in next_events)
    assert not any(e["event"] == "tool.requested" for e in next_events)
    assert any(m.tool_call_id == "durable-list" for m in continuation.requests[0].messages)
    assert sum(r.role == "tool" for r in services.ctx.message_repo.list(sid)) == 1


def test_cancelled_stream_keeps_partial_text_durable(server, services, tmp_path, monkeypatch):
    ready = threading.Event()

    class PartialStream(FakeStreamModel):
        def invoke_stream(self, request, on_delta):
            on_delta("retained partial")
            ready.set()
            time.sleep(0.2)
            request.cancellation.throw_if_cancelled()
            return _answer()

    model = PartialStream([])
    sid = _create_chat(server, tmp_path, "partial-cancel")
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    assert server.handle_line(
        _req("pc-start", "session.turn.start", {"session_id": sid, "message": "test"})
    )["ok"]
    assert ready.wait(5)
    assert server.handle_line(_req("pc-cancel", "session.turn.cancel", {"session_id": sid}))["ok"]
    assert any(e["event"] == "turn.cancelled" for e in _collect_until(server, sid))
    rows = services.ctx.message_repo.list(sid)
    assert sum("retained partial" in (r.content or "") for r in rows) == 1


def test_starting_a_turn_refreshes_session_recency(server, tmp_path, monkeypatch) -> None:
    """Sending a message is the activity a recency order is meant to show.

    Nothing on this path refreshed it, so a conversation stayed where it was
    however much was said in it, while merely opening one jumped it to the
    top. Both halves of that are wrong; this is the half that must bump.
    """
    session_id = _create_chat(server, tmp_path, tag="recency")
    before = server.handle_line(_req("recency-s1", "session.get", {"ref": session_id}))
    assert before is not None and before["ok"] is True
    was = before["result"]["session"]["last_active_at"]

    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    started = server.handle_line(
        _req(
            "recency-t",
            "session.turn.start",
            {"session_id": session_id, "message": "hola"},
        )
    )
    assert started is not None and started["ok"] is True
    _collect_until(server, session_id)

    after = server.handle_line(_req("recency-s2", "session.get", {"ref": session_id}))
    assert after is not None and after["ok"] is True
    assert after["result"]["session"]["last_active_at"] > was


# -- steering (session.turn.steer) ---------------------------------------------


class GatedModel(FakeModel):
    """First call waits until the test has sent its steering message."""

    def __init__(self, scripted, gate: threading.Event) -> None:
        super().__init__(scripted)
        self.gate = gate
        self.entered = threading.Event()

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if len(self.requests) == 1:
            self.entered.set()
            assert self.gate.wait(10)
        return self.scripted.pop(0)


def _steer(server, session_id, message, tag="steer"):
    response = server.handle_line(
        _req(tag, "session.turn.steer", {"session_id": session_id, "message": message})
    )
    assert response is not None
    return response


def test_steering_is_read_after_the_current_tool_round(
    server, services, tmp_path, monkeypatch
) -> None:
    from rinari.models.types import ToolCall

    sid = _create_chat(server, tmp_path, "steer-tool")
    services.sessions.set_permission(sid, "full-access")
    gate = threading.Event()
    fake = GatedModel(
        [
            ModelResponse(
                content="Miro la carpeta",
                tool_calls=(ToolCall("steer-list", "fs.list", {"path": str(tmp_path)}),),
            ),
            _answer(),
        ],
        gate,
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("steer-t", "session.turn.start", {"session_id": sid, "message": "revisa"})
    )["ok"]
    assert fake.entered.wait(10)
    steered = _steer(server, sid, "solo los .py, por favor")
    assert steered["ok"] is True
    assert steered["result"]["delivery"] == "steer"
    gate.set()
    events = _collect_until(server, sid)

    assert events[-1]["event"] == "turn.completed"
    second = fake.requests[1].messages
    tool_at = next(i for i, m in enumerate(second) if m.tool_call_id == "steer-list")
    steer_at = next(i for i, m in enumerate(second) if "solo los .py" in (m.content or ""))
    assert steer_at == tool_at + 1
    assert second[steer_at].role == "user"
    assert second[steer_at].content.startswith("[The user sent this while you were working.")
    applied = [e for e in events if e["event"] == "steer.applied"]
    assert [e["payload"]["content"] for e in applied] == ["solo los .py, por favor"]
    assert applied[0]["payload"]["steer_id"] == steered["result"]["steer_id"]
    history = server.handle_line(_req("steer-h", "session.history", {"ref": sid}))["result"]
    users = [
        m
        for m in history["messages"]
        if m["role"] == "user"
        and (m.get("origin") or {}).get("source") not in ("turn-state", "clock")
    ]
    assert [m["content"] for m in users] == ["revisa", "solo los .py, por favor"]
    assert users[1]["origin"]["steer_id"] == steered["result"]["steer_id"]
    # A reload finds it where it was read.
    timeline = server.handle_line(_req("steer-tl", "session.timeline", {"ref": sid}))["result"]
    items = timeline["turns"][-1]["items"]
    replayed = [item for item in items if item["event"] == "steer.applied"]
    assert [item["content"] for item in replayed] == ["solo los .py, por favor"]


def test_steering_during_an_answer_keeps_the_turn_going(server, tmp_path, monkeypatch) -> None:
    sid = _create_chat(server, tmp_path, "steer-answer")
    gate = threading.Event()
    fake = GatedModel(
        [
            ModelResponse(content="Primera versión", stop_reason=StopReason.END_TURN),
            ModelResponse(content="Versión corta", stop_reason=StopReason.END_TURN),
        ],
        gate,
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("sa-t", "session.turn.start", {"session_id": sid, "message": "escribe"})
    )["ok"]
    assert fake.entered.wait(10)
    assert _steer(server, sid, "más corto")["result"]["delivery"] == "steer"
    gate.set()
    events = _collect_until(server, sid)

    assert len(fake.requests) == 2
    assert [m.role for m in _conversation(fake.requests[1].messages)[-2:]] == ["assistant", "user"]
    completed = [e for e in events if e["event"] == "model.content.completed"]
    assert [e["payload"]["output_kind"] for e in completed] == ["progress", "final"]
    assert [e["event"] for e in events].count("turn.completed") == 1
    assert events[-1]["payload"]["content"] == "Versión corta"


def test_steering_without_a_running_turn_starts_one(server, tmp_path, monkeypatch) -> None:
    sid = _create_chat(server, tmp_path, "steer-idle")
    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    steered = _steer(server, sid, "hola")
    assert steered["ok"] is True
    assert steered["result"]["delivery"] == "queued"
    events = _collect_until(server, sid)
    assert events[-1]["event"] == "turn.completed"
    assert _conversation(fake.requests[0].messages)[-1].content == "hola"


def test_unread_steering_goes_back_when_the_turn_is_stopped(server, tmp_path, monkeypatch) -> None:
    sid = _create_chat(server, tmp_path, "steer-stop")
    gate, abort = threading.Event(), threading.Event()
    fake = FakeBlockingModel(scripted=[_answer()], gate=gate, abort=abort)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("ss-t", "session.turn.start", {"session_id": sid, "message": "lento"})
    )["ok"]
    deadline = time.time() + 10
    while not fake.requests and time.time() < deadline:
        time.sleep(0.02)
    assert _steer(server, sid, "y además esto")["result"]["delivery"] == "steer"
    assert server.handle_line(_req("ss-c", "session.turn.cancel", {"session_id": sid}))["ok"]
    seen: list = []
    deadline = time.time() + 10
    while time.time() < deadline and not any(e["event"] == "steer.returned" for e in seen):
        seen += [e for e in server.drain_events() if e["payload"].get("session_id") == sid]
        time.sleep(0.02)
    abort.set()
    assert "turn.cancelled" in [e["event"] for e in seen]
    returned = next(e for e in seen if e["event"] == "steer.returned")
    assert returned["payload"]["messages"] == ["y además esto"]
    assert returned["payload"]["reason"] == "cancelled"
    time.sleep(0.2)
    assert not server.has_active_turns()
    assert (
        server.handle_line(_req("ss-q", "session.queue.list", {"session_id": sid}))["result"][
            "pending"
        ]
        == 0
    )


def test_steering_validates_the_message(server, tmp_path) -> None:
    sid = _create_chat(server, tmp_path, "steer-bad")
    assert _steer(server, sid, "   ")["error"]["code"] == "INVALID_PARAMS"
    missing = server.handle_line(_req("sb", "session.turn.steer", {"session_id": sid}))
    assert missing is not None and missing["error"]["code"] == "INVALID_PARAMS"


def test_steering_that_arrives_while_the_turn_finishes_is_the_next_turn(server, tmp_path) -> None:
    from rinari.models.types import ChatMessage

    sid = _create_chat(server, tmp_path, "steer-late")
    turn = turns_module._ActiveTurn(
        turn_id="turn_late", session_id=sid, session=None, done=threading.Event()
    )
    turn.terminal_event = "turn.completed"
    late = [
        ChatMessage(role="user", content="x", display_content="una cosa"),
        ChatMessage(role="user", content="y", display_content="y otra"),
    ]
    server.turns._settle_steering(turn, late)
    queued = server.handle_line(_req("sl", "session.queue.list", {"session_id": sid}))
    assert queued["result"]["queue"] == ["una cosa\n\ny otra"]


def test_compact_and_continue_runs_the_message_in_the_same_turn(
    server, tmp_path, monkeypatch
) -> None:
    """Card 01: after a failed compaction the owner compacted and typed "Continua"."""
    session_id = _create_chat(server, tmp_path)
    model = FakeModel(scripted=[_answer(), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    assert _collect_until(server, session_id)[-1]["event"] == "turn.completed"

    bad = server.handle_line(
        _req("c0", "context.compact", {"session_id": session_id, "continue_with": " "})
    )
    assert bad["ok"] is False and bad["error"]["code"] == "INVALID_PARAMS"

    started = server.handle_line(
        _req("c1", "context.compact", {"session_id": session_id, "continue_with": "Continúa"})
    )
    assert started["ok"] is True
    events = _collect_until(server, session_id)
    assert events[0]["event"] == "turn.started"
    assert events[0]["payload"]["message"] == "Continúa"
    assert any(e["event"] == "governor.compact" for e in events)
    completed = events[-1]
    assert completed["event"] == "turn.completed"
    assert completed["payload"]["kind"] == "answer"
    assert _conversation(model.requests[-1].messages)[-1].content == "Continúa"


def test_plain_compaction_does_not_continue(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path)
    model = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    server.handle_line(
        _req("t1", "session.turn.start", {"session_id": session_id, "message": "hi"})
    )
    _collect_until(server, session_id)
    server.handle_line(_req("c1", "context.compact", {"session_id": session_id}))
    completed = _collect_until(server, session_id)[-1]
    assert completed["payload"]["kind"] == "compaction"
    assert len(model.requests) == 1


def test_model_changed_notice_follows_the_models_that_wrote(
    server, services, tmp_path, monkeypatch
):
    """A writes, B fails without writing, C writes: one notice "A → C", after C's first text."""
    two = services.models.add("fake", "fake-model-2", "fake-two").id
    three = services.models.add("fake", "fake-model-3", "fake-three").id
    session_id = _create_chat(server, tmp_path, tag="mc")
    services.sessions.rename(session_id, "Cambio de modelo")

    class Failing(FakeModel):
        def invoke(self, request):
            raise RuntimeError("provider down")

    callers = {
        "fake-model-1": FakeModel(scripted=[_answer(), _answer()]),
        "fake-model-2": Failing(scripted=[]),
        "fake-model-3": FakeModel(scripted=[_answer(), _answer()]),
    }
    monkeypatch.setattr(
        agent_runtime,
        "_caller_for",
        lambda services, rec: callers[services.ctx.model_repo.get(rec.model_id).provider_model_id],
    )

    def turn(tag, model_alias):
        if model_alias is not None:
            response = server.handle_line(
                _req(f"{tag}-m", "session.model.set", {"ref": session_id, "model": model_alias})
            )
            assert response is not None and response["ok"] is True, response
        started = server.handle_line(
            _req(tag, "session.turn.start", {"session_id": session_id, "message": "hola"})
        )
        assert started is not None and started["ok"] is True, started
        return _collect_until(server, session_id)

    first = turn("mc1", None)
    assert not [e for e in first if e["event"] == "model.changed"]
    failed = turn("mc2", two)
    assert failed[-1]["event"] == "turn.failed"
    assert not [e for e in failed if e["event"] == "model.changed"]
    written = turn("mc3", three)
    names = [e["event"] for e in written]
    notices = [e["payload"] for e in written if e["event"] == "model.changed"]
    assert len(notices) == 1
    notice = notices[0]
    assert notice["previous"]["alias"] == "fake-one"
    assert notice["next"]["alias"] == "fake-three"
    assert notice["next"]["provider_alias"] == "fake"
    assert names.index("model.changed") == names.index("model.content.completed") + 1
    completed = next(e["payload"] for e in written if e["event"] == "model.content.completed")
    assert notice["after_model_call_id"] == completed["model_call_id"]
    # Persisted with the turn, so a reload rebuilds it in place.
    stored = [e for e in services.ctx.event_repo.list(session_id) if e.type == "model.changed"]
    assert len(stored) == 1 and stored[0].turn_id == notice["turn_id"]
    again = turn("mc4", None)
    assert not [e for e in again if e["event"] == "model.changed"]


def test_command_secret_runs_for_real_but_is_hidden_from_the_model_storage_and_ui(
    server, services, tmp_path, monkeypatch
):
    from rinari.models.types import ToolCall

    secret = "FakePass91x"
    sid = _create_chat(server, tmp_path, "secret")
    services.sessions.set_permission(sid, "full-access")
    command = f"echo PASSWORD={secret}"
    first = FakeModel(
        [
            ModelResponse(
                content="Connecting the share.",
                tool_calls=(ToolCall("secret-call", "shell.exec", {"command": command}),),
                # A provider block echoing the call: signed blocks are never
                # edited, so this one must be left out of storage.
                continuation={
                    "protocol": "anthropic",
                    "blocks": [
                        {"type": "thinking", "thinking": "run it", "signature": "sig"},
                        {
                            "type": "tool_use",
                            "id": "secret-call",
                            "name": "shell.exec",
                            "input": {"command": command},
                        },
                    ],
                },
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: first)
    assert server.handle_line(
        _req("secret-start", "session.turn.start", {"session_id": sid, "message": "conecta"})
    )["ok"]
    events = _collect_until(server, sid)
    assert any(e["event"] == "turn.completed" for e in events)

    # The command ran with the real value; what it printed reaches the model
    # already hidden, as it is stored: the provider never receives it and the
    # next turn sends the same text (prompt cache).
    observation = next(m for m in first.requests[-1].messages if m.role == "tool")
    assert secret not in observation.content and "PASSWORD=[REDACTED]" in observation.content
    # The desktop never received it.
    assert secret not in json.dumps(events)
    requested = next(e for e in events if e["event"] == "tool.requested")
    assert "[REDACTED]" in requested["payload"]["arguments"]
    # Nor did the database: messages, tool calls or events.
    rows = services.ctx.message_repo.list(sid)
    stored = json.dumps(
        [[r.content, r.tool_calls, r.continuation] for r in rows if r.role != "user"]
    )
    assert secret not in stored and "PASSWORD=[REDACTED]" in stored
    assert all(r.continuation is None for r in rows if r.tool_calls)
    assert secret not in json.dumps([e.payload for e in services.ctx.event_repo.list(sid)])

    # The next turn replays the stored form: the model does not see it again.
    second = FakeModel([_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: second)
    assert server.handle_line(
        _req("secret-next", "session.turn.start", {"session_id": sid, "message": "sigue"})
    )["ok"]
    _collect_until(server, sid)
    replayed = second.requests[0].messages
    assert secret not in json.dumps(
        [[m.content, [c.arguments for c in m.tool_calls]] for m in replayed]
    )
    call = next(m for m in replayed if m.tool_calls)
    assert call.tool_calls[0].arguments == {"command": "echo PASSWORD=[REDACTED]"}


def _conversation(messages):
    """The request without the harness's state notes: the per-call one of old,
    the one the conversation keeps since F42 (they always name the language)
    and the turn's local time."""
    return [
        m
        for m in messages
        if not m.is_turn_context and (m.origin or {}).get("source") not in ("turn-state", "clock")
    ]


# -- «Enviar ahora» (plan 0.4.0 #31) ---------------------------------------------------


class _SlowWriter(FakeModel):
    """Writes slowly until interrupted; the next call answers the owner."""

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=True, tool_calls=True, structured_output=True)

    def invoke_stream(self, request, on_delta):
        self.requests.append(request)
        if len(self.requests) == 1:
            for _ in range(400):
                on_delta("palabra ")
                time.sleep(0.02)
            return ModelResponse(content="nunca debía terminar", stop_reason=StopReason.END_TURN)
        return ModelResponse(content="De acuerdo, cambio de plan.", stop_reason=StopReason.END_TURN)


def test_send_now_cuts_the_answer_being_written_and_the_turn_reads_it(
    server, tmp_path, monkeypatch
) -> None:
    session_id = _create_chat(server, tmp_path, tag="now")
    model = _SlowWriter(scripted=[])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    assert server.handle_line(
        _req("n1", "session.turn.start", {"session_id": session_id, "message": "escribe largo"})
    )["ok"]
    deadline = time.time() + 10
    while not model.requests and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.3)
    sent = server.handle_line(
        _req(
            "n2", "session.turn.steer_now", {"session_id": session_id, "message": "para, otra cosa"}
        )
    )
    assert sent["ok"], sent
    assert sent["result"]["delivery"] == "steer"
    assert "answer" in sent["result"]["interrupted"]
    events = _collect_until(server, session_id)
    assert events[-1]["event"] == "turn.completed"
    applied = [e for e in events if e["event"] == "steer.applied"]
    # The bubble says the message cut the step.
    assert applied and applied[0]["payload"].get("interrupted") is True
    assert len(model.requests) == 2
    second = "\n".join(str(m.content) for m in model.requests[1].messages)
    assert "interrupted your current step" in second and "para, otra cosa" in second
    # What was written before the interruption stays as a partial answer.
    assert any(
        m.role == "assistant" and "palabra" in str(m.content) for m in model.requests[1].messages
    )


def test_send_now_with_no_turn_is_an_ordinary_next_message(server, tmp_path, monkeypatch) -> None:
    session_id = _create_chat(server, tmp_path, tag="idle")
    model = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    sent = server.handle_line(
        _req("q1", "session.turn.steer_now", {"session_id": session_id, "message": "hola"})
    )
    assert sent["ok"] and sent["result"]["delivery"] == "queued"
    _collect_until(server, session_id)


def test_send_now_moves_a_foreground_command_to_the_background(
    server, tmp_path, monkeypatch
) -> None:
    import sys

    from rinari.models.types import ToolCall

    script = tmp_path / "install.py"
    script.write_text("import time\nprint('instalando', flush=True)\ntime.sleep(60)\n")
    session_id = _create_chat(server, tmp_path, tag="cmd")
    run = ModelResponse(
        content="Instalo.",
        tool_calls=(
            ToolCall("call_install", "shell.exec", {"command": f'"{sys.executable}" "{script}"'}),
        ),
        stop_reason=StopReason.TOOL_CALLS,
    )
    model = FakeModel(scripted=[run, _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    server.handle_line(
        _req("c1", "session.turn.start", {"session_id": session_id, "message": "instala"})
    )
    from rinari.tools.native.shell import running_foreground

    deadline = time.time() + 15
    while "call_install" not in running_foreground(session_id) and time.time() < deadline:
        # The owner may need to approve the command first.
        for evt in server.drain_events():
            if evt.get("event") == "approval.requested":
                server.handle_line(
                    _req(
                        "a1",
                        "approval.resolve",
                        {"approval_id": evt["payload"]["approval_id"], "decision": "allow_once"},
                    )
                )
        time.sleep(0.05)
    assert "call_install" in running_foreground(session_id)
    sent = server.handle_line(
        _req("c2", "session.turn.steer_now", {"session_id": session_id, "message": "sigue luego"})
    )
    assert "command:call_install" in sent["result"]["interrupted"]
    _collect_until(server, session_id)
    registry = server.turns._desktop_processes[session_id]
    try:
        running = [h for h in registry.list() if h.exit_code is None]
        assert len(running) == 1 and "instalando" in running[0].stdout.text()
    finally:
        registry.stop_all(include_persistent=True)


@pytest.mark.background_title
def test_a_slow_title_does_not_hold_the_first_turn(server, services, tmp_path, monkeypatch):
    """«Preparando el turno…» lasted 9.6 s: 8.9 s were the title call, asked
    before the turn's first model call (plan 0.4.0 v2, V2-4)."""
    import threading

    title_started = threading.Event()
    release_title = threading.Event()
    order: list[str] = []

    class Model(FakeModel):
        def invoke(self, request):
            first = request.messages[0].content or ""
            if "conversation title" in first:
                order.append("title-start")
                title_started.set()
                release_title.wait(10)
                order.append("title-end")
                return ModelResponse(content="Naves espaciales", stop_reason=StopReason.END_TURN)
            order.append("turn")
            return _answer()

    model = Model(scripted=[])
    model.model_id = "fake-model-1"  # the title call names the conversation's model
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    session_id = _create_chat(server, tmp_path, tag="slow-title")
    server.handle_line(
        _req(
            "st", "session.turn.start", {"session_id": session_id, "message": "Diseñemos un juego"}
        )
    )
    seen = _collect_until(server, session_id)
    assert seen and seen[-1]["event"] == "turn.completed"
    assert title_started.wait(5)
    assert "turn" in order and "title-end" not in order  # the turn finished first
    release_title.set()
    deadline = time.time() + 10
    while time.time() < deadline and services.sessions.show(session_id).title != "Naves espaciales":
        time.sleep(0.05)
    assert services.sessions.show(session_id).title == "Naves espaciales"


def _remember_after_steer(server, services, tmp_path, monkeypatch, steer: str | None):
    """A scheduled run in its conversation tries to keep a rule in personal memory."""
    from rinari.models.types import ToolCall

    sid = _create_chat(server, tmp_path, "steer-memory")
    services.sessions.set_permission(sid, "full-access")
    gate = threading.Event()
    fake = GatedModel(
        [
            ModelResponse(
                content="Reviso",
                tool_calls=(ToolCall("look", "fs.list", {"path": str(tmp_path)}),),
            ),
            ModelResponse(
                content="Lo guardo",
                tool_calls=(
                    ToolCall(
                        "keep",
                        "memory.remember",
                        {"scope": "user", "topic": "cierres", "text": "Cerrar en el mismo paso"},
                    ),
                ),
            ),
            _answer(),
        ],
        gate,
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    server._turns.start_turn(
        sid,
        "Revisa la posición",
        memory_origin="automation",
        origin={"kind": "schedule", "task_id": "sch_x", "run_id": "run_x"},
    )
    assert fake.entered.wait(10)
    if steer is not None:
        assert _steer(server, sid, steer)["result"]["delivery"] == "steer"
    gate.set()
    events = _collect_until(server, sid)
    kept = next(
        e
        for e in events
        if e["event"] in ("tool.completed", "tool.failed")
        and e["payload"].get("tool") == "memory.remember"
    )
    return sid, kept


def test_the_owner_writing_into_a_scheduled_run_can_be_kept_in_memory(
    server, services, tmp_path, monkeypatch
) -> None:
    """22-oct: the owner wrote «la cerré yo, duraste demasiado» into a scheduled run and
    personal memory refused the lesson as an unattended run's."""
    sid, kept = _remember_after_steer(
        server, services, tmp_path, monkeypatch, "La cerré yo, duraste demasiado"
    )
    assert kept["event"] == "tool.completed", kept
    [record] = services.memory.list_user()
    sources = services.ctx.memory_repo.sources_for_memory(record["id"])
    steer = next(
        row for row in services.ctx.message_repo.list(sid) if (row.origin or {}).get("steer_id")
    )
    assert [source["message_id"] for source in sources] == [steer.id]


def test_a_scheduled_run_alone_still_cannot_write_personal_memory(
    server, services, tmp_path, monkeypatch
) -> None:
    _sid, kept = _remember_after_steer(server, services, tmp_path, monkeypatch, None)
    assert kept["event"] == "tool.failed"
    assert "memory.propose" in kept["payload"]["error"]["message"]
    assert services.memory.list_user() == []


def test_a_turn_that_sent_its_end_lets_go_before_anyone_finds_it_running(server) -> None:
    """turn.completed comes a moment before the turn lets go of the conversation:
    a request in between waits for that instead of getting TURN_RUNNING."""
    import threading
    from types import SimpleNamespace

    turns = server.turns
    ending = SimpleNamespace(
        turn_id="turn-ending",
        session_id="ses-ending",
        terminal_emitted=True,
        done=threading.Event(),
    )
    turns._turns[ending.turn_id] = ending
    try:
        threading.Timer(0.2, ending.done.set).start()
        started = time.monotonic()
        assert turns.has_active_turn("ses-ending") is False
        assert time.monotonic() - started >= 0.15
        # Its own thread, sending that event, is never kept waiting.
        ending.done.clear()
        turns._local.turn_id = ending.turn_id
        try:
            started = time.monotonic()
            assert turns.has_active_turn("ses-ending") is True
            assert time.monotonic() - started < 0.1
        finally:
            turns._local.turn_id = None
        # A turn still working is busy at once: nothing to wait for.
        ending.terminal_emitted = False
        started = time.monotonic()
        assert turns.has_active_turn("ses-ending") is True
        assert time.monotonic() - started < 0.1
    finally:
        ending.done.set()
        turns._turns.pop(ending.turn_id, None)


# -- permissions changed while a turn runs (permission_live_v1) -----------------


class _SecondCallGate(FakeModel):
    """The second model call waits until the test has changed something."""

    def __init__(self, scripted) -> None:
        super().__init__(scripted)
        self.gate = threading.Event()
        self.second = threading.Event()

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if len(self.requests) == 2:
            self.second.set()
            assert self.gate.wait(10)
        return self.scripted.pop(0)


def _work_chat(server, tmp_path, tag):
    work = tmp_path / f"{tag}-work"
    work.mkdir()
    response = server.handle_line(
        _req(f"{tag}-c", "session.create", {"cwd": str(work), "chat": True})
    )
    assert response["ok"], response
    return response["result"]["session"]["id"], work


def _tool_texts(request: ModelRequest, call_id: str) -> str:
    return "\n".join(m.content or "" for m in request.messages if m.tool_call_id == call_id)


class _FailsAfterGate(FakeModel):
    """A provider that fails once the test has changed the session meanwhile."""

    def __init__(self, gate: threading.Event) -> None:
        super().__init__([])
        self._gate = gate

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        assert self._gate.wait(10)
        raise RuntimeError("synthetic provider failure")


@pytest.mark.parametrize("ending", ["stop", "failure", "complete"])
def test_what_the_owner_sets_while_a_turn_runs_survives_its_stop_or_failure(
    server, services, tmp_path, monkeypatch, ending
) -> None:
    session_id = _create_chat(server, tmp_path, tag=f"keep-{ending}")
    services.sessions.set_permission(session_id, "full-access")
    services.models.add("fake", "fake-model-2", "fake-two")
    second = services.models.resolve("fake-two").id
    gate, abort = threading.Event(), threading.Event()
    fake = (
        _FailsAfterGate(gate)
        if ending == "failure"
        else FakeBlockingModel([_answer()], gate, abort)
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_args: fake)
    started = server.handle_line(
        _req("k-t", "session.turn.start", {"session_id": session_id, "message": "hola"})
    )
    assert started["ok"], started
    deadline = time.time() + 10
    while not fake.requests and time.time() < deadline:
        time.sleep(0.02)
    assert fake.requests
    elsewhere = tmp_path / "moved"
    elsewhere.mkdir()
    for line in (
        _req(
            "k-p", "session.permission.set", {"ref": session_id, "permission_profile": "read-only"}
        ),
        _req("k-m", "session.mode.set", {"ref": session_id, "mode": "plan"}),
        _req("k-r", "session.rename", {"ref": session_id, "title": "Lo que el dueño puso"}),
        _req("k-o", "session.model.set", {"ref": session_id, "model": second}),
    ):
        answer = server.handle_line(line)
        assert answer["ok"], answer
    services.ctx.db.execute(
        "UPDATE sessions SET current_cwd = ? WHERE id = ?", (str(elsewhere), session_id)
    )
    if ending == "stop":
        assert server.handle_line(_req("k-x", "session.turn.cancel", {"session_id": session_id}))[
            "ok"
        ]
        abort.set()
    else:
        gate.set()
    events = _collect_until(server, session_id)
    ended = {"stop": "turn.cancelled", "failure": "turn.failed", "complete": "turn.completed"}
    assert events[-1]["event"] == ended[ending]
    after = services.sessions.show(session_id)
    assert after.permission_profile == "read-only"
    assert after.mode == "plan"
    assert after.title == "Lo que el dueño puso"
    assert after.model_id == second
    assert after.current_cwd == str(elsewhere)
    assert (after.state == "interrupted") is (ending != "complete")


@pytest.mark.parametrize("how", ["queued", "refused"])
@pytest.mark.parametrize("command", ["build", "research"])
def test_a_command_sent_while_a_turn_runs_applies_when_its_own_turn_starts(
    server, services, tmp_path, monkeypatch, how, command
) -> None:
    """A `/build` queued while a PLAN turn runs must not let that turn write, a
    skill a command pins is pinned for its own turn, and a send refused
    because a turn runs changes nothing."""
    from rinari.models.types import ToolCall

    sid, work = _work_chat(server, tmp_path, f"cmd-{how}-{command}")
    services.sessions.set_permission(sid, "workspace")
    services.sessions.set_mode(sid, "plan")
    fake = _SecondCallGate(
        [
            ModelResponse(content="", tool_calls=(ToolCall("l", "fs.list", {"path": str(work)}),)),
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w", "fs.write", {"path": "two.txt", "content": "2"}),),
            ),
            _answer(),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    first = server.handle_line(
        _req("cmd-t", "session.turn.start", {"session_id": sid, "message": "trabaja"})
    )
    assert first["ok"], first
    assert fake.second.wait(10)
    body = {
        "session_id": sid,
        "message": f"/{command} algo más",
        "command": {"name": command, "text": "algo más"},
    }
    if how == "queued":
        params = {**body, "operation_id": f"op-{command}", "when_busy": "queue"}
        reply = server.handle_line(_req("cmd-o", "operation.start", params))
        assert reply["ok"] and reply["result"]["state"] == "queued", reply
    else:
        reply = server.handle_line(_req("cmd-o", "session.turn.start", body))
        assert reply["error"]["code"] == "TURN_RUNNING", reply
    meanwhile = services.sessions.show(sid)
    assert meanwhile.mode == "plan"
    assert "research" not in dict(meanwhile.active_skills or ())
    fake.gate.set()
    terminal = {"turn.completed", "turn.cancelled", "turn.failed"}
    seen: list = []
    deadline = time.time() + 30
    while sum(evt["event"] in terminal for evt in seen) < (2 if how == "queued" else 1):
        assert time.time() < deadline, seen
        seen += [
            evt for evt in server.drain_events() if evt.get("payload", {}).get("session_id") == sid
        ]
        time.sleep(0.02)
    ended = next(i for i, evt in enumerate(seen) if evt["event"] in terminal)
    running, own = seen[: ended + 1], seen[ended + 1 :]
    assert running[-1]["event"] == "turn.completed"
    assert not any(evt["event"] == "session.mode.changed" for evt in running)
    assert not (work / "two.txt").exists()
    if how == "queued":
        assert own[-1]["event"] == "turn.completed"
        after = services.sessions.show(sid)
        if command == "build":
            assert after.mode == "build"
            changed = [evt for evt in own if evt["event"] == "session.mode.changed"]
            assert changed and changed[0]["payload"]["mode"] == "build"
        else:
            assert "research" in dict(after.active_skills or ())
    else:
        after = services.sessions.show(sid)
        assert after.mode == "plan" and "research" not in dict(after.active_skills or ())


def test_a_permission_lowered_mid_turn_blocks_the_next_write(
    server, services, tmp_path, monkeypatch
) -> None:
    from rinari.models.types import ToolCall

    sid, work = _work_chat(server, tmp_path, "live-down")
    services.sessions.set_permission(sid, "workspace")
    fake = _SecondCallGate(
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w1", "fs.write", {"path": "one.txt", "content": "1"}),),
            ),
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w2", "fs.write", {"path": "two.txt", "content": "2"}),),
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("live-down-t", "session.turn.start", {"session_id": sid, "message": "escribe"})
    )["ok"]
    assert fake.second.wait(10)
    lowered = server.handle_line(
        _req(
            "live-down-p",
            "session.permission.set",
            {"ref": sid, "permission_profile": "read-only"},
        )
    )
    assert lowered["ok"], lowered
    fake.gate.set()
    events = _collect_until(server, sid)

    assert events[-1]["event"] == "turn.completed"
    assert (work / "one.txt").read_text(encoding="utf-8") == "1"
    assert not (work / "two.txt").exists()
    assert "POLICY_DENIED" in _tool_texts(fake.requests[2], "w2")


def test_a_permission_lowered_before_the_card_shows_refuses_the_approved_call(
    server, services, tmp_path, monkeypatch
) -> None:
    """Read-only lands after the call was judged but before its card is
    registered, so nothing withdraws the card: approving it must not write."""
    from rinari.models.types import ToolCall

    sid, _work = _work_chat(server, tmp_path, "race")
    services.sessions.set_permission(sid, "workspace")
    outside = tmp_path / "elsewhere" / "note.txt"
    outside.parent.mkdir()
    fake = FakeModel(
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w", "fs.write", {"path": str(outside), "content": "x"}),),
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    original = server._turns._answer_approval

    def lowered_first(request, token=None):
        changed = server.handle_line(
            _req(
                "race-p", "session.permission.set", {"ref": sid, "permission_profile": "read-only"}
            )
        )
        assert changed["ok"], changed
        return original(request, token)

    monkeypatch.setattr(server._turns, "_answer_approval", lowered_first)
    started = server.handle_line(
        _req("race-t", "session.turn.start", {"session_id": sid, "message": "anota"})
    )
    assert started["ok"], started
    asked = _wait_event(server, sid, "approval.requested")["payload"]
    resolved = server.handle_line(
        _req(
            "race-y",
            "approval.resolve",
            {"approval_id": asked["approval_id"], "decision": "allow_once"},
        )
    )
    assert resolved["ok"], resolved
    events = _collect_until(server, sid)
    assert events[-1]["event"] == "turn.completed"
    assert not outside.exists()
    said = _tool_texts(fake.requests[1], "w")
    assert "POLICY_DENIED" in said and "permissions changed while this waited" in said


def test_a_permission_raised_mid_turn_lifts_the_next_question(
    server, services, tmp_path, monkeypatch
) -> None:
    from rinari.models.types import ToolCall

    sid, work = _work_chat(server, tmp_path, "live-up")
    services.sessions.set_permission(sid, "workspace")
    outside = tmp_path / "live-up-elsewhere" / "note.txt"
    outside.parent.mkdir()
    fake = _SecondCallGate(
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("r1", "fs.list", {"path": str(work)}),),
            ),
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w-out", "fs.write", {"path": str(outside), "content": "x"}),),
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("live-up-t", "session.turn.start", {"session_id": sid, "message": "anota"})
    )["ok"]
    assert fake.second.wait(10)
    assert server.handle_line(
        _req(
            "live-up-p",
            "session.permission.set",
            {"ref": sid, "permission_profile": "full-access"},
        )
    )["ok"]
    fake.gate.set()
    seen: list = []
    deadline = time.time() + 30
    while time.time() < deadline and not any(
        e["event"] in {"turn.completed", "turn.failed", "turn.cancelled"} for e in seen
    ):
        for evt in server.drain_events():
            if evt.get("payload", {}).get("session_id") != sid:
                continue
            seen.append(evt)
            if evt["event"] == "approval.requested":
                # Before the fix the turn kept asking as in workspace.
                server.handle_line(
                    _req(
                        "live-up-deny",
                        "approval.resolve",
                        {"approval_id": evt["payload"]["approval_id"], "decision": "deny"},
                    )
                )
        time.sleep(0.02)
    assert not [e for e in seen if e["event"] == "approval.requested"]
    assert outside.read_text(encoding="utf-8") == "x"


def test_a_waiting_approval_the_new_permissions_refuse_is_withdrawn(
    server, services, tmp_path, monkeypatch
) -> None:
    from rinari.models.types import ToolCall

    sid, _work = _work_chat(server, tmp_path, "live-withdraw")
    services.sessions.set_permission(sid, "workspace")
    outside = tmp_path / "live-withdraw-elsewhere" / "note.txt"
    outside.parent.mkdir()
    fake = FakeModel(
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("w-out", "fs.write", {"path": str(outside), "content": "x"}),),
            ),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    assert server.handle_line(
        _req("live-w-t", "session.turn.start", {"session_id": sid, "message": "anota fuera"})
    )["ok"]
    try:
        asked = _wait_event(server, sid, "approval.requested")["payload"]
        assert server.handle_line(
            _req(
                "live-w-p",
                "session.permission.set",
                {"ref": sid, "permission_profile": "read-only"},
            )
        )["ok"]
        resolved = _wait_event(server, sid, "approval.resolved")["payload"]
        deadline = time.time() + 30
        while server.has_active_turns() and time.time() < deadline:
            time.sleep(0.02)  # the turn goes on, and ends by itself
    finally:
        server.handle_line(_req("live-w-x", "session.turn.cancel", {"session_id": sid}))
    assert resolved["approval_id"] == asked["approval_id"]
    assert resolved["decision"] == "deny"
    assert resolved["reason"] == "permission_changed"
    assert not outside.exists()
    text = _tool_texts(fake.requests[1], "w-out")
    assert "POLICY_DENIED" in text and "permissions changed" in text


def test_a_kept_wildcard_grant_is_bound_in_the_database(server, tmp_path) -> None:
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.session_grants import SessionGrants

    session_id = _create_chat(server, tmp_path, tag="claim")
    db = server._services.ctx.db
    db.execute(
        "INSERT INTO session_approval_grants (session_id, capability, rule_id, target, "
        "project_id, granted_at) VALUES (?, 'desktop.commit', 'desktop_commit', NULL, "
        "'chats', 't0')",
        (session_id,),
    )
    grants = SessionGrants(db, session_id)
    engine = ApprovalEngine(prompt=lambda request: "n", session_grants=grants)
    request = ApprovalRequest(
        "desktop.commit",
        "desktop.click: it cannot be undone beyond this PC",
        target="send|click «Enviar» (button) — Outlook",
        session_id=session_id,
        rule_id="desktop_commit",
        choices=("deny", "allow_once", "allow_session"),
        grant_target="send|outlook",
    )
    assert engine.check(request).granted
    rows = db.query(
        "SELECT target FROM session_approval_grants WHERE session_id = ?", (session_id,)
    )
    assert [row["target"] for row in rows] == ["send|outlook"]
    # Read back (another turn, another Engine): still bound.
    again = ApprovalEngine(prompt=lambda request: "n", session_grants=SessionGrants(db, session_id))
    other = ApprovalRequest(
        "desktop.commit",
        "desktop.click: it cannot be undone beyond this PC",
        target="delete|click «Eliminar» (button) — Outlook",
        session_id=session_id,
        rule_id="desktop_commit",
        choices=("deny", "allow_once", "allow_session"),
        grant_target="delete|outlook",
    )
    assert not again.check(other).granted
