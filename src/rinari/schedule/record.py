"""What a run did and where its result got to, each said on its own.

A run's `status` is how its work ended. Beside it are kept what it went through
(`phases`), what its turn left (`files`, `verification`, `left`) and, for each place
its result has to reach, how that went (`deliveries`): a report nobody received is not
one that was never made, and sending it again is not making it again.

A run from before 0.4.6 kept none of this. What it did not write down is said as not
known (a result with somewhere to go: `unknown`), never guessed.
"""

from __future__ import annotations

from pathlib import PurePath
from typing import Any

#: The reason of a run that did its work and whose result did not reach its office or
#: teammate; and what follows when it is there, but woke nobody.
NOT_DELIVERED = "not delivered: "
POSTED = "posted, but not woken: "

#: How a run's result got to one destination, the worst first: `pending` is not tried yet
#: or being tried; `unknown` went out and got no answer, so it may be there.
DELIVERY_STATES = ("failed", "unknown", "pending", "delivered")
#: The result had nowhere to go, or there was none.
NOT_NEEDED = "not_needed"

#: How a flow's own run goes, in the words of a phase. Gone with its team: only that
#: it was started is known.
_FLOW = {"running": "running", "done": "completed", "cancelled": "cancelled"}

#: The most a run's whole result is kept with. Over it, it is cut and says so.
RESULT_CHARS = 200_000
#: The most a run is given of what the last one made (`recap`), and how many of its
#: files and open points.
RECAP_CHARS = 4_000
RECAP_ITEMS = 5
MAX_FILES = 50
MAX_REASONS = 20


def targets(task: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Where a run's result has to go: each place with the name it has in that run.

    As the task says it now: changed later, a run already made keeps its own."""
    found: list[tuple[str, dict[str, Any]]] = []
    spec = task.get("tool") or {}
    if task.get("kind") == "tool" and spec.get("on_result") == "deliver":
        send = spec["deliver"]
        found.append(
            (
                f"connector:{send['server']}/{send['tool']}",
                {
                    "kind": "connector",
                    "server": send["server"],
                    "tool": send["tool"],
                    "arguments": send.get("arguments") or {},
                },
            )
        )
    to = task.get("deliver_to")
    if to:
        whom = f":{to.get('agent_id')}" if to.get("kind") == "agent" else ""
        found.append((f"{to.get('kind')}:{to.get('team_id')}{whom}", dict(to)))
    return found


# -- what a turn leaves, as its events say it ----------------------------------------


def notice(facts: dict[str, Any], name: str, payload: dict[str, Any]) -> None:
    """Add to `facts` what one event of a run's turn says of what it leaves."""
    if name == "turn.changes.completed":
        for row in payload.get("files") or []:
            if isinstance(row, dict) and row.get("path"):
                path = str(row.get("absolute_path") or row["path"])
                _file(facts, path, name=PurePath(path).name, change=row.get("kind"))
    elif name == "file.presented":
        for item in payload.get("items") or []:
            where = item.get("path") or item.get("url") if isinstance(item, dict) else None
            if where:
                _file(facts, str(where), name=item.get("name"), shown=True, uri=item.get("uri"))
    elif name == "verification.completed":
        facts["verification"] = {
            "outcome": payload.get("outcome"),
            "reasons": [str(reason)[:300] for reason in payload.get("reasons") or []][:MAX_REASONS],
        }
    elif name == "model.content.completed" and payload.get("output_kind") == "final":
        facts["left"] = [
            {"what": str(item.get("what") or ""), "why": str(item.get("why") or "")}
            for item in payload.get("left") or []
            if isinstance(item, dict)
        ]


def _file(facts: dict[str, Any], where: str, **said: Any) -> None:
    files = facts.setdefault("files", {})
    known = files.setdefault(where, {"path": where, "name": None, "change": None, "shown": False})
    known.update({key: value for key, value in said.items() if value is not None})


def left_by(facts: dict[str, Any]) -> dict[str, Any]:
    """The facts of a turn that ended, as its run keeps them."""
    kept = {key: facts[key] for key in ("verification", "left") if facts.get(key)}
    files = list((facts.get("files") or {}).values())
    if files:
        # What it showed is what it was for: the last to be left out.
        files.sort(key=lambda item: not item["shown"])
        kept["files"], kept["files_total"] = files[:MAX_FILES], len(files)
    return kept


# -- phases ----------------------------------------------------------------------------


def phase(record: dict[str, Any], kind: str, status: str, at: float, **facts: Any) -> None:
    """Open a phase of a run, or say how the one of that kind that is open ended."""
    phases = record.setdefault("phases", [])
    current = phases[-1] if phases else None
    if current is None or current["kind"] != kind or current["status"] != "running":
        current = {"kind": kind, "started_at": at}
        phases.append(current)
    current["status"] = status
    if status != "running":
        current["finished_at"] = at
    current.update({key: value for key, value in facts.items() if value is not None})


def close(record: dict[str, Any], status: str, reason: str | None, at: float) -> None:
    """What a run was still doing when it ended, ended as it did."""
    for item in record.get("phases") or []:
        if item["status"] == "running":
            item.update(status=status, finished_at=at, **({"reason": reason} if reason else {}))


def trouble(record: dict[str, Any]) -> str | None:
    """What went wrong before a run ended well: a command that failed and Rinari looked
    into is still a command that failed. None when every phase went well."""
    for item in record.get("phases") or []:
        if item["status"] in ("failed", "blocked"):
            return str(item.get("reason") or item["status"])
    return None


def recap(run: dict[str, Any], text: str) -> str:
    """What a run made, for the next one of its task to go on from: its files and its
    answer, which ends with what it left open. Cut, that is said before it."""
    record, text = run.get("record") or {}, text.strip()
    lines = [
        f"File ({item['change'] or 'shown'}): {item['path']}"[:300]
        for item in (record.get("files") or [])[:RECAP_ITEMS]
    ]
    if len("\n".join([*lines, text])) <= RECAP_CHARS:
        return "\n".join([*lines, text])
    lines += [
        f"Left open: {item['what']} ({item['why']})"[:300]
        for item in (record.get("left") or [])[:RECAP_ITEMS]
    ]
    room = RECAP_CHARS - len("\n".join(lines))
    return "\n".join([*lines, text[:room], f"[cut: {len(text) - room} characters more]"])


# -- reading a run ---------------------------------------------------------------------


def delivery_of(
    run: dict[str, Any], task: dict[str, Any] | None, sent: list[dict[str, Any]]
) -> str:
    """How a run's result got where it had to go: the worst of its destinations."""
    states = {row["status"] for row in sent}
    for state in DELIVERY_STATES:
        if state in states:
            return state
    if run["record"] is None and run["status"] == "completed" and task and targets(task):
        # From before its deliveries were kept: only the ones that failed said so.
        reason = run.get("reason") or ""
        if reason.startswith(NOT_DELIVERED + POSTED):
            return "delivered"
        return "failed" if reason.startswith(NOT_DELIVERED) else "unknown"
    return NOT_NEEDED


def view(
    run: dict[str, Any],
    task: dict[str, Any] | None,
    sent: list[dict[str, Any]],
    flow_status: Any = lambda run_id: None,
) -> dict[str, Any]:
    """A run as clients read it."""
    record = run["record"] or {}
    phases = [dict(item) for item in record.get("phases") or []]
    for item in phases:
        if item["kind"] == "flow" and item["status"] == "started":
            # Its scheduled run ended by starting it: how it goes is the flow's to say.
            item["status"] = _FLOW.get(flow_status(item.get("flow_run_id")), "started")
    return {
        **{key: value for key, value in run.items() if key != "record"},
        "phases": phases,
        "summary_cut": record.get("summary_cut", False) if run["record"] is not None else None,
        "files": record.get("files") or [],
        "files_total": record.get("files_total") or 0,
        "verification": record.get("verification"),
        "left": record.get("left") or [],
        "delivery": delivery_of(run, task, sent),
        "deliveries": [_sent(row) for row in sent],
    }


def _sent(row: dict[str, Any]) -> dict[str, Any]:
    target = row["target"]
    return {
        "destination": row["destination"],
        "kind": target.get("kind"),
        # What a connector is given is the task's own (its arguments), not repeated here.
        **{
            key: target[key] for key in ("team_id", "agent_id", "server", "tool") if target.get(key)
        },
        **{key: row[key] for key in ("status", "attempts", "reason", "receipt")},
        "attempted_at": row["attempted_at"],
        "delivered_at": row["delivered_at"],
    }
