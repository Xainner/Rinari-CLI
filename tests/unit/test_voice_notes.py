# ruff: noqa: F811 - the turn fixtures are imported by name
"""Voice notes are heard when they arrive (plan 0.4.6 §11.1)."""

from __future__ import annotations

from types import SimpleNamespace

from rinari.artifacts.voice_notes import UNHEARD, listen_to_voice_notes, mark_voice_notes
from rinari.cli import agent_runtime
from rinari.models.types import ModelResponse, StopReason
from rinari.speech import SpeechError
from tests.unit.test_engine_turns import (  # noqa: F401 - fixtures
    FakeModel,
    GatedModel,
    _answer,
    _collect_until,
    _create_chat,
    _req,
    server,
    services,
)

OGG = b"OggS\x00\x02" + b"\x00" * 8 + b"\x12\x34OpusHead" + b"\x00" * 30


class Ears:
    def __init__(self, text: str = "Llego tarde, guárdame la cena.", error=None) -> None:
        self.text, self.error, self.heard = text, error, []

    def transcribe_file(self, path, *, language=None, timestamps=False):
        self.heard.append(path)
        if self.error is not None:
            raise self.error
        return {"text": f"  {self.text} \n", "language": "es"}


def _start(server, session_id, tmp_path, **extra):
    note = tmp_path / "nota.oga"
    note.write_bytes(OGG)
    attachment = {"id": "telegram-1", "path": str(note), "name": note.name, **extra}
    started = server.handle_line(
        _req(
            "vn-t",
            "session.turn.start",
            {"session_id": session_id, "message": "(nota de voz)", "attachments": [attachment]},
        )
    )
    assert started is not None and started["ok"], started
    _collect_until(server, session_id)


def _sent(fake) -> str:
    return "\n".join(m.content or "" for m in fake.requests[0].messages)


def test_a_voice_note_reaches_the_model_already_heard(server, tmp_path, monkeypatch) -> None:
    ears = Ears()
    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_speech_service", lambda services: ears)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    session_id = _create_chat(server, tmp_path, tag="vn")
    _start(server, session_id, tmp_path, voice=True)

    sent = _sent(fake)
    assert "Llego tarde, guárdame la cena." in sent
    assert "a voice note: what it says is below" in sent
    assert "⟦voice-note:" not in sent
    assert len(ears.heard) == 1 and ears.heard[0].is_file()
    # The chat keeps what the owner sent; the words are the model's copy.
    history = server.handle_line(_req("vn-h", "session.history", {"ref": session_id}))
    assert history is not None and history["ok"], history
    shown = str(history["result"])
    assert "(nota de voz)" in shown and "Llego tarde" not in shown


def test_an_audio_file_that_is_not_a_voice_note_waits_for_the_model(
    server, tmp_path, monkeypatch
) -> None:
    ears = Ears()
    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_speech_service", lambda services: ears)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    session_id = _create_chat(server, tmp_path, tag="vf")
    _start(server, session_id, tmp_path)

    assert ears.heard == []
    assert "audio.transcribe listens to it" in _sent(fake)


def test_a_voice_note_that_cannot_be_heard_still_reaches_the_model(
    server, tmp_path, monkeypatch
) -> None:
    ears = Ears(error=SpeechError("NOT_INSTALLED", "not installed"))
    fake = FakeModel(scripted=[_answer()])
    monkeypatch.setattr(agent_runtime, "_speech_service", lambda services: ears)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    session_id = _create_chat(server, tmp_path, tag="vx")
    _start(server, session_id, tmp_path, voice=True)

    sent = _sent(fake)
    assert UNHEARD in sent and "⟦voice-note:" not in sent


def test_a_voice_note_sent_while_she_works_is_heard_by_her_turn(
    server, tmp_path, monkeypatch
) -> None:
    import threading

    ears = Ears(text="Y que no se te olvide el pan.")
    gate = threading.Event()
    fake = GatedModel(
        [
            ModelResponse(content="Primera", stop_reason=StopReason.END_TURN),
            ModelResponse(content="Con pan", stop_reason=StopReason.END_TURN),
        ],
        gate,
    )
    monkeypatch.setattr(agent_runtime, "_speech_service", lambda services: ears)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    sid = _create_chat(server, tmp_path, tag="vs")
    assert server.handle_line(
        _req("vs-t", "session.turn.start", {"session_id": sid, "message": "haz la lista"})
    )["ok"]
    assert fake.entered.wait(10)
    note = tmp_path / "otra.oga"
    note.write_bytes(OGG)
    steered = server.handle_line(
        _req(
            "vs-s",
            "session.turn.steer",
            {
                "session_id": sid,
                "message": "",
                "attachments": [{"path": str(note), "name": note.name, "voice": True}],
            },
        )
    )
    assert steered is not None and steered["ok"], steered
    # Not heard on the request thread: the turn hears it when it reads it.
    assert ears.heard == []
    gate.set()
    _collect_until(server, sid)
    second = "\n".join(m.content or "" for m in fake.requests[1].messages)
    assert "Y que no se te olvide el pan." in second and "\u27e6voice-note:" not in second
    assert len(ears.heard) == 1


def test_only_voice_notes_of_this_conversation_are_heard() -> None:
    ears = Ears()
    store = SimpleNamespace(
        meta=lambda uri: SimpleNamespace(storage_path="x"),
        _storage_path=lambda path: path,
    )
    message = "⟦voice-note:artifact://ses_other/a/nota.oga⟧"
    assert listen_to_voice_notes(store, ears, "ses_mine", message) == UNHEARD
    assert ears.heard == []
    mine = "⟦voice-note:artifact://ses_mine/a/nota.oga⟧"
    assert "guárdame la cena" in listen_to_voice_notes(store, ears, "ses_mine", mine)
    assert listen_to_voice_notes(store, None, "ses_mine", mine) == UNHEARD


def test_a_long_voice_note_is_left_to_the_model() -> None:
    ready = SimpleNamespace(
        kind="audio",
        options={"duration_s": 3600.0},
        source=SimpleNamespace(uri=lambda: "artifact://s/a"),
    )
    assert mark_voice_notes([{"voice": True}], [ready]) == [ready]
