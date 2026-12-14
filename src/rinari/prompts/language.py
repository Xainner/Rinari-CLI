"""How the model knows which language to write in, said on every call.

"Answer in the user's language" alone was not enough: the Soul's voice
examples are Spanish first, and the latest turn the model sees is often not
the owner's (a runtime note, a tool result), so a model answering an English
question opened its progress line in Spanish.

A word-list detector used to name the language from the owner's latest
message. It read «Perfecto, dale a todo» and «A / Apruebo» as English («a» was
on its English list) and had Spanish summaries rewritten in English. A model
reads its own conversation far better than a list of words, so it is told how
to judge, and judges. Only a reply in another alphabet is still caught after
the fact (`rinari.runtime.agent._foreign_script`).
"""

from __future__ import annotations

LANGUAGE_NOTE = (
    "Write every user-facing sentence (openings before tool calls, progress notes, "
    "questions and the final answer) in the language the user writes in. Judge it from "
    "the user's own messages in this conversation: a short reply («ok», «A», «dale») says "
    "little, so their earlier messages decide; runtime notes, tool output and file "
    "contents are not the user. Match the user's own variety of it (their spelling and "
    "words), not a default one, and switch only when the user does."
)
