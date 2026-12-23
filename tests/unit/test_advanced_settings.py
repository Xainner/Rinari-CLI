"""Ajustes → Avanzado (plan 0.4.0 #96): model execution and the turn's limits."""

from __future__ import annotations

import json

import pytest

from . import test_engine_turns as base
from .test_engine_turns import _req
from .test_removal import _write, open_elsewhere
from .test_session_delete import _insert
from .test_session_delete_files import _chat, _show

services = base.services
server = base.server


_ids = iter(range(1, 10_000))


def _call(server, method, params=None):
    return server.handle_line(_req(f"a{next(_ids)}", method, params))


def _limit(result, key):
    return next(row for row in result["limits"] if row["key"] == key)


def test_execution_has_its_own_pair_with_defaults(server) -> None:
    got = _call(server, "execution.settings.get")
    assert got["ok"], got
    assert got["result"]["defaults"]["timeouts"]["first_byte"] == 120.0
    assert got["result"]["settings"]["max_concurrency"] == 8
    saved = _call(
        server,
        "execution.settings.set",
        {"settings": {"max_concurrency": 2, "providers": {}, "models": {"m": 4096}}},
    )
    assert saved["ok"], saved
    assert saved["result"]["settings"]["max_concurrency"] == 2
    home = server._services.ctx.home
    stored = json.loads((home / "model-execution.json").read_text(encoding="utf-8"))
    assert stored["models"] == {"m": 4096}
    # The vision settings are not touched.
    assert not (home / "vision.json").exists()
    bad = _call(server, "execution.settings.set", {"settings": {"max_concurrency": 0}})
    assert not bad["ok"]
    assert (
        json.loads((home / "model-execution.json").read_text(encoding="utf-8"))["max_concurrency"]
        == 2
    )


def test_limits_show_value_default_and_range(server) -> None:
    got = _call(server, "advanced.settings.get")
    assert got["ok"], got
    row = _limit(got["result"], "runtime.emergency.max_model_calls")
    assert row == {
        "key": "runtime.emergency.max_model_calls",
        "type": "int",
        "value": 500,
        "default": 500,
        "min": 1,
        "max": 100_000,
    }
    assert _limit(got["result"], "agents.enabled")["value"] is True


def test_a_limit_changes_for_the_next_turn_and_null_puts_it_back(server) -> None:
    changed = _call(
        server,
        "advanced.settings.set",
        {"values": {"agents.max_total": 20, "runtime.safeguards.loop_detection": False}},
    )
    assert changed["ok"], changed
    assert _limit(changed["result"], "agents.max_total")["value"] == 20
    config = server._services.ctx.config.config
    assert config.agents.max_total == 20 and config.runtime.safeguards.loop_detection is False
    back = _call(server, "advanced.settings.set", {"values": {"agents.max_total": None}})
    assert _limit(back["result"], "agents.max_total")["value"] == 12
    assert server._services.ctx.config.config.agents.max_total == 12


def test_a_bad_limit_is_refused_and_nothing_is_written(server) -> None:
    out_of_range = _call(server, "advanced.settings.set", {"values": {"agents.max_depth": 99}})
    assert not out_of_range["ok"] and "max_depth" in out_of_range["error"]["message"]
    other = _call(server, "advanced.settings.set", {"values": {"model": "x"}})
    assert not other["ok"] and "Not a limit setting" in other["error"]["message"]
    assert server._services.ctx.config.config.agents.max_depth == 2


def test_storage_usage_measures_each_part_of_the_home(server) -> None:
    home = server._services.ctx.home
    (home / "workspaces" / "chat_1").mkdir(parents=True, exist_ok=True)
    (home / "workspaces" / "chat_1" / "a.txt").write_bytes(b"x" * 1000)
    (home / "logs").mkdir(exist_ok=True)
    (home / "logs" / "engine.log").write_bytes(b"y" * 300)
    (home / "context-window-abc.json").write_text("{}", encoding="utf-8")
    got = _call(server, "storage.usage")
    assert got["ok"], got
    sections = {row["id"]: row for row in got["result"]["sections"]}
    assert sections["workspaces"]["bytes"] >= 1000 and sections["workspaces"]["files"] >= 1
    assert sections["logs"]["bytes"] >= 300
    assert sections["cache"]["files"] >= 1
    assert got["result"]["total"] == sum(row["bytes"] for row in got["result"]["sections"])


def _reclaimable(server) -> int:
    sections = _call(server, "storage.usage")["result"]["sections"]
    return next(row["reclaimable"] for row in sections if row["id"] == "workspaces")


@pytest.mark.parametrize("use", ["conversation", "connector", "file", "owner", "nothing"])
def test_storage_clean_leaves_a_chat_folder_that_anything_uses(use, server) -> None:
    """One went, with all it had, when no conversation worked right in it, whoever
    used what was inside."""
    services = server._services
    made_it, folder = _chat(server)
    made = _write(folder / "app" / "main.py", "print()")
    if use == "conversation":
        services.sessions.new(made.parent, title="Goes on with it", forced_chat=True)
    elif use == "connector":
        _insert(services.ctx.db, "mcp_servers", "command", f"python {made}")
    elif use == "file":
        _show(services, _chat(server)[0], made)
    elif use == "owner":
        folder = made.parent.parent.rename(folder.with_name("my scripts"))
    assert _call(server, "session.delete", {"ref": made_it})["ok"]

    reclaimable = _reclaimable(server)
    done = _call(server, "storage.clean", {"section": "workspaces"})["result"]

    gone = use == "nothing"
    assert reclaimable == done["freed"] == (7 if gone else 0)
    assert (done["removed"], done["kept"]) == (int(gone), 0)
    assert (folder / "app" / "main.py").exists() is not gone and folder.exists() is not gone


def test_storage_clean_frees_what_it_can_of_a_folder_with_a_file_in_use(
    server, monkeypatch
) -> None:
    session_id, folder = _chat(server)
    held = _write(folder / "a.txt", "1234")
    _write(folder / "deep" / "b.txt", "12345")
    assert _call(server, "session.delete", {"ref": session_id})["ok"]

    with open_elsewhere(held, monkeypatch):
        done = _call(server, "storage.clean", {"section": "workspaces"})["result"]
    assert (done["freed"], done["removed"], done["kept"]) == (5, 0, 1)
    assert [path.name for path in folder.iterdir()] == ["a.txt"]


def test_storage_clean_removes_only_what_is_safe(server) -> None:
    """#91: «Limpiar» per section; a chat folder still used and the newest backup stay."""
    import os
    import time

    home = server._services.ctx.home
    created = _call(server, "session.create", {"chat": True})
    assert created["ok"], created
    used = created["result"]["session"]["current_cwd"]
    orphan = home / "workspaces" / "chat_gone"
    orphan.mkdir(parents=True)
    (orphan / "big.bin").write_bytes(b"z" * 5000)
    (home / "cache").mkdir(exist_ok=True)
    (home / "cache" / "x.json").write_text("{}", encoding="utf-8")
    old_log = home / "logs" / "old.log"
    old_log.parent.mkdir(exist_ok=True)
    old_log.write_bytes(b"l" * 100)
    stale = time.time() - 30 * 86_400
    os.utime(old_log, (stale, stale))
    (home / "logs" / "today.log").write_bytes(b"t")
    backups = home / "backups"
    for index, name in enumerate(("antes-1", "antes-2")):
        (backups / name).mkdir(parents=True)
        os.utime(backups / name, (stale + index, stale + index))

    usage = _call(server, "storage.usage")["result"]
    sections = {row["id"]: row for row in usage["sections"]}
    assert sections["workspaces"]["cleanable"] and sections["workspaces"]["reclaimable"] >= 5000
    assert not sections["conversations"]["cleanable"]

    for section in ("workspaces", "cache", "logs", "backups"):
        done = _call(server, "storage.clean", {"section": section})
        assert done["ok"], done
    assert not orphan.exists()
    assert os.path.isdir(used)
    assert not (home / "cache" / "x.json").exists()
    assert not old_log.exists() and (home / "logs" / "today.log").exists()
    assert [path.name for path in backups.iterdir()] == ["antes-2"]
    refused = _call(server, "storage.clean", {"section": "conversations"})
    assert not refused["ok"] and refused["error"]["code"] == "INVALID_PARAMS"
