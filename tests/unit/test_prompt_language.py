"""How the model is told which language to write in (rinari.prompts.language).

Found in real use with Claude Subscription and DeepSeek alike: with the app
and the prompt in English, the opening line before tool calls came out in
Spanish. The Soul's voice examples are Spanish first, and the latest turn the
model answered was a runtime note, not the owner. So the rule is said on
every call.

A word-list detector used to decide the language too. It read «Perfecto,
dale a todo» and «A / Apruebo» as English and had two Spanish summaries
rewritten in English (sessions of 2026-12-08 and 2026-12-09). Now the model
judges; only another alphabet is caught after the fact.
"""

from __future__ import annotations

from rinari.models.types import ChatMessage
from rinari.prompts.assembler import AssemblerContext, PromptAssembler
from rinari.prompts.language import LANGUAGE_NOTE
from rinari.runtime.agent import _foreign_script

SPANISH_SUMMARY = (
    "Los seis bloques (M0 a M6) ya están hechos y pasan en el juego en un jugador, pero el "
    "trabajo no está terminado: falta M7, el pase multijugador."
)
ENGLISH_SUMMARY = (
    "Blocks M0-M6 are done and pass in-game in single player, but the work isn't finished: "
    "M7, the multiplayer pass, is still open."
)


def test_every_call_says_how_to_judge_the_language():
    bundle = PromptAssembler().build(
        AssemblerContext(
            soul='Voice example: "Listo. Y sí, quedó bonito."',
            history=(ChatMessage.user("How many lines does README.md have?"),),
        )
    )
    # The same words every call: in the cached prompt, not a new turn-state note.
    assert LANGUAGE_NOTE in bundle.system_prompt
    assert LANGUAGE_NOTE not in bundle.turn_context


def test_the_note_names_no_language_and_says_short_replies_do_not_decide():
    assert "English" not in LANGUAGE_NOTE and "Spanish" not in LANGUAGE_NOTE
    assert "«A»" in LANGUAGE_NOTE and "earlier messages decide" in LANGUAGE_NOTE


def test_a_short_spanish_reply_never_gets_a_spanish_answer_rewritten():
    for reply in ("Perfecto, dale a todo", "A\nApruebo", "ok"):
        history = (
            ChatMessage.user("No no, 6 cosas para el toolbox"),
            ChatMessage.user(reply),
        )
        assert _foreign_script(history, SPANISH_SUMMARY) is False


def test_between_languages_of_one_alphabet_the_model_decides():
    history = (ChatMessage.user("What files are in this project and what do they do?"),)
    assert _foreign_script(history, SPANISH_SUMMARY) is False
    assert _foreign_script(history, ENGLISH_SUMMARY) is False
