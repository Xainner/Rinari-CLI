"""`rinari metrics approvals`: how often it asked, by rule code and count only."""

from __future__ import annotations

import json
from types import SimpleNamespace

from typer.testing import CliRunner

from rinari.cli.commands.metrics import _approval_metrics
from rinari.cli.main import app as cli

from .test_session_grants import (  # noqa: F401  (fixtures)
    Scripted,
    _server,
    _services,
    ask,
    chat,
    play,
    write,
)

RULE = "write_outside_root"


def measured(*args: str) -> dict:
    return json.loads(CliRunner().invoke(cli, ["--json", "metrics", *args]).output)["data"]


def test_it_counts_what_was_asked_repeated_reused_and_answered_late(
    server, tmp_path, monkeypatch
) -> None:
    sid, other = chat(server, tmp_path), chat(server, tmp_path, "other")
    private, elsewhere = tmp_path / "taxes-2400", tmp_path / "elsewhere"
    for folder in (private, elsewhere):
        folder.mkdir()
    # Two for the same folder; the second yes covers the third write and the next turn.
    first, _again = play(
        server,
        monkeypatch,
        sid,
        Scripted(*(write(private / name) for name in "abc")),
        "allow_once",
        "allow_session",
    )
    play(server, monkeypatch, sid, Scripted(write(private / "d")))
    # Another folder, and the same one from another conversation: neither is a repeat.
    play(server, monkeypatch, sid, Scripted(write(elsewhere / "a")), "deny")
    play(server, monkeypatch, other, Scripted(write(private / "e")), "deny")
    assert measured("approvals")["late"] == {"total": 0, "by_reason": {}}
    late = {"approval_id": first["approval_id"], "decision": "deny"}
    ask(server, "approval.resolve", **late)
    # Also from what the conversation kept, once this process no longer knows it.
    server.turns._closed_approvals.clear()
    ask(server, "approval.resolve", **late)

    found = measured("approvals")
    assert found == {
        **{"requested": 4, "approved": 4, "denied": 2},
        "per_turn": {"average": 1.0, "most": 2},
        **{"repeated": 1, "reused": 2},
        "late": {"total": 2, "by_reason": {"answered": 2}},
        "by_rule": {RULE: {"requested": 4, "repeated": 1, "reused": 2, "late": 2}},
    }
    assert measured("all")["approvals"] == found
    mine = measured("approvals", "--session", other)
    assert (mine["requested"], mine["reused"], mine["late"]["total"]) == (1, 0, 0)

    plain = CliRunner().invoke(cli, ["metrics", "approvals"]).output
    assert "per turn avg=1.0 most=2  repeated=1  reused=2  answered late=2" in plain
    assert f"{RULE}: requested=4  repeated=1  reused=2  late=2" in plain
    kept = server._services.ctx.event_repo.list(sid, types=["ApprovalAnsweredLate"])
    for text in (json.dumps(found), plain, json.dumps([event.payload for event in kept])):
        assert "2400" not in text and "elsewhere" not in text


def event(type_: str, turn_id: str | None = None, **payload) -> SimpleNamespace:
    return SimpleNamespace(type=type_, session_id="ses_1", turn_id=turn_id, payload=payload)


def test_what_was_kept_before_the_rule_counts_by_its_capability() -> None:
    reused = {"tool": "fs.write", "reason": "covered by existing grant"}
    found = _approval_metrics(
        [
            event("ToolApproved", capability="fs.write", **reused),
            event("ToolApproved", capability="fs.write", tool="fs.write", reason="approved once"),
            event("PermissionRequest", capability="net.send", target="https://example.com/a"),
        ]
    )
    assert found["by_rule"] == {
        "fs.write": {"requested": 0, "repeated": 0, "reused": 1, "late": 0},
        "net.send": {"requested": 1, "repeated": 0, "reused": 0, "late": 0},
    }
    # Nothing says how many turns there were, nor in which one the terminal asked.
    assert found["per_turn"] == {"average": None, "most": None}
