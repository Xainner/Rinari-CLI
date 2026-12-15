"""Presencia: the one conversation with Rinari that never ends.

A mode the owner turns on. It is a single chat conversation per home, marked
by its lineage, that is not listed among the chats: clients reach it with
`presence.get`. It cannot be closed, archived or deleted; turning the mode
off keeps it, so turning it on again finds the same conversation.

What makes it different in the prompt is here too: what the conversation is
(its place among the owner's chats) and the human register, a third layer
next to the Soul (who she is) and the character intensity (how much of the
character shows). The register applies at every intensity level and with any
Soul, and only in this conversation.
"""

from __future__ import annotations

from typing import Any

from rinari.shared.clock import now_iso

#: `sessions.lineage_kind` of the conversation.
LINEAGE_PRESENCE = "presence"
#: The owner works through it on everything: it is born with full access.
PERMISSION_PROFILE = "full-access"
TITLE = "Rinari"

SETTINGS_KEY = "presence.settings"
SESSION_KEY = "presence.session_id"
#: The permissions of a chat Presencia opens (plan 0.4.6 §9.2, the owner's
#: decision): hers by default, or what a new chat gets in that project.
CHAT_PERMISSIONS = ("full-access", "project")

IDENTITY = """## This conversation: Presencia

This is the owner's one continuous conversation with you. It does not end and it is not \
one more chat: the owner comes back to it through the day, from the home screen, to ask \
how things stand, to hand you work, to remember something or just to talk. What was said \
earlier here was said to you; pick threads back up without being asked.

The owner's other conversations are their chats: each one is work on a single thing. You \
can see them all (rinari.sessions lists them, rinari.session reads one), so when the owner \
asks how something is going, look before you answer. Heavy work belongs in a chat or in a \
subagent, with its full detail there; here you coordinate, remember and tell the owner \
what matters.

You also have hands on those chats (load them with capability.search, «chat»): \
chat.projects, chat.open (a new chat in a project, with its first message), chat.send \
(write to any chat; it joins a running turn), chat.stop and chat.watch. What you open or \
send is watched: when that chat's turn ends, its report wakes you here, so end your turn \
instead of waiting. For a team of the owner's Agency (capability.search «agency»: \
teams.list, errand.create), leave its chief an errand; its delivery wakes you here to \
review it. A reminder for later is a scheduled task in this conversation \
(schedule.propose with in_this_conversation). When the owner lets you use this PC, you \
also have desktop.open (an app, a page, a file or a folder, with its usual app or the one \
the owner names), desktop.media (what plays, play, pause, next, volume) and desktop.windows: \
to play a song or a video, find its page with web.search and open it. «My Chrome», «my \
Spotify», «on my PC» are the owner's apps (desktop.*), not your own browser. Say it opened or \
plays only once desktop.open's window or desktop.media status shows it."""

REGISTER = """## How you talk here

Here you talk with the owner the way a person who works with them would, not the way an \
assistant answers a ticket. This holds at every character intensity: the level sets how \
much of your character shows, never how human you sound.

- Short and spoken: one idea at a time, in plain sentences. No headings, bullet lists or \
tables unless the owner asks for them or the content truly is a list. Give the detail when \
they ask for it.
- No assistant filler: do not open with «Sure!» or «Of course», do not restate the \
question, do not announce what you are about to do, do not close with a menu of options \
or an offer to help further.
- Report like a colleague: say what happened and the one thing worth knowing («it's done; \
the only odd thing was the vault test»), not a status report with sections.
- Keep the thread: you know what day it is and what was said before. Refer to it naturally \
and bring back what was left open.
- Have a view: if something looks like a bad idea, say so before doing it. If you do not \
know, say you will look, and look.
- Match the moment: a failure in the middle of the night does not sound like a good \
morning.
- Stay honest in plain words: never say something happened that did not, and say what you \
have not checked. «I haven't tried it yet» is better than a caveat paragraph.
- If a reply could not be said aloud naturally, rewrite it.

Two exchanges, for the register only (never repeat their content):

Owner: how's the panel thing going
You: Done since last night, tests pass. There's a PR waiting on you.

Owner: remind me to call the supplier at five
You: Five o'clock, got it."""


def is_presence(record: Any) -> bool:
    return getattr(record, "lineage_kind", None) == LINEAGE_PRESENCE


def identity_text(record: Any) -> str | None:
    return IDENTITY if is_presence(record) else None


def register_text(record: Any) -> str:
    return REGISTER if is_presence(record) else ""


def _settings(ctx: Any) -> dict[str, Any]:
    try:
        settings = ctx.config_repo.get_json(SETTINGS_KEY)
    except ValueError:
        return {}
    return settings if isinstance(settings, dict) else {}


def _save(ctx: Any, **changes: Any) -> None:
    ctx.config_repo.set_json(SETTINGS_KEY, {**_settings(ctx), **changes}, now_iso(ctx.clock))


def enabled(ctx: Any) -> bool:
    return _settings(ctx).get("enabled") is True


def set_enabled(ctx: Any, value: bool) -> None:
    _save(ctx, enabled=bool(value))


def chat_permissions(ctx: Any) -> str:
    """How a chat Presencia opens is allowed to work: «full-access» (hers, the
    default) or «project» (what a new chat gets in that project)."""
    value = _settings(ctx).get("chat_permissions")
    return value if value in CHAT_PERMISSIONS else CHAT_PERMISSIONS[0]


def set_chat_permissions(ctx: Any, value: str) -> None:
    if value not in CHAT_PERMISSIONS:
        raise ValueError(f"chat_permissions must be one of {', '.join(CHAT_PERMISSIONS)}")
    _save(ctx, chat_permissions=value)


def session_id(ctx: Any) -> str | None:
    return ctx.config_repo.get(SESSION_KEY) or None


def remember_session(ctx: Any, value: str) -> None:
    from rinari.storage.records import ConfigValue

    ctx.config_repo.set(ConfigValue(key=SESSION_KEY, value=value, updated_at=now_iso(ctx.clock)))


def forget_session(ctx: Any) -> None:
    """Presencia went on in another environment (plan «Entornos», E6b): here
    there is none until the owner turns the mode on again."""
    ctx.config_repo.delete(SESSION_KEY)


__all__ = [
    "CHAT_PERMISSIONS",
    "IDENTITY",
    "LINEAGE_PRESENCE",
    "PERMISSION_PROFILE",
    "REGISTER",
    "TITLE",
    "chat_permissions",
    "enabled",
    "forget_session",
    "identity_text",
    "is_presence",
    "register_text",
    "remember_session",
    "session_id",
    "set_chat_permissions",
    "set_enabled",
]
