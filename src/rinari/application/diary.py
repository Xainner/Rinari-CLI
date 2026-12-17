"""The diary: what happened each day (plan 0.4.6 §11.1, idea-presencia «Diario»).

«¿Qué hicimos el martes?», «¿cuándo desplegamos la 0.4.5?». A day's entry is
built from what the conversations recorded (each turn: what was asked and how
it ended) and from what Presencia did on her own. Nothing is invented and no
model is called: the model tells it in its own words. A past day is kept once
it is read, or when Presencia starts her first turn of a new day, so the entry
outlives the chats it names. Today is always read live.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from rinari.shared.clock import iso_utc

#: Longest span read at once, and the default span of a search.
MAX_DAYS = 31
SEARCH_DAYS = 31
ASK_CHARS = 200
ANSWER_CHARS = 280
TURNS_PER_CHAT = 8
MAX_CHATS = 40
TERMINAL = {"turn.completed": "answered", "turn.failed": "failed", "turn.cancelled": "stopped"}
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _short(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def today(ctx: Any) -> date:
    return datetime.fromtimestamp(ctx.clock.now()).astimezone().date()


def parse_day(value: Any, ctx: Any) -> date:
    """`YYYY-MM-DD`, `today` or `yesterday`; anything else is a ValueError."""
    text = str(value or "").strip().lower()
    if text in ("", "today", "hoy"):
        return today(ctx)
    if text in ("yesterday", "ayer"):
        return today(ctx) - timedelta(days=1)
    if not _DAY.match(text):
        raise ValueError("day must be YYYY-MM-DD, 'today' or 'yesterday'")
    return date.fromisoformat(text)


def _bounds(day: date) -> tuple[str, str]:
    start = datetime(day.year, day.month, day.day).astimezone()
    end = datetime.combine(day + timedelta(days=1), datetime.min.time()).astimezone()
    return iso_utc(start.timestamp()), iso_utc(end.timestamp())


def _clock(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return moment.strftime("%H:%M")


def _who(payload: dict[str, Any]) -> str:
    """Who asked: the owner, Rinari on her own, a schedule or another chat."""
    origin = payload.get("origin") if isinstance(payload.get("origin"), dict) else {}
    source = str(origin.get("source") or origin.get("kind") or "")
    if source in ("", "user"):
        return "owner"
    if source in ("autonomy", "presence"):
        return "rinari"
    if source in ("schedule", "clock"):
        return "schedule"
    return source


def build(ctx: Any, day: date) -> dict[str, Any]:
    """What the day's conversations recorded, from the events."""
    start, end = _bounds(day)
    rows = ctx.db.query(
        "SELECT e.session_id, e.type, e.payload_json, e.created_at, s.title, s.kind, "
        "s.lineage_kind, p.canonical_root FROM session_events e "
        "JOIN sessions s ON s.id = e.session_id "
        "LEFT JOIN projects p ON p.id = s.project_id "
        "WHERE e.type IN ('turn.started', 'turn.completed', 'turn.failed', 'turn.cancelled') "
        "AND e.created_at >= ? AND e.created_at < ? AND s.parent_session_id IS NULL "
        "ORDER BY e.created_at, e.seq",
        [start, end],
    )
    chats: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            payload = {}
        chat = chats.get(row["session_id"])
        if chat is None:
            if len(chats) >= MAX_CHATS:
                continue
            chat = chats[row["session_id"]] = {
                "session_id": row["session_id"],
                "title": _short(row["title"], 120) or None,
                "presence": row["lineage_kind"] == "presence",
                "project": Path(row["canonical_root"]).name if row["canonical_root"] else None,
                "turns": 0,
                "moments": [],
            }
        if row["type"] == "turn.started":
            chat["turns"] += 1
            if len(chat["moments"]) < TURNS_PER_CHAT:
                chat["moments"].append(
                    {
                        "at": _clock(row["created_at"]),
                        "who": _who(payload),
                        "asked": _short(payload.get("message"), ASK_CHARS),
                    }
                )
            continue
        open_moment = next((m for m in reversed(chat["moments"]) if "ended" not in m), None)
        if open_moment is not None:
            open_moment["ended"] = TERMINAL[row["type"]]
            answer = _short(payload.get("content"), ANSWER_CHARS)
            if answer:
                open_moment["answer"] = answer
    for chat in chats.values():
        if chat["turns"] > len(chat["moments"]):
            chat["more_turns"] = chat["turns"] - len(chat["moments"])
    alone = [
        {
            "at": _clock(row["started_at"]),
            "why": _short(row["reason"], ASK_CHARS),
            "did": _short(row["summary"], ANSWER_CHARS),
        }
        for row in ctx.db.query(
            "SELECT started_at, reason, summary FROM presence_actions "
            "WHERE started_at >= ? AND started_at < ? ORDER BY started_at LIMIT 30",
            [start, end],
        )
    ]
    return {
        "day": day.isoformat(),
        "weekday": day.strftime("%A"),
        "chats": list(chats.values()),
        "alone": alone,
    }


def entry(ctx: Any, day: date) -> dict[str, Any]:
    """The day's entry: today live, a past day as it was kept (kept now if not yet)."""
    if day >= today(ctx):
        return {**build(ctx, day), "kept": False}
    row = ctx.db.query_one("SELECT entry_json FROM presence_diary WHERE day = ?", [day.isoformat()])
    if row is not None:
        try:
            return {**json.loads(row["entry_json"]), "kept": True}
        except ValueError:
            pass
    value = build(ctx, day)
    if value["chats"] or value["alone"]:
        ctx.db.execute(
            "INSERT OR REPLACE INTO presence_diary(day, entry_json, created_at) VALUES (?, ?, ?)",
            [day.isoformat(), json.dumps(value, ensure_ascii=False), iso_utc(ctx.clock.now())],
        )
    return {**value, "kept": True}


def keep_yesterday(ctx: Any) -> None:
    """Keep yesterday's entry if it is not kept yet (Presencia's first turn of a day)."""
    yesterday = today(ctx) - timedelta(days=1)
    if ctx.db.query_one("SELECT 1 AS x FROM presence_diary WHERE day = ?", [yesterday.isoformat()]):
        return
    entry(ctx, yesterday)


def _matches(value: dict[str, Any], needle: str) -> list[dict[str, Any]]:
    found = []
    for chat in value["chats"]:
        title = (chat.get("title") or "").lower()
        for moment in chat["moments"]:
            text = f"{moment.get('asked', '')} {moment.get('answer', '')}".lower()
            if needle in text or needle in title:
                found.append(
                    {"chat": chat.get("title"), "session_id": chat["session_id"], **moment}
                )
    for item in value["alone"]:
        if needle in f"{item['why']} {item['did']}".lower():
            found.append({"chat": "Rinari (on her own)", **item})
    return found


def read(
    ctx: Any,
    *,
    day: Any = None,
    until: Any = None,
    query: Any = None,
) -> dict[str, Any]:
    """One day, a span of days (`day` to `until`), or the days where `query` appears."""
    needle = " ".join(str(query or "").split()).lower()
    if needle:
        last = parse_day(until or day or "today", ctx)
        first = parse_day(day, ctx) if day and until else last - timedelta(days=SEARCH_DAYS - 1)
    else:
        first = parse_day(day, ctx)
        last = parse_day(until, ctx) if until else first
    if last < first:
        first, last = last, first
    if (last - first).days >= MAX_DAYS:
        raise ValueError(f"at most {MAX_DAYS} days at once")
    if last > today(ctx):
        last = today(ctx)
    days = []
    current = last
    while current >= first:
        value = entry(ctx, current)
        if needle:
            found = _matches(value, needle)
            if found:
                days.append({"day": value["day"], "weekday": value["weekday"], "found": found})
        elif value["chats"] or value["alone"] or first == last:
            days.append(value)
        current -= timedelta(days=1)
    return {
        "today": today(ctx).isoformat(),
        "from": first.isoformat(),
        "to": last.isoformat(),
        **({"query": needle} if needle else {}),
        "days": days,
    }
