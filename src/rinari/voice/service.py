"""Voice calls: opening, keeping and closing a conversation with a chat.

The renderer carries the media (WebRTC, or the layer's own WebSocket whose
events it relays) and nothing else; the Engine owns the key, the control of
the call, the transcript, the delegations and the cost. One call at a time
per app (idea-conversacion.md §4).
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rinari.engine_protocol.messages import event
from rinari.shared.clock import iso_utc
from rinari.shared.errors import InvalidUsageError
from rinari.voice import identity
from rinari.voice.layers import (
    FAILURES,
    ElevenLabsTransport,
    GptLiveTransport,
    MissingAgent,
    VoiceTransportError,
    layer_for,
    sdp_offer,
    send,
)
from rinari.voice.relay import RULES, RelaySocket, history_text
from rinari.voice.runtime import send as enqueue
from rinari.voice.settings import VoiceSettings
from rinari.voice.store import VoiceStore

#: The renderer must answer before this, or the paid session is closed.
ESTABLISH_S = 20.0
#: Without a heartbeat from the renderer for this long, the call is closed.
HEARTBEAT_S = 15.0
#: After asking to close, how long to wait for the final usage.
CLOSING_S = 10.0
#: The agent an ElevenLabs key prepared (ids and the key's mark, never the key).
ELEVENLABS_AGENT = "voice.elevenlabs.agent.v1"
#: A call opened this soon after the last one ended picks it up, without a greeting.
RECALL_S = 600.0
#: How far back a call opening looks for what the owner asked and nobody started.
UNHANDED_S = 1800.0


#: What «Escuchar una prueba» says, in the app's language.
NOTE_SAMPLES = {
    "es": "Hola, así suenan mis notas de voz.",
    "en": "Hi, this is how my voice notes sound.",
}


def refused(message: str, reason: str, **data: Any) -> InvalidUsageError:
    """A call that cannot start or go on, with why as data: the app says it in
    the owner's language (`details.reason`), the model reads the message."""
    error = InvalidUsageError(message)
    error.details = {"reason": reason, **data}  # type: ignore[attr-defined]
    return error


@dataclass
class Connection:
    id: str
    owner: str
    session_id: str
    settings: dict
    language: str
    stop: threading.Event = field(default_factory=threading.Event)
    ready: threading.Event = field(default_factory=threading.Event)
    answer: str | None = field(default=None, repr=False)
    # For a layer whose media goes over its own WebSocket: what the app sends first.
    initiation: dict | None = field(default=None, repr=False)
    socket: Any = field(default=None, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)
    close_at: float | None = None
    created: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    challenge: Any = None
    last_output_ms: float = -1000
    boundary_seq: int = 0
    previous_model: tuple[str, str] | None = None
    # What each turn this call started asked, to start it again on the chat's
    # model if the model fixed for voice cannot be used (turn id → request, display).
    requests: dict = field(default_factory=dict, repr=False)
    # Seconds since the conversation's last call ended, when it was moments ago.
    recalled_s: float | None = None
    seen_events: set = field(default_factory=set, repr=False)
    commands: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=128), repr=False)


class VoiceService:
    def __init__(
        self,
        services: Any,
        emit: Any,
        *,
        turns: Any = None,
        autonomy: Any = None,
        transport=None,
        elevenlabs=None,
    ) -> None:
        self.services, self.emit, self.turns, self.autonomy = services, emit, turns, autonomy
        self.settings = VoiceSettings(services)
        self.store = VoiceStore(services.ctx)
        self.transport = transport or GptLiveTransport(home=services.ctx.home)
        self.elevenlabs = elevenlabs or ElevenLabsTransport(home=services.ctx.home)
        # The library the user listed last, for its voices' samples.
        self._previews: dict[str, str] = {}
        self._lock = threading.RLock()
        self._connections: dict[str, Connection] = {}
        self._unwritten: set[str] = set()
        self.store.recover()
        self.runtime = None
        if turns is not None:
            from rinari.voice.runtime import VoiceRuntime

            self.runtime = VoiceRuntime(self, turns)
            turns.add_observer(self._turn_ended)

    def register(self, dispatcher: Any) -> None:
        dispatcher.register("voice.catalog.get", lambda _p: self.settings.catalog())
        dispatcher.register("voice.settings.get", lambda _p: self.settings.get())
        dispatcher.register(
            "voice.settings.update", lambda p: self.settings.update(p.get("settings"))
        )
        dispatcher.register("voice.target.resolve", self.target)
        dispatcher.register("voice.call.start", self.start)
        dispatcher.register("voice.call.get", self.get)
        dispatcher.register("voice.call.signaling.get", self.signaling)
        dispatcher.register("voice.call.client_ready", self.client_ready)
        dispatcher.register("voice.call.control", self.control)
        dispatcher.register("voice.call.hang_up", self.hang_up_request)
        dispatcher.register("voice.transcript.list", self.transcript)
        dispatcher.register("voice.voice.design", self.design_voice)
        dispatcher.register("voice.voice.suggest", self.suggest_voice)
        dispatcher.register("voice.usage.get", lambda _p: self.usage())
        dispatcher.register("voice.call.relay", self.relay)
        dispatcher.register(
            "voice.key.set", lambda p: self.settings.set_key(p.get("layer"), p.get("api_key"))
        )
        dispatcher.register("voice.key.clear", lambda p: self.settings.clear_key(p.get("layer")))
        dispatcher.register("voice.voices.list", self.voices)
        dispatcher.register("voice.voices.preview", self.voice_preview)
        dispatcher.register("voice.notes.test", self.notes_test)

    # -- helpers ----------------------------------------------------------------

    @staticmethod
    def _string(params: dict, key: str, maximum: int = 256) -> str:
        value = params.get(key)
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise InvalidUsageError(f"Invalid {key}.")
        return value

    def _publish(self, call: dict[str, Any]) -> None:
        self.emit(event("voice.call.updated", call))

    def _update(self, call_id: str, **kwargs: Any) -> dict[str, Any]:
        call = self.store.update(call_id, **kwargs)
        self._publish(call)
        return call

    def _day_start(self) -> str:
        local = datetime.fromtimestamp(self.services.ctx.clock.now()).astimezone()
        return iso_utc(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def usage(self) -> dict[str, Any]:
        config = self.settings.get()
        return {
            "spent_today_usd": round(self.store.spent_since(self._day_start()), 4),
            "daily_cap_usd": config["daily_cap_usd"],
        }

    def _secret(self, config: dict[str, Any]) -> tuple[Any, str]:
        spec = layer_for(config["layer"])
        ref = config["provider_id"]
        if not ref or (spec.own_key and not self.settings.key_ref(spec.id)):
            if spec.own_key:
                raise refused(
                    f"Save your {spec.product_name} key in Settings → Conversation.",
                    "voice_no_layer_key",
                    product=spec.product_name,
                )
            raise refused(
                f"Choose a {spec.product_name} connection in Settings → Conversation.",
                "voice_no_connection",
                product=spec.product_name,
            )
        provider = self.settings.provider(config["layer"], ref)
        if spec.own_key:
            key_ref = self.settings.key_ref(spec.id)
            secret = None
            if key_ref:
                with contextlib.suppress(Exception):
                    secret = self.services.credentials.resolve(key_ref)
        else:
            # Turned off, nothing calls it: not the voice either.
            self.services.providers.ensure_enabled(provider)
            secret = self.services.providers.resolve_secret(provider)
        if not secret:
            raise refused(
                f"The {spec.product_name} connection has no key.",
                "voice_no_key",
                product=spec.product_name,
            )
        return provider, secret

    # -- who the call talks to ---------------------------------------------------

    def target(self, params: dict[str, Any]) -> dict[str, Any]:
        """The chat a call talks to: the open chat, or Presencia when the app shows
        only the orb, the tray, the home or nothing (idea-conversacion.md §3)."""
        from rinari import presence

        focused = params.get("focused_session_id")
        if isinstance(focused, str) and focused:
            with contextlib.suppress(Exception):
                record = self.services.sessions.show(focused)
                return {"session_id": record.id, "presence": presence.is_presence(record)}
        presence_id = presence.session_id(self.services.ctx)
        if presence_id:
            with contextlib.suppress(Exception):
                record = self.services.sessions.show(presence_id)
                return {"session_id": record.id, "presence": True}
        raise refused("Open a chat or turn on Presencia to talk by voice.", "voice_no_target")

    # -- a call -------------------------------------------------------------------

    def start(self, params: dict[str, Any]) -> dict[str, Any]:
        owner = self._string(params, "request_id")
        record = self.services.sessions.show(self._string(params, "session_id"))
        media = layer_for(self.settings.get()["layer"]).media
        offer = sdp_offer(params.get("sdp")) if media == "webrtc" else None
        with self._lock:
            old = self.store.by_request(owner)
            if old:
                if old["session_id"] != record.id:
                    raise InvalidUsageError("That request already opened a call with another chat.")
                return old
            if any(not c.stop.is_set() for c in self._connections.values()):
                raise refused("A voice call is already open.", "voice_busy")
            self._connections = {k: c for k, c in self._connections.items() if not c.stop.is_set()}
            config = self.settings.get()
            if not config["enabled"]:
                raise refused("Voice conversation is off in Settings → Conversation.", "voice_off")
            cap = config["daily_cap_usd"]
            if cap is not None and self.store.spent_since(self._day_start()) >= cap:
                raise refused(
                    f"Today's voice cap (US${cap:g}) is reached; "
                    "change it in Settings → Conversation.",
                    "voice_cap_reached",
                    cap=f"{cap:g}",
                )
            provider, secret = self._secret(config)
            language = config["language"]
            if language == "app":
                language = (
                    params.get("language") if params.get("language") in ("es", "en") else "es"
                )
            instructions = identity.instructions(self.services, record, language)
            if media != "webrtc":
                instructions += "\n\n" + RULES
            brain = self._brain(record, config)
            call = self.store.create(
                session_id=record.id,
                request_id=owner,
                layer=config["layer"],
                model=config["model"],
                voice=config["voice"],
                provider_id=provider.id,
                brain_model_id=brain.id if brain is not None else record.model_id,
            )
            connection = Connection(call["id"], owner, record.id, config, language)
            if brain is not None and brain.id != record.model_id:
                connection.previous_model = (record.provider_id, record.model_id)
                self._use_model(record.id, brain.provider_id, brain.id)
            busy = bool(self.turns and self.turns.has_active_turn(record.id))
            now = self.services.ctx.clock.now()
            connection.recalled_s = self._recalled(record.id, now)
            unhanded = self.store.unhanded(record.id, iso_utc(now - UNHANDED_S))
            notes = identity.opening_notes(
                self.services, record, busy=busy, autonomy=self.autonomy, unhanded=unhanded
            )
            history = identity.history(self.services, record, notes)
            self._connections[call["id"]] = connection
            connection.thread = threading.Thread(
                target=self._connect if media == "webrtc" else self._connect_relay,
                args=(connection, secret, offer, instructions, history),
                daemon=True,
                name="rinari-voice",
            )
            self._publish(call)
            connection.thread.start()
            return call

    def _recalled(self, session_id: str, now: float) -> float | None:
        """Seconds since this conversation's last call ended, if under RECALL_S."""
        last = self.store.last_ended(session_id)
        if not last or not last.get("ended_at"):
            return None
        try:
            ended = datetime.fromisoformat(str(last["ended_at"]).replace("Z", "+00:00"))
        except ValueError:
            return None
        since = now - ended.timestamp()
        return since if 0 <= since < RECALL_S else None

    def _brain(self, record: Any, config: dict[str, Any]) -> Any:
        """The model for the work of this call: the chat's, unless the user fixed one
        for voice in Settings → Conversation."""
        if not config["brain_model_id"]:
            return None
        from rinari.application.model_selection import selectable

        model = self.services.models.resolve(config["brain_model_id"])
        provider = self.services.providers.get(model.provider_id)
        return model if selectable(self.services.ctx, model, provider) else None

    def _use_model(self, session_id: str, provider_id: str, model_id: str) -> None:
        record = self.services.sessions.set_model(session_id, model_id, provider_id)
        self.emit(
            event(
                "session.model.changed",
                {
                    "session_id": record.id,
                    "provider_id": record.provider_id,
                    "model_id": record.model_id,
                },
            )
        )

    def _connect(
        self, c: Connection, secret: str, offer: str, instructions: str, history: list
    ) -> None:
        try:
            remote, answer = self.transport.open(
                secret,
                model=c.settings["model"],
                sdp=offer,
                instructions=instructions,
                voice=c.settings["voice"],
                history=history,
            )
            c.socket = self.transport.attach(secret, remote)
            with self._lock:
                c.answer = answer
                self._update(c.id, remote_id=remote)
            if c.stop.is_set():
                send(c.socket, {"type": "session.close"})
                return
            self._serve(c)
        except Exception as exc:
            self._failed(c, exc)
        finally:
            self._closed(c)

    def _connect_relay(
        self, c: Connection, secret: str, _offer: Any, instructions: str, history: list
    ) -> None:
        """ElevenLabs: the agent ready and signed; the app opens the WebSocket."""
        try:
            stored = self.services.ctx.config_repo.get_json(ELEVENLABS_AGENT)
            agent = self.elevenlabs.ensure_agent(secret, c.settings["model"], stored)
            try:
                url = self.elevenlabs.signed_url(secret, agent["agent_id"])
            except MissingAgent:
                # Deleted from the user's account: prepare it again, once.
                agent = self.elevenlabs.ensure_agent(secret, c.settings["model"], None)
                url = self.elevenlabs.signed_url(secret, agent["agent_id"])
            if agent != stored:
                self.services.ctx.config_repo.set_json(
                    ELEVENLABS_AGENT, agent, iso_utc(self.services.ctx.clock.now())
                )
            prompt = "\n\n".join(part for part in (instructions, history_text(history)) if part)
            override: dict[str, Any] = {
                "agent": {"prompt": {"prompt": prompt}, "language": c.language}
            }
            voice = c.settings.get("voice")
            if isinstance(voice, dict) and voice.get("id"):
                override["tts"] = {"voice_id": voice["id"]}
            with self._lock:
                c.socket = RelaySocket(self.emit, c.id)
                c.initiation = {
                    "type": "conversation_initiation_client_data",
                    "conversation_config_override": override,
                }
                c.answer = url
                self._publish(self.store.get(c.id))
            if c.stop.is_set():
                return
            self._serve(c)
        except MissingAgent:
            self._failed(c, VoiceTransportError("unexpected"))
        except Exception as exc:
            self._failed(c, exc)
        finally:
            self._closed(c)

    def _serve(self, c: Connection) -> None:
        """The life of a connected call: commands out, events in, the runtime pumped."""
        idle = float(c.settings.get("idle_hangup_seconds") or 120)
        while not c.stop.is_set():
            now = time.monotonic()
            if c.ready.is_set() and not c.close_at:
                if now - c.last_seen > HEARTBEAT_S:
                    self.hang_up(c, reason="app")
                elif now - c.last_activity > idle and not self._working(c):
                    self.hang_up(c, reason="idle")
            for _ in range(16):
                try:
                    command = c.commands.get_nowait()
                except queue.Empty:
                    break
                send(c.socket, command)
            if self.runtime is not None and c.ready.is_set() and not c.close_at:
                with self._lock:
                    self.runtime.pump(c)
            if not c.ready.is_set() and now - c.created > ESTABLISH_S:
                send(c.socket, {"type": "session.close"})
                raise VoiceTransportError("timeout")
            if c.close_at and now - c.close_at > CLOSING_S:
                self._update(c.id, state="interrupted", detail=FAILURES["final_usage"])
                break
            try:
                raw = c.socket.recv(timeout=0.2)
            except TimeoutError:
                continue
            data = json.loads(raw)
            if isinstance(data, dict):
                with self._lock:
                    self.receive(c, data)

    def _failed(self, c: Connection, exc: Exception) -> None:
        if not c.stop.is_set():
            detail = str(exc) if isinstance(exc, VoiceTransportError) else FAILURES["interrupted"]
            self._update(c.id, state="error", detail=detail)

    def _closed(self, c: Connection) -> None:
        c.stop.set()
        c.answer = None
        c.initiation = None
        if c.socket:
            with contextlib.suppress(Exception):
                c.socket.close()
        if self.store.get(c.id)["state"] in {"connecting", "active", "closing"}:
            self._update(c.id, state="interrupted", detail=FAILURES["no_usage"])
        self._finish(c)

    def _working(self, c: Connection) -> bool:
        """Work running or an approval waiting keeps the call open past the idle time."""
        if self.turns is None:
            return False
        if self.turns.has_active_turn(c.session_id):
            return True
        return any(
            a["session_id"] == c.session_id for a in self.turns.runtime_state()["pending_approvals"]
        )

    def receive(self, c: Connection, data: dict[str, Any]) -> None:
        event_id = data.get("event_id")
        if isinstance(event_id, str):
            # The control connection replays its last seconds on attach.
            if event_id in c.seen_events:
                return
            c.seen_events.add(event_id)
            if len(c.seen_events) > 4096:
                c.seen_events.clear()
        kind = data.get("type")
        if kind == "session.delegation.created":
            c.last_activity = time.monotonic()
            if self.runtime is not None and c.ready.is_set() and not c.close_at:
                self.runtime.delegate(c, data)
        # The reflected audio is dropped here, before anything is kept or logged.
        elif kind in {"session.input_transcript.delta", "session.output_transcript.delta"}:
            self._fragment(c, data, kind)
        elif kind == "session.started":
            remote = data.get("remote_id")
            if isinstance(remote, str) and remote:
                self._update(c.id, remote_id=remote)
        elif kind == "session.usage.updated":
            self._usage(c, data.get("usage"), final=False)
        elif kind == "session.closed":
            self._usage(c, data.get("usage"), final=True)
            self._update(c.id, state="closed", detail=str(data.get("reason") or "") or None)
            c.stop.set()
        elif kind == "error":
            # Provider payloads may quote the request: never forward them.
            self._update(c.id, state="error", detail=FAILURES["service"])
            c.stop.set()

    def _fragment(self, c: Connection, data: dict[str, Any], kind: str) -> None:
        text, event_id = data.get("delta"), data.get("event_id")
        if not isinstance(text, str) or not isinstance(event_id, str) or len(text) > 65536:
            return

        def stamp(key: str) -> float | None:
            value = data.get(key)
            return value if type(value) in (float, int) and math.isfinite(value) else None

        speaker = "user" if kind == "session.input_transcript.delta" else "assistant"
        fragment = self.store.fragment(
            c.id, event_id, speaker, text, stamp("start_ms"), stamp("end_ms")
        )
        if not fragment:
            return
        c.last_activity = time.monotonic()
        if speaker == "assistant" and fragment.get("end_ms") is not None:
            c.last_output_ms = max(c.last_output_ms, fragment["end_ms"])
        fragment["session_id"] = c.session_id
        self.emit(event("voice.transcript.updated", fragment))

    def _usage(self, c: Connection, usage: Any, *, final: bool) -> None:
        seconds = usage.get("seconds") if isinstance(usage, dict) else None
        if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
            return
        standby = usage.get("standby_seconds") if isinstance(usage, dict) else None
        standby = standby if type(standby) in (float, int) and standby >= 0 else 0.0
        spec = layer_for(c.settings["layer"])
        cost = spec.cost(max(0.0, seconds - standby), standby)
        self._update(
            c.id,
            usage={"seconds": seconds, "standby_seconds": standby, "final": final},
            cost_usd=cost,
        )
        self.emit(
            event(
                "voice.usage.updated",
                {"call_id": c.id, "seconds": seconds, "cost_usd": cost, "final": final},
            )
        )
        cap = c.settings.get("daily_cap_usd")
        if not final and cap is not None and self.store.spent_since(self._day_start()) >= cap:
            enqueue(
                c,
                {
                    "type": "session.instructions.append",
                    "delegation_id": None,
                    "content": "Today's voice budget is used up: say so in one short sentence.",
                },
            )
            self.hang_up(c, reason="cap")

    # -- the renderer's side ------------------------------------------------------

    def get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.store.get(self._string(params, "call_id"))

    def _owned(self, params: dict[str, Any]) -> Connection:
        call_id = self._string(params, "call_id")
        owner = self._string(params, "request_id")
        c = self._connections.get(call_id)
        if c is None or c.owner != owner:
            raise refused("Only the window that opened this call controls it.", "voice_not_owner")
        return c

    def signaling(self, params: dict[str, Any]) -> dict[str, Any]:
        """WebRTC: the SDP answer. The layer's own WebSocket: the signed URL and
        the first message, once ready (the URL is a credential for one call)."""
        with self._lock:
            c = self._owned(params)
            if c.initiation is not None:
                return {
                    "call": self.store.get(c.id),
                    "sdp": None,
                    "url": c.answer,
                    "initiation": c.initiation,
                }
            return {"call": self.store.get(c.id), "sdp": c.answer}

    def relay(self, params: dict[str, Any]) -> dict[str, Any]:
        """What the app's WebSocket heard, besides the audio."""
        with self._lock:
            c = self._owned(params)
            if not isinstance(c.socket, RelaySocket):
                raise InvalidUsageError("This call has no relayed connection.")
            if c.stop.is_set():
                raise refused("The call is no longer open.", "voice_ended")
            c.last_seen = time.monotonic()
            try:
                taken = c.socket.feed(params.get("events"))
            except ValueError:
                raise InvalidUsageError("Invalid relayed events.") from None
            return {"taken": taken}

    def client_ready(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            c = self._owned(params)
            if c.stop.is_set() or not c.answer:
                raise refused("The call is no longer connecting.", "voice_ended")
            if not c.ready.is_set():
                c.last_seen = c.last_activity = time.monotonic()
                c.ready.set()
                if c.recalled_s is not None:
                    # They hung up moments ago: the same talk goes on, no new hello.
                    greeting = (
                        f"The audio is ready. The owner called back {round(c.recalled_s)} "
                        "seconds after the last call ended: no greeting; pick up where you "
                        "left off in one short sentence."
                    )
                else:
                    greeting = (
                        "The audio is ready: greet the owner in one short sentence, in your "
                        "own way, fitting the local time of day."
                    )
                enqueue(
                    c,
                    {
                        "type": "session.instructions.append",
                        "delegation_id": None,
                        "content": greeting,
                    },
                )
            return self._update(c.id, state="active")

    def control(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            c = self._owned(params)
            action = params.get("action")
            if action == "heartbeat" and not c.stop.is_set():
                c.last_seen = time.monotonic()
                return self.store.get(c.id)
            if c.stop.is_set() or not c.ready.is_set():
                raise refused("The call is not connected.", "voice_ended")
            if action not in {"mute", "unmute", "language", "speech_ended", "cancel_work"}:
                raise InvalidUsageError("Unknown call control.")
            c.last_seen = c.last_activity = time.monotonic()
            if action == "speech_ended" and self.runtime is not None:
                return self.runtime.speech_ended(c)
            if action == "cancel_work" and self.runtime is not None:
                return self.runtime.cancel_work(c)
            if action == "language":
                language = params.get("language")
                if language not in ("es", "en"):
                    raise InvalidUsageError("Unknown language.")
                c.language = language
                enqueue(
                    c,
                    {
                        "type": "session.instructions.append",
                        "delegation_id": None,
                        "content": "Speak Spanish from now on."
                        if language == "es"
                        else "Speak English from now on.",
                    },
                )
            elif action in {"mute", "unmute"}:
                enqueue(c, {"type": f"session.input_audio.{action}"})
            return self.store.get(c.id)

    def hang_up_request(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self.hang_up(self._owned(params), reason="owner")

    def hang_up(self, c: Connection, *, reason: str) -> dict[str, Any]:
        with self._lock:
            if c.stop.is_set() or c.close_at:
                return self.store.get(c.id)
            c.close_at = time.monotonic()
            c.challenge = None
            c.answer = None
            if c.socket:
                enqueue(c, {"type": "session.close"})
                return self._update(c.id, state="closing", detail=reason)
            c.stop.set()
            return self._update(c.id, state="closed", detail=reason)

    # -- after a call ---------------------------------------------------------------

    def _finish(self, c: Connection) -> None:
        if c.previous_model is not None:
            # The model fixed for voice was the chat's only during the call.
            with contextlib.suppress(Exception):
                record = self.services.sessions.show(c.session_id)
                if record.model_id == self.store.get(c.id)["brain_model_id"]:
                    self._use_model(c.session_id, *c.previous_model)
        self._write_talk(c.session_id)

    def _write_talk(self, session_id: str) -> None:
        """What was said and not delegated becomes messages of the chat, so the
        chat remembers the conversation. Never while a turn holds the chat."""
        if self.turns is not None and self.turns.has_active_turn(session_id):
            self._unwritten.add(session_id)
            return
        self._unwritten.discard(session_id)
        with contextlib.suppress(Exception):
            self.store.materialize(session_id)

    def _turn_ended(self, frame: dict[str, Any]) -> None:
        name = frame.get("event") if isinstance(frame, dict) else None
        session_id = (frame.get("payload") or {}).get("session_id")
        if name in {"turn.completed", "turn.failed", "turn.cancelled", "turn.stopped"} and (
            session_id in self._unwritten
        ):
            # The turn lets go of the chat a moment after its end event.
            threading.Timer(1.0, self._write_talk, args=(session_id,)).start()

    def transcript(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self.services.sessions.show(self._string(params, "session_id"))
        cursor, limit = params.get("cursor", 0), params.get("limit", 100)
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise InvalidUsageError("Invalid transcript page.")
        return self.store.transcript(record.id, cursor, limit)

    def suggest_voice(self, params: dict[str, Any]) -> dict[str, Any]:
        """A voice description drafted from the Soul, for the user to edit."""
        from rinari.voice.suggest import suggest

        return suggest(self.services, params, refused)

    def _account_layer(self, params: dict[str, Any]) -> tuple[Any, str]:
        layer = params.get("layer") or self.settings.get()["layer"]
        spec = layer_for(layer if isinstance(layer, str) else "")
        if not spec.account_voices:
            raise InvalidUsageError(f"{spec.name} lists its own voices.")
        config = {**self.settings.get(), "layer": spec.id}
        found = self.settings.connections(spec.id)
        config["provider_id"] = found[0]["id"] if found else None
        _provider, secret = self._secret(config)
        return spec, secret

    def voices(self, params: dict[str, Any]) -> dict[str, Any]:
        """The voices of the user's library at the layer, with a sample to hear."""
        _spec, secret = self._account_layer(params)
        try:
            found = self.elevenlabs.voices(secret)
        except VoiceTransportError as exc:
            raise refused(str(exc), f"voice_{exc.reason}") from None
        self._previews = {v["id"]: v["preview_url"] for v in found if v.get("preview_url")}
        # The models it can speak with (for voice notes); a listing that fails leaves
        # the default.
        models: list[dict[str, str]] = []
        with contextlib.suppress(VoiceTransportError):
            models = self.elevenlabs.models(secret)
        return {
            "voices": [
                {
                    **{k: v for k, v in item.items() if k != "preview_url"},
                    "has_preview": bool(item.get("preview_url")),
                }
                for item in found
            ],
            "models": models,
        }

    def notes_test(self, params: dict[str, Any]) -> dict[str, Any]:
        """A short voice note with the settings as they are, to hear them before use."""
        from rinari.voice.speak import SpeakError, speak

        language = params.get("language")
        text = NOTE_SAMPLES.get(language if isinstance(language, str) else "", NOTE_SAMPLES["es"])
        try:
            said = speak(self.services, text)
        except SpeakError as exc:
            raise refused(exc.message, f"voice_note_{exc.code.lower()}") from None
        return {
            "mime": said["content_type"],
            "data": base64.b64encode(said["data"]).decode("ascii"),
            "voice": said["voice"],
            **({"note": said["note"]} if said.get("note") else {}),
        }

    def voice_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        voice_id = self._string(params, "voice_id", 64)
        if voice_id not in self._previews:
            self.voices(params)
        url = self._previews.get(voice_id)
        if not url:
            raise refused("That voice has no sample.", "voice_no_preview")
        try:
            mime, data = self.elevenlabs.preview(url)
        except VoiceTransportError as exc:
            raise refused(str(exc), f"voice_{exc.reason}") from None
        return {"mime": mime, "data": base64.b64encode(data).decode("ascii")}

    def design_voice(self, params: dict[str, Any]) -> dict[str, Any]:
        """A voice designed from the user's description (GPT-Live prompt-to-voice)."""
        name = self._string(params, "name", 80)
        prompt = self._string(params, "description", 2000)
        config = self.settings.get()
        if not layer_for(config["layer"]).designed_voices:
            raise InvalidUsageError("This voice layer has no designed voices.")
        _provider, secret = self._secret(config)
        try:
            return self.transport.design_voice(secret, name, prompt)
        except VoiceTransportError as exc:
            raise refused(str(exc), f"voice_{exc.reason}") from None

    def close(self) -> None:
        for c in list(self._connections.values()):
            with contextlib.suppress(Exception):
                self.hang_up(c, reason="engine")
        for c in list(self._connections.values()):
            if c.thread:
                c.thread.join(timeout=ESTABLISH_S + 1)
