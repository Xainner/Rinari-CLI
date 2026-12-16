"""«Rinari atiende tus mensajes» (plan 0.4.6 §11.2): what Presencia watches and
how she answers, kept in her settings (`presence.settings`, key `messages`).

- **Inboxes** are where messages come in. A `browser` inbox is a page of a web
  messenger kept open in her browser: the page's title counter («(3) …») says
  cheaply that something came in, with no code per site. A `connector` inbox
  repeats one tool of a connector the owner has, without a model, and wakes
  her only when its result changes; it works wherever she lives.
- **Rules** say what she does with a person, a group or a whole inbox:
  nothing, tell the owner, propose a reply for the owner to approve, or reply
  on her own. Instructions are optional («formal», «prices from precios.md»);
  a rule can lapse («until 18:00», the away mode).
- Whoever has no rule gets `unknown`: nothing by default; «judge» lets her
  decide whether it is worth telling the owner.

Generic on purpose: nothing names a site, a person or the owner.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from rinari import presence

MODES = ("nothing", "notify", "propose", "auto")
UNKNOWN = ("nothing", "judge")
KINDS = ("browser", "connector")
MAX_INBOXES = 12
MAX_RULES = 200
MAX_IN_ROW = (1, 2, 3, 5, 10)
DEFAULT_MAX_IN_ROW = 3
EVERY_MINUTES = (5, 10, 15, 30, 60)
NAME_CHARS = 60
WHO_CHARS = 120
INSTRUCTIONS_CHARS = 600

DEFAULTS: dict[str, Any] = {
    "inboxes": [],
    "rules": [],
    "unknown": "nothing",
    "max_in_row": DEFAULT_MAX_IN_ROW,
}


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _text(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _url(value: Any) -> str | None:
    text = str(value or "").strip()
    parsed = urlparse(text)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        return None
    return text[:500]


def _iso(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return text


def _inbox(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    kind = value.get("kind") if value.get("kind") in KINDS else "browser"
    name = _text(value.get("name"), NAME_CHARS)
    item: dict[str, Any] = {
        "id": str(value.get("id") or "") or _new_id("inb"),
        "kind": kind,
        "name": name,
        "enabled": value.get("enabled") is not False,
    }
    if kind == "browser":
        url = _url(value.get("url"))
        if url is None:
            return None
        item["url"] = url
        item["name"] = name or (urlparse(url).hostname or url)
        return item
    server = _text(value.get("server"), 120)
    tool = _text(value.get("tool"), 120)
    if not server or not tool:
        return None
    arguments = value.get("arguments")
    every = value.get("every_minutes")
    item.update(
        server=server,
        tool=tool,
        arguments=arguments if isinstance(arguments, dict) else {},
        every_minutes=every if every in EVERY_MINUTES else 15,
    )
    item["name"] = name or f"{server} · {tool}"
    return item


def _rule(value: Any, inbox_ids: set[str]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    who = _text(value.get("who"), WHO_CHARS)
    mode = value.get("mode")
    if not who or mode not in MODES:
        return None
    inbox_id = value.get("inbox_id") or None
    if inbox_id is not None and inbox_id not in inbox_ids:
        return None
    return {
        "id": str(value.get("id") or "") or _new_id("rul"),
        "who": who,
        "group": value.get("group") is True,
        "inbox_id": inbox_id,
        "mode": mode,
        "instructions": _text(value.get("instructions"), INSTRUCTIONS_CHARS),
        "until": _iso(value.get("until")),
    }


def messages(ctx: Any) -> dict[str, Any]:
    """The settings, with the defaults for what was never set."""
    stored = presence._settings(ctx).get("messages")
    stored = stored if isinstance(stored, dict) else {}
    inboxes = [item for item in map(_inbox, stored.get("inboxes") or []) if item]
    ids = {item["id"] for item in inboxes}
    rules = [item for item in (_rule(rule, ids) for rule in stored.get("rules") or []) if item]
    max_in_row = stored.get("max_in_row")
    return {
        "inboxes": inboxes[:MAX_INBOXES],
        "rules": rules[:MAX_RULES],
        "unknown": stored.get("unknown") if stored.get("unknown") in UNKNOWN else "nothing",
        "max_in_row": max_in_row if max_in_row in MAX_IN_ROW else DEFAULT_MAX_IN_ROW,
    }


def set_messages(ctx: Any, changes: dict[str, Any]) -> dict[str, Any]:
    """Replace some of the settings: `inboxes` and `rules` as whole lists (the
    settings screen sends what it shows), `unknown`, `max_in_row`. An inbox or
    rule that does not hold up is refused, not dropped in silence."""
    unknown = sorted(set(changes) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"Unknown messages setting: {', '.join(unknown)}.")
    current = messages(ctx)
    if "inboxes" in changes:
        raw = changes["inboxes"]
        if not isinstance(raw, list) or len(raw) > MAX_INBOXES:
            raise ValueError(f"inboxes must be a list of up to {MAX_INBOXES}.")
        inboxes = []
        for value in raw:
            item = _inbox(value)
            if item is None:
                raise ValueError(
                    "Each inbox needs a page (kind browser, an http or https url) or a "
                    "connector tool (kind connector, server and tool)."
                )
            inboxes.append(item)
        current["inboxes"] = inboxes
        ids = {item["id"] for item in inboxes}
        # A rule of a removed inbox goes with it.
        current["rules"] = [r for r in current["rules"] if r["inbox_id"] in (None, *ids)]
    if "rules" in changes:
        raw = changes["rules"]
        if not isinstance(raw, list) or len(raw) > MAX_RULES:
            raise ValueError(f"rules must be a list of up to {MAX_RULES}.")
        ids = {item["id"] for item in current["inboxes"]}
        rules = []
        for value in raw:
            item = _rule(value, ids)
            if item is None:
                raise ValueError(
                    "Each rule needs who (a person, a group or *), a mode ("
                    + ", ".join(MODES)
                    + ") and, if it names an inbox, one that exists."
                )
            rules.append(item)
        current["rules"] = rules
    if "unknown" in changes:
        if changes["unknown"] not in UNKNOWN:
            raise ValueError(f"unknown must be one of {', '.join(UNKNOWN)}.")
        current["unknown"] = changes["unknown"]
    if "max_in_row" in changes:
        if changes["max_in_row"] not in MAX_IN_ROW:
            raise ValueError(f"max_in_row must be one of {', '.join(str(n) for n in MAX_IN_ROW)}.")
        current["max_in_row"] = changes["max_in_row"]
    presence._save(ctx, messages=current)
    return current


def inbox(settings: dict[str, Any], inbox_id: str) -> dict[str, Any] | None:
    return next((item for item in settings["inboxes"] if item["id"] == inbox_id), None)


def _fold(text: str) -> str:
    import unicodedata

    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in folded if not unicodedata.combining(ch)).strip()


def live_rules(settings: dict[str, Any], now_iso: str) -> list[dict[str, Any]]:
    """The rules that still hold (a lapsed «until» no longer does)."""
    now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    live = []
    for rule in settings["rules"]:
        until = rule.get("until")
        if until:
            try:
                end = datetime.fromisoformat(until.replace("Z", "+00:00"))
            except ValueError:
                continue
            if end.tzinfo is None:
                end = end.replace(tzinfo=now.tzinfo)
            if end <= now:
                continue
        live.append(rule)
    return live


def rule_for(
    settings: dict[str, Any], inbox_id: str, who: str, now_iso: str, *, group: bool = False
) -> dict[str, Any] | None:
    """The rule for someone in an inbox: the inbox's own rule before one for
    every inbox, a person's or group's before «*» (everyone). A group is
    answered only by a rule that names it (never by «*»)."""
    name = _fold(who)
    rules = [r for r in live_rules(settings, now_iso) if r["inbox_id"] in (None, inbox_id)]
    rules.sort(key=lambda r: 0 if r["inbox_id"] == inbox_id else 1)
    for rule in rules:
        if rule["who"] != "*" and _fold(rule["who"]) == name and rule["group"] == group:
            return rule
    if group:
        return None
    return next((rule for rule in rules if rule["who"] == "*"), None)


def watches(settings: dict[str, Any], inbox_id: str, now_iso: str) -> bool:
    """Whether a new message in this inbox is worth waking her: some rule
    could do something with it, or she decides about strangers."""
    if settings["unknown"] == "judge":
        return True
    return any(
        rule["mode"] != "nothing" and rule["inbox_id"] in (None, inbox_id)
        for rule in live_rules(settings, now_iso)
    )


COUNTER = re.compile(r"\((\d{1,4})\+?\)")


def unread_count(title: str) -> int:
    """The unread counter a web messenger puts in its title («(3) WhatsApp»,
    «Inbox (12) - …», «(99+) Discord»); 0 without one."""
    match = COUNTER.search(str(title or ""))
    return int(match.group(1)) if match else 0


__all__ = [
    "DEFAULTS",
    "KINDS",
    "MODES",
    "UNKNOWN",
    "inbox",
    "live_rules",
    "messages",
    "rule_for",
    "set_messages",
    "unread_count",
    "watches",
]
