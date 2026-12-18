"""Conversation by voice (idea-conversacion.md): settings, the GPT-Live layer,
who speaks, and a call with a fake layer and fake turns. No network, no audio."""

from __future__ import annotations

import json
import queue
import time
from types import SimpleNamespace

import httpx
import pytest

from rinari import presence
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.shared.errors import InvalidUsageError
from rinari.storage.records import SessionMessageRecord
from rinari.voice import identity
from rinari.voice.approvals import VoiceChallenge
from rinari.voice.layers import GPT_LIVE, GptLiveTransport, VoiceTransportError, failure_reason
from rinari.voice.service import VoiceService
from rinari.voice.settings import KEY, VoiceSettings


@pytest.fixture
def voice_env(app_ctx, tmp_path):
    services = build_services(app_ctx)
    openai = services.providers.add(
        AddProviderInput(
            alias="openai",
            provider_type="openai",
            auth_method="api-key",
            secret="synthetic-secret",
            endpoint="https://api.openai.com/v1",
        )
    )
    model = services.models.add(openai.id, "brain-a", "brain-a")
    services.models.use(model.id)
    session = services.sessions.new(tmp_path, forced_chat=True)
    return services, openai, session


def _turn_on(services, provider, **extra):
    return VoiceSettings(services).update({"enabled": True, "provider_id": provider.id, **extra})


def _say(services, session_id, role, text):
    services.ctx.message_repo.append_many(
        session_id,
        [
            SessionMessageRecord(
                id=services.ctx.ids.new("msg"),
                session_id=session_id,
                seq=0,
                role=role,
                content=text,
                tool_calls=None,
                tool_call_id=None,
                name=None,
                created_at="2026-12-16T00:00:00Z",
            )
        ],
    )


class Socket:
    def __init__(self) -> None:
        self.events: queue.Queue = queue.Queue()
        self.sent: list[dict] = []

    def send(self, raw: str) -> None:
        data = json.loads(raw)
        self.sent.append(data)
        if data["type"] == "session.close":
            self.events.put({"type": "session.closed", "usage": {"seconds": 120}})

    def recv(self, timeout: float) -> str:
        try:
            return json.dumps(self.events.get(timeout=timeout))
        except queue.Empty:
            raise TimeoutError from None

    def close(self) -> None:
        pass

    def types(self) -> list[str]:
        return [item["type"] for item in self.sent]


class Layer:
    def __init__(self) -> None:
        self.socket = Socket()
        self.opened: list[dict] = []

    def open(self, secret, **kwargs):
        self.opened.append({"secret": secret, **kwargs})
        return "live_1", "v=0\r\nanswer"

    def attach(self, secret, remote_id):
        return self.socket


class Turns:
    """Just enough of the turn manager: what a call starts, steers and hears."""

    def __init__(self) -> None:
        self.observers: list = []
        self.active: set[str] = set()
        self.started: list[dict] = []
        self.steered: list[dict] = []
        self.approvals: list[dict] = []
        self.resolved: list[tuple] = []
        self.questions = SimpleNamespace(list=lambda _sid: {"questions": []})

    def add_observer(self, observer) -> None:
        self.observers.append(observer)

    def emit(self, name: str, payload: dict) -> None:
        for observer in self.observers:
            observer({"event": name, "payload": payload})

    def has_active_turn(self, session_id: str) -> bool:
        return session_id in self.active

    def start_turn(self, session_id, message, reasoning=None, **kwargs):
        self.started.append({"session_id": session_id, "message": message, **kwargs})
        self.active.add(session_id)
        return {"turn_id": f"turn_{len(self.started)}"}

    def steer(self, session_id, message, **kwargs):
        self.steered.append({"session_id": session_id, "message": message, **kwargs})
        return {"turn_id": "turn_1", "steer_id": "turn_1:steer_1", "delivery": "steer"}

    def runtime_state(self):
        return {"active_turns": [], "pending_approvals": list(self.approvals)}

    def resolve_approval(self, approval_id, decision):
        self.resolved.append((approval_id, decision))
        return {"approval_id": approval_id, "decision": decision}

    def emit_persisted_activity(self, *args, **kwargs):
        pass

    def cancel_turn(self, session_id, turn_id=None):
        return {"cancelled": True}


def until(predicate, seconds: float = 3.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _call(services, session, layer=None, turns=None, emitted=None):
    layer = layer or Layer()
    turns = turns or Turns()
    voice = VoiceService(
        services, (emitted if emitted is not None else []).append, turns=turns, transport=layer
    )
    call = voice.start(
        {"request_id": "req_1", "session_id": session.id, "sdp": "v=0\r\noffer", "language": "es"}
    )
    owner = {"call_id": call["id"], "request_id": "req_1"}
    until(lambda: voice.signaling(owner)["sdp"] == "v=0\r\nanswer")
    voice.client_ready(owner)
    return voice, layer, turns, owner


# -- settings ------------------------------------------------------------------------


def test_settings_start_off_and_only_take_what_the_user_may_choose(voice_env):
    services, openai, _ = voice_env
    settings = VoiceSettings(services)
    first = settings.get()
    assert first["enabled"] is False and first["wake_enabled"] is False
    assert first["layer"] == "gpt-live" and first["model"] == "gpt-live-1.1"
    assert first["voice"] == "marin" and first["daily_cap_usd"] is None
    assert first["spoken_approvals"] is True and first["idle_hangup_seconds"] == 120
    assert first["wake_threshold"] == 0.9
    saved = settings.update(
        {"enabled": True, "provider_id": openai.id, "daily_cap_usd": 2, "voice": "luciernaga"}
    )
    assert saved["daily_cap_usd"] == 2 and saved["voice"] == "luciernaga"
    assert settings.update({"voice": {"id": "voice_abc123"}})["voice"] == {"id": "voice_abc123"}
    assert settings.catalog()["layers"][0]["connections"] == [{"id": openai.id, "name": "openai"}]
    other = services.providers.add(
        AddProviderInput(
            alias="gateway",
            provider_type="custom",
            auth_method="api-key",
            secret="other",
            endpoint="https://example.test/v1",
        )
    )
    for patch in (
        {"provider_id": other.id},
        {"api_key": "no"},
        {"daily_cap_usd": 0},
        {"daily_cap_usd": "2"},
        {"idle_hangup_seconds": 5},
        {"wake_threshold": float("nan")},
        {"wake_enabled": "true"},
        {"model": "gpt-live-1"},
        {"voice": "Not A Voice!"},
        {"voice": {"id": "nope"}},
        {"language": "fr"},
    ):
        with pytest.raises(InvalidUsageError):
            settings.update(patch)
    assert settings.get()["voice"] == {"id": "voice_abc123"}


def test_the_first_wake_default_saved_with_other_settings_follows_the_new_one(voice_env):
    services, _, _ = voice_env
    settings = VoiceSettings(services)
    # Saving anything stored the whole set, the old default included.
    services.ctx.config_repo.set_json(
        KEY, {**settings.get(), "wake_threshold": 0.995}, "2026-12-16T00:00:00Z"
    )
    assert settings.get()["wake_threshold"] == 0.9
    assert settings.update({"wake_threshold": 0.98})["wake_threshold"] == 0.98
    assert settings.get()["wake_threshold"] == 0.98


def test_a_failed_call_says_why_as_a_code_the_app_can_word(voice_env):
    from rinari.voice.layers import FAILURES, VoiceTransportError, failure_reason

    assert failure_reason("error", FAILURES["unreachable"]) == "unreachable"
    rejected = str(VoiceTransportError("rejected", " (HTTP 401)."))
    assert failure_reason("error", rejected) == "rejected"
    assert failure_reason("interrupted", FAILURES["no_usage"]) == "no_usage"
    assert failure_reason("closed", "owner") is None
    assert failure_reason("error", "Something new.") is None

    class Offline(Layer):
        def open(self, secret, **kwargs):
            raise VoiceTransportError("unreachable")

        def design_voice(self, secret, name, prompt):
            raise VoiceTransportError("unreachable")

    services, openai, session = voice_env
    _turn_on(services, openai)
    voice = VoiceService(services, [].append, turns=Turns(), transport=Offline())
    call = voice.start({"request_id": "req_1", "session_id": session.id, "sdp": "v=0\r\noffer"})
    owner = {"call_id": call["id"], "request_id": "req_1"}
    until(lambda: voice.get(owner)["state"] == "error")
    failed = voice.get(owner)
    assert failed["reason"] == "unreachable" and failed["detail"] == FAILURES["unreachable"]
    with pytest.raises(InvalidUsageError) as refused:
        voice.design_voice({"name": "nube", "description": "una voz suave"})
    assert refused.value.details["reason"] == "voice_unreachable"


# -- the GPT-Live layer ----------------------------------------------------------------


def test_gpt_live_opens_with_client_delegation_and_a_media_only_renderer():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            201, json={"session": {"id": "live_1"}, "transport": {"sdp": "v=0\r\nanswer"}}
        )

    transport = GptLiveTransport(httpx.Client(transport=httpx.MockTransport(handler)))
    remote, answer = transport.open(
        "synthetic-secret",
        model="gpt-live-1.1",
        sdp="v=0\r\noffer",
        instructions="soul",
        voice={"id": "voice_x"},
        history=[{"type": "message", "role": "user", "content": []}],
    )
    assert (remote, answer) == ("live_1", "v=0\r\nanswer")
    body = json.loads(requests[0].content)
    session = body["session"]
    assert session["model"] == "gpt-live-1.1" and session["store"] is False
    assert session["delegation"] == {"type": "client"}
    assert session["audio"]["output"]["voice"] == {"id": "voice_x"}
    assert session["client"]["data_channel"]["allowed_client_events"] == []
    assert body["transport"] == {"type": "webrtc", "sdp": "v=0\r\noffer"}
    assert requests[0].headers["authorization"] == "Bearer synthetic-secret"


def test_gpt_live_errors_never_carry_the_providers_body():
    transport = GptLiveTransport(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(400, json={"error": "secret prompt text"})
            )
        )
    )
    with pytest.raises(VoiceTransportError) as caught:
        transport.open(
            "k", model="gpt-live-1.1", sdp="v=0", instructions="x", voice="marin", history=[]
        )
    assert "secret prompt" not in str(caught.value) and "400" in str(caught.value)


def test_a_failed_answer_says_what_the_user_can_do_about_it():
    """Only 401/403 point to the key: a busy or down service says so."""
    cases = [
        (httpx.Response(401), "key"),
        (httpx.Response(403), "key"),
        (httpx.Response(402), "credits"),
        (httpx.Response(429, json={"error": {"code": "insufficient_quota"}}), "credits"),
        (httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}), "unavailable"),
        (httpx.Response(500), "unavailable"),
        (httpx.Response(503, text="<html>down</html>"), "unavailable"),
        (httpx.Response(400, json={"error": "secret prompt text"}), "rejected"),
        (httpx.Response(404), "rejected"),
    ]
    for answer, reason in cases:
        transport = GptLiveTransport(
            httpx.Client(transport=httpx.MockTransport(lambda _r, a=answer: a))
        )
        with pytest.raises(VoiceTransportError) as failed:
            transport.design_voice("k", "rinari", "a warm voice")
        assert failed.value.reason == reason, answer.status_code
        assert failure_reason("error", str(failed.value)) == reason
        assert f"HTTP {answer.status_code}" in str(failed.value)
        assert "secret prompt" not in str(failed.value)


def test_a_layer_prices_talking_and_standby_apart():
    assert GPT_LIVE.cost(60) == 0.05
    assert GPT_LIVE.cost(60, 60) == 0.07


# -- who speaks --------------------------------------------------------------------------


def test_the_voice_speaks_as_the_chat_and_as_presencia_in_hers(voice_env, tmp_path):
    services, _openai, session = voice_env
    plain = identity.instructions(services, session, "es")
    assert "Talking aloud" in plain and "Speak Spanish" in plain
    assert "Presencia" not in plain
    # She cannot act herself: a promise is a delegation, a request for later too.
    assert "nothing happens unless you delegate it" in plain
    assert "«después de esta»" in plain and "delegated now" in plain
    services.ctx.session_repo.set_lineage(session.id, None, presence.LINEAGE_PRESENCE, None)
    hers = services.sessions.show(session.id)
    spoken = identity.instructions(services, hers, "en")
    assert "This conversation: Presencia" in spoken and "How you talk here" in spoken
    assert "Speak English" in spoken and "¿En qué puedo ayudarte?" in spoken


def test_the_call_opens_knowing_the_chat(voice_env):
    services, _openai, session = voice_env
    _say(services, session.id, "user", "arregla la CI")
    _say(services, session.id, "assistant", "Listo, pasó.")
    notes = identity.opening_notes(services, session, busy=True)
    items = identity.history(services, session, notes)
    roles = [item["role"] for item in items]
    assert roles == ["user", "assistant", "developer"]
    assert items[1]["content"][0] == {"type": "output_text", "text": "Listo, pasó."}
    assert "working on something right now" in items[2]["content"][0]["text"]
    # The time of day comes from the owner's clock, not a guess.
    assert items[2]["content"][0]["text"].split("\n")[1].startswith("Local time: ")


# -- a call --------------------------------------------------------------------------------


def test_a_call_needs_voice_on_a_connection_and_room_in_the_cap(voice_env):
    services, openai, session = voice_env
    voice = VoiceService(services, [].append, turns=Turns(), transport=Layer())
    start = {"request_id": "r", "session_id": session.id, "sdp": "v=0\r\noffer"}
    with pytest.raises(InvalidUsageError, match="off"):
        voice.start(start)
    VoiceSettings(services).update({"enabled": True})
    with pytest.raises(InvalidUsageError, match="connection"):
        voice.start(start)
    _turn_on(services, openai, daily_cap_usd=1)
    services.ctx.db.execute(
        "INSERT INTO conversation_calls (id,session_id,request_id,state,layer,model,provider_id,"
        "created_at,updated_at,cost_usd) VALUES ('voice_old',?,'old','closed','gpt-live',"
        "'gpt-live-1.1',?,?,?,1.5)",
        (session.id, openai.id, voice._day_start(), voice._day_start()),
    )
    with pytest.raises(InvalidUsageError, match="cap"):
        voice.start(start)


def test_what_the_owner_asks_by_voice_becomes_the_chats_work_and_comes_back(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    emitted: list = []
    voice, layer, turns, owner = _call(services, session, emitted=emitted)
    opened = layer.opened[0]
    assert opened["model"] == "gpt-live-1.1" and opened["voice"] == "marin"
    assert "Talking aloud" in opened["instructions"]
    until(lambda: "session.instructions.append" in layer.socket.types())  # the greeting

    layer.socket.events.put(
        {
            "type": "session.input_transcript.delta",
            "event_id": "e1",
            "delta": "revisa si pasó la CI",
            "start_ms": 1000,
            "end_ms": 2000,
        }
    )
    layer.socket.events.put(
        {
            "type": "session.delegation.created",
            "event_id": "e2",
            "delegation": {"id": "d1", "target": "client"},
        }
    )
    until(lambda: turns.started)
    started = turns.started[0]
    assert started["display_message"] == "revisa si pasó la CI"
    assert (
        started["message"].startswith("revisa si pasó la CI")
        and "Said by voice" in started["message"]
    )
    # One answer for the screen: the voice says its gist, no spoken copy inside it.
    assert "Write your answer once" in started["message"]
    assert started["origin"]["voice"]["call_id"] == owner["call_id"]

    turns.emit(
        "turn.completed",
        {"session_id": session.id, "turn_id": "turn_1", "content": "Pasó, todo verde."},
    )
    until(
        lambda: any(
            item.get("content", "").startswith("Result: Pasó") for item in layer.socket.sent
        )
    )
    result = next(
        item for item in layer.socket.sent if item.get("content", "").startswith("Result")
    )
    assert result["type"] == "session.commentary.append" and result["delegation_id"] == "d1"
    assert any(e["event"] == "voice.transcript.updated" for e in emitted)

    # A replayed event (the control connection repeats its last seconds) counts once.
    layer.socket.events.put(
        {
            "type": "session.delegation.created",
            "event_id": "e2",
            "delegation": {"id": "d1", "target": "client"},
        }
    )
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")
    assert len(turns.started) == 1
    call = voice.get(owner)
    assert call["usage"]["seconds"] == 120 and call["cost_usd"] == pytest.approx(0.1)


def test_speech_while_the_chat_works_steers_it(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    turns = Turns()
    turns.active.add(session.id)
    voice, layer, turns, owner = _call(services, session, turns=turns)
    layer.socket.events.put(
        {
            "type": "session.input_transcript.delta",
            "event_id": "e1",
            "delta": "mejor en inglés",
            "start_ms": 1,
            "end_ms": 2,
        }
    )
    layer.socket.events.put(
        {
            "type": "session.delegation.created",
            "event_id": "e2",
            "delegation": {"id": "d1", "target": "client"},
        }
    )
    until(lambda: turns.steered)
    assert turns.steered[0]["message"] == "mejor en inglés" and not turns.started
    assert turns.steered[0]["origin_extra"]["voice"]["call_id"] == owner["call_id"]
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")


def test_a_call_right_after_another_picks_it_up_and_knows_what_never_started(voice_env):
    """Real use (2026-12-16): «después de esta, ponme…» was promised and never
    delegated; the next call greeted again and promised again."""
    services, openai, session = voice_env
    _turn_on(services, openai)
    voice, layer, turns, owner = _call(services, session)
    layer.socket.events.put(
        {
            "type": "session.input_transcript.delta",
            "event_id": "u1",
            "delta": "Después de esta, ponme el opening 1 de Sword Art Online",
            "start_ms": 1,
            "end_ms": 2,
        }
    )
    until(lambda: voice.transcript({"session_id": session.id})["items"])
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")
    assert turns.started == []  # nothing was delegated

    second = voice.start(
        {"request_id": "req_2", "session_id": session.id, "sdp": "v=0\r\noffer", "language": "es"}
    )
    again = {"call_id": second["id"], "request_id": "req_2"}
    until(lambda: len(layer.opened) == 2 and voice.signaling(again)["sdp"] == "v=0\r\nanswer")
    notes = layer.opened[1]["history"][-1]["content"][0]["text"]
    assert "never reached the chat" in notes
    assert "Después de esta, ponme el opening 1 de Sword Art Online" in notes
    sent = len(layer.socket.sent)
    voice.client_ready(again)
    until(lambda: len(layer.socket.sent) > sent)
    greeting = layer.socket.sent[-1]
    assert greeting["type"] == "session.instructions.append"
    assert "called back" in greeting["content"] and "no greeting" in greeting["content"]


def test_the_first_call_greets_by_the_local_time_of_day(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    _voice, layer, _turns, _owner = _call(services, session)
    until(lambda: "session.instructions.append" in layer.socket.types())
    greeting = next(i for i in layer.socket.sent if i["type"] == "session.instructions.append")
    assert "fitting the local time of day" in greeting["content"]
    notes = layer.opened[0]["history"][-1]["content"][0]["text"]
    assert "Local time: " in notes and "never reached the chat" not in notes


def test_talk_that_was_not_work_is_written_into_the_chat_after_the_call(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    voice, layer, _turns, owner = _call(services, session)
    for event_id, kind, text in (
        ("a", "session.input_transcript.delta", "¿cómo estás?"),
        ("b", "session.output_transcript.delta", "Bien, aquí con lo del recibo."),
    ):
        layer.socket.events.put(
            {"type": kind, "event_id": event_id, "delta": text, "start_ms": 1, "end_ms": 2}
        )
    until(lambda: len(voice.transcript({"session_id": session.id})["items"]) == 2)
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")
    until(lambda: len(services.ctx.message_repo.list(session.id)) == 2)
    messages = services.ctx.message_repo.list(session.id)
    assert [(m.role, m.content) for m in messages] == [
        ("user", "¿cómo estás?"),
        ("assistant", "Bien, aquí con lo del recibo."),
    ]


def test_a_model_fixed_for_voice_runs_the_call_and_the_chat_gets_its_own_back(voice_env):
    services, openai, session = voice_env
    other = services.models.add(openai.id, "brain-b", "brain-b")
    _turn_on(services, openai, brain_model_id=other.id)
    voice, _layer, _turns, owner = _call(services, session)
    assert services.sessions.show(session.id).model_id == other.id
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")
    until(lambda: services.sessions.show(session.id).model_id == session.model_id)


def _delegate(layer, words, delegation="d1", seq=1):
    layer.socket.events.put(
        {
            "type": "session.input_transcript.delta",
            "event_id": f"w{seq}",
            "delta": words,
            "start_ms": seq * 1000,
            "end_ms": seq * 1000 + 500,
        }
    )
    layer.socket.events.put(
        {
            "type": "session.delegation.created",
            "event_id": f"d{seq}",
            "delegation": {"id": delegation, "target": "client"},
        }
    )


def _failed(code, turn_id="turn_1", session_id=None):
    return {
        "session_id": session_id,
        "turn_id": turn_id,
        "error": {
            "code": "PROVIDER_MODEL_FAILURE",
            "details": {"provider_error_code": code, "model": "brain-b"},
        },
    }


def test_a_fixed_voice_model_without_credit_hands_the_work_to_the_chats(voice_env):
    """The owner chose it (2026-12-18): a call whose fixed model has no credit
    goes on with the chat's model instead of leaving the owner without an answer."""
    services, openai, session = voice_env
    other = services.models.add(openai.id, "brain-b", "brain-b")
    _turn_on(services, openai, brain_model_id=other.id)
    voice, layer, turns, owner = _call(services, session)
    assert services.sessions.show(session.id).model_id == other.id
    _delegate(layer, "enciende el aire")
    until(lambda: turns.started)
    turns.active.discard(session.id)
    turns.emit("turn.failed", _failed("QUOTA_EXHAUSTED", session_id=session.id))
    until(lambda: len(turns.started) == 2)
    again = turns.started[1]
    assert again["display_message"] == "enciende el aire"
    assert again["message"].startswith(turns.started[0]["message"])
    assert "could not be used: it has no credit or quota left" in again["message"]
    assert again["operation_id"] != turns.started[0]["operation_id"]
    assert services.sessions.show(session.id).model_id == session.model_id
    until(
        lambda: any(
            "goes on with the chat's model" in i.get("content", "") for i in layer.socket.sent
        )
    )
    # The second turn's end is the answer the voice hears.
    turns.emit(
        "turn.completed",
        {"session_id": session.id, "turn_id": "turn_2", "content": "Listo, encendido."},
    )
    until(lambda: any(i.get("content", "").startswith("Result: Listo") for i in layer.socket.sent))
    # Hanging up does not bring the fixed model back: the chat already has its own.
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")
    assert services.sessions.show(session.id).model_id == session.model_id


@pytest.mark.parametrize("code", ["RATE_LIMIT", "SERVER_ERROR", "CONTEXT_OVERFLOW"])
def test_other_failures_of_the_voice_model_are_not_retried_elsewhere(voice_env, code):
    services, openai, session = voice_env
    other = services.models.add(openai.id, "brain-b", "brain-b")
    _turn_on(services, openai, brain_model_id=other.id)
    _voice, layer, turns, _owner = _call(services, session)
    _delegate(layer, "enciende el aire")
    until(lambda: turns.started)
    turns.emit("turn.failed", _failed(code, session_id=session.id))
    until(lambda: any("details are on screen" in i.get("content", "") for i in layer.socket.sent))
    assert len(turns.started) == 1
    assert services.sessions.show(session.id).model_id == other.id


def test_without_a_fixed_voice_model_a_failure_is_only_reported(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    _voice, layer, turns, _owner = _call(services, session)
    _delegate(layer, "enciende el aire")
    until(lambda: turns.started)
    turns.emit("turn.failed", _failed("QUOTA_EXHAUSTED", session_id=session.id))
    until(lambda: any("details are on screen" in i.get("content", "") for i in layer.socket.sent))
    assert len(turns.started) == 1


def test_the_daily_cap_ends_a_call_that_reaches_it(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai, daily_cap_usd=0.01)
    voice, layer, _turns, owner = _call(services, session)
    layer.socket.events.put(
        {"type": "session.usage.updated", "event_id": "u1", "usage": {"seconds": 60}}
    )
    until(lambda: voice.get(owner)["state"] == "closed")
    assert any("budget" in item.get("content", "") for item in layer.socket.sent)


def test_only_the_window_that_opened_the_call_controls_it(voice_env):
    services, openai, session = voice_env
    _turn_on(services, openai)
    voice, _layer, _turns, owner = _call(services, session)
    with pytest.raises(InvalidUsageError):
        voice.hang_up_request({"call_id": owner["call_id"], "request_id": "someone_else"})
    with pytest.raises(InvalidUsageError, match="already open"):
        voice.start({"request_id": "req_2", "session_id": session.id, "sdp": "v=0\r\noffer"})
    voice.hang_up_request(owner)
    until(lambda: voice.get(owner)["state"] == "closed")


def test_the_call_talks_to_the_open_chat_or_to_presencia(voice_env, tmp_path):
    services, _openai, session = voice_env
    voice = VoiceService(services, [].append, turns=Turns(), transport=Layer())
    assert voice.target({"focused_session_id": session.id}) == {
        "session_id": session.id,
        "presence": False,
    }
    with pytest.raises(InvalidUsageError):
        voice.target({})
    hers = services.sessions.new(tmp_path, forced_chat=True)
    services.ctx.session_repo.set_lineage(hers.id, None, presence.LINEAGE_PRESENCE, None)
    presence.remember_session(services.ctx, hers.id)
    assert voice.target({}) == {"session_id": hers.id, "presence": True}


# -- spoken approvals ------------------------------------------------------------------------


def _approval():
    return {
        "approval_id": "ap1",
        "session_id": "s1",
        "turn_id": "t1",
        "choices": ["allow_once", "deny"],
    }


def _words(text, seq=5, start=5000, end=6000):
    return [{"speaker": "user", "seq": seq, "text": text, "start_ms": start, "end_ms": end}]


def test_a_spoken_yes_approves_only_that_operation_once():
    challenge = VoiceChallenge(_approval(), after_seq=4)
    assert (
        challenge.consume(_words("Sí, mándalo"), pending=_approval(), last_output_ms=4000)
        == "allow_once"
    )
    assert challenge.consume(_words("sí"), pending=_approval(), last_output_ms=4000) is None


def test_a_spoken_no_denies_and_anything_else_does_nothing():
    assert (
        VoiceChallenge(_approval(), 4).consume(
            _words("no, espera"), pending=_approval(), last_output_ms=0
        )
        == "deny"
    )
    assert (
        VoiceChallenge(_approval(), 4).consume(
            _words("sí y además borra todo"), pending=_approval(), last_output_ms=0
        )
        is None
    )


def test_the_voices_own_echo_or_an_old_word_never_approves():
    pending = _approval()
    # Starts while the voice was still talking: its echo.
    assert (
        VoiceChallenge(pending, 4).consume(
            _words("sí", start=4100), pending=pending, last_output_ms=4000
        )
        is None
    )
    # Said before the question.
    assert (
        VoiceChallenge(pending, 4).consume(_words("sí", seq=3), pending=pending, last_output_ms=0)
        is None
    )
    # Another approval.
    other = {**pending, "approval_id": "ap2"}
    assert VoiceChallenge(pending, 4).consume(_words("sí"), pending=other, last_output_ms=0) is None
    # Too late.
    clock = [0.0]
    late = VoiceChallenge(pending, 4, clock=lambda: clock[0])
    clock[0] = 31.0
    assert late.consume(_words("sí"), pending=pending, last_output_ms=0) is None


# -- the control connection ------------------------------------------------------------------


class _TinyWsServer:
    """Answers one WebSocket upgrade, keeps the request and sends one text frame."""

    def __init__(self) -> None:
        import socket as socket_module
        import threading

        self.listener = socket_module.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.request = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        import base64
        import hashlib

        conn, _ = self.listener.accept()
        with conn:
            while b"\r\n\r\n" not in self.request:
                self.request += conn.recv(4096)
            key = next(
                line.split(b":", 1)[1].strip()
                for line in self.request.split(b"\r\n")
                if line.lower().startswith(b"sec-websocket-key:")
            )
            accept = base64.b64encode(
                hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
            )
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n\x81\x02ok"
            )
            conn.recv(64)

    def close(self) -> None:
        self.listener.close()


class _TinyProxy:
    """An HTTP CONNECT proxy that keeps the CONNECT line and relays both ways."""

    def __init__(self) -> None:
        import socket as socket_module
        import threading

        self.listener = socket_module.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.connect_line = b""
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        import socket as socket_module
        import threading

        conn, _ = self.listener.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        self.connect_line = head.split(b"\r\n", 1)[0]
        host, port = self.connect_line.split()[1].decode().rsplit(":", 1)
        upstream = socket_module.create_connection((host, int(port)))
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

        def pipe(src, dst):
            try:
                while data := src.recv(4096):
                    dst.sendall(data)
            except OSError:
                pass

        threading.Thread(target=pipe, args=(conn, upstream), daemon=True).start()
        pipe(upstream, conn)

    def close(self) -> None:
        self.listener.close()


def test_the_websocket_client_sends_headers_and_goes_through_a_proxy():
    from rinari.browser.ws import WebSocketClient

    server = _TinyWsServer()
    proxy = _TinyProxy()
    client = WebSocketClient(timeout_s=3)
    try:
        client.connect(
            f"ws://127.0.0.1:{server.port}/v1/live/sessions/x/attach",
            headers={"Authorization": "Bearer synthetic"},
            proxy=f"http://user:pa%40ss@127.0.0.1:{proxy.port}",
        )
        assert client.recv(timeout_s=3) == "ok"
        assert proxy.connect_line == f"CONNECT 127.0.0.1:{server.port} HTTP/1.1".encode()
        assert b"Authorization: Bearer synthetic\r\n" in server.request
        assert server.request.startswith(b"GET /v1/live/sessions/x/attach HTTP/1.1")
    finally:
        client.close()
        server.close()
        proxy.close()


def test_the_control_connection_says_timeout_and_closed_plainly():
    from rinari.browser.ws import WsError
    from rinari.voice.layers import LiveSocket

    class Client:
        def __init__(self, outcome):
            self.outcome = outcome

        def recv(self, timeout_s):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    with pytest.raises(TimeoutError):
        LiveSocket(Client(WsError("WS_TIMEOUT", "idle"))).recv(0.1)
    with pytest.raises(ConnectionError):
        LiveSocket(Client(None)).recv(0.1)
    with pytest.raises(ConnectionError):
        LiveSocket(Client(WsError("WS_CLOSED", "gone"))).recv(0.1)
    assert LiveSocket(Client('{"type":"x"}')).recv(0.1) == '{"type":"x"}'


def test_the_control_connection_follows_the_users_proxy_setting():
    from rinari.net.http import NetworkSettings
    from rinari.voice.layers import proxy_for

    assert proxy_for(NetworkSettings(proxy="none"), "api.openai.com") is None
    manual = NetworkSettings(proxy="manual", proxy_url="http://proxy.test:3128")
    assert proxy_for(manual, "api.openai.com") == "http://proxy.test:3128"
    bypassed = NetworkSettings(
        proxy="manual", proxy_url="http://proxy.test:3128", proxy_bypass=("api.openai.com",)
    )
    assert proxy_for(bypassed, "api.openai.com") is None


def test_gpt_live_attaches_with_the_key_only_in_the_header():
    seen = []
    transport = GptLiveTransport(
        connect=lambda url, headers: seen.append((url, headers)) or "socket"
    )
    assert transport.attach("synthetic-secret", "live/1") == "socket"
    url, headers = seen[0]
    assert url == "wss://api.openai.com/v1/live/sessions/live%2F1/attach"
    assert headers == {"Authorization": "Bearer synthetic-secret"}
    assert "synthetic-secret" not in url


def test_the_protocol_server_answers_voice_and_says_why_it_refuses(voice_env, tmp_path):
    from rinari.engine_protocol.protocol import CAPABILITIES
    from rinari.engine_protocol.server import EngineServer

    services, openai, session = voice_env
    server = EngineServer(services, user_home=tmp_path / "home")
    try:

        def call(method, params=None):
            line = {"id": method, "method": method, "params": params or {}}
            return server.handle_line(json.dumps(line))

        assert CAPABILITIES["voice_conversation_v1"] is True
        catalog = call("voice.catalog.get")["result"]
        assert catalog["layers"][0]["connections"] == [{"id": openai.id, "name": "openai"}]
        assert call("voice.settings.get")["result"]["enabled"] is False
        refused = call(
            "voice.call.start", {"request_id": "r", "session_id": session.id, "sdp": "v=0\r\n"}
        )
        assert refused["ok"] is False
        assert refused["error"]["details"]["reason"] == "voice_off"
    finally:
        server.close()
