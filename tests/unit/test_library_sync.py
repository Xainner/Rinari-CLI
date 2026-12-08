"""Your library follows you (plan «Entornos», E7b, section 15).

Engines with their own homes stand for the server (the hub) and the PCs; the
helper ``sync`` plays the Gateway, which leads every cycle and keeps nothing:
outbox → (pack) → accept → acknowledge → changes → apply (→ pack → apply).
"""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rinari.application.context import build_app_context
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol.server import EngineServer
from rinari.shared.clock import FakeClock

_ids = itertools.count()

SKILL = """---
name: {name}
description: {description}
---

{body}
"""


def _call(server, method, params=None):
    line: dict = {"id": f"r-{method}-{next(_ids)}", "method": method}
    if params is not None:
        line["params"] = params
    return server.handle_line(json.dumps(line))


def _ok(server, method, params=None):
    response = _call(server, method, params)
    assert response is not None and response["ok"] is True, response
    return response["result"]


class Env:
    def __init__(self, tmp_path: Path, name: str) -> None:
        self.ctx = build_app_context(
            home=str(tmp_path / f"{name}-rinari"),
            clock=FakeClock(start=1_700_000_000.0, step=1.0),
        )
        user_home = tmp_path / f"{name}-home"
        user_home.mkdir()
        self.services = build_services(self.ctx, user_home=user_home)
        self.server = EngineServer(self.services, user_home=user_home)
        _ok(self.server, "environment.update", {"name": name})
        described = _ok(self.server, "environment.get")
        environment = described.get("environment", described)
        self.place = {"id": environment["id"], "name": environment["name"]}
        self.home = Path(self.ctx.home)
        self.work = tmp_path / f"{name}-transfer"
        self.work.mkdir()

    def call(self, method, params=None):
        return _ok(self.server, method, params)

    def skill(self, name: str, body: str = "Do the thing.", description: str = "A skill.") -> Path:
        folder = Path(self.services.skills.user_skills_dir()) / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            SKILL.format(name=name, description=description, body=body), encoding="utf-8"
        )
        return folder

    def close(self) -> None:
        self.server.close()
        self.ctx.close()


@pytest.fixture
def envs(tmp_path, monkeypatch):
    monkeypatch.setenv("RINARI_KEYRING", "0")
    made: list[Env] = []

    def make(name: str) -> Env:
        env = Env(tmp_path, name)
        made.append(env)
        return env

    yield make
    for env in made:
        env.close()


def _carry(source: Env, target: Env, kind: str, key: str) -> str:
    """What the Gateway does with a skill's content: pack, copy, pass the path."""
    packed = source.call("library.pack", {"kind": kind, "key": key})
    copy = target.work / f"{next(_ids)}-{Path(packed['path']).name}"
    shutil.copyfile(packed["path"], copy)
    source.call("library.pack.drop", {"uri": packed["uri"]})
    return str(copy)


def sync(pc: Env, hub: Env) -> dict:
    """One whole cycle, the way the Gateway leads it."""
    hub_info = hub.place
    hub_kinds = hub.call("library.status", {"hub": True})["kinds"]
    report = {"accepted": [], "applied": 0, "conflicts": [], "lost": []}
    seen: dict = {}
    while True:
        out = pc.call("library.outbox", {"hub": hub_info, "hub_kinds": hub_kinds})
        seen = out["seen"]
        accepted = hub.call(
            "library.accept", {"from": pc.place, "first": out["first"], "changes": out["changes"]}
        )
        need = [r for r in accepted["results"] if r["status"] == "need_file"]
        if need:
            wanted = {(r["kind"], r["key"]) for r in need}
            again = [
                {**c, "file": _carry(pc, hub, c["kind"], c["key"])}
                for c in out["changes"]
                if (c["kind"], c["key"]) in wanted
            ]
            more = hub.call(
                "library.accept", {"from": pc.place, "first": out["first"], "changes": again}
            )
            accepted["results"] = [
                r for r in accepted["results"] if r["status"] != "need_file"
            ] + more["results"]
        pc.call("library.acknowledge", {"hub": hub_info, "results": accepted["results"]})
        for result in accepted["results"]:
            report["accepted"].append((result["kind"], result["key"], result["status"]))
            if result["status"] == "conflict":
                report["conflicts"].append(result["copy"])
        if not out["more"]:
            break
    kinds = pc.call("library.status")["kinds"]
    while True:
        batch = hub.call("library.changes", {"seen": seen, "for": pc.place["id"], "kinds": kinds})
        params = {
            "hub": hub_info,
            "revision": batch["revision"],
            "changes": batch["changes"],
            "kinds": kinds,
            "complete": not batch["more"],
        }
        applied = pc.call("library.apply", params)
        if applied["need"]:
            wanted = {(n["kind"], n["key"]) for n in applied["need"]}
            params["changes"] = [
                {**c, "file": _carry(hub, pc, c["kind"], c["key"])}
                if (c["kind"], c["key"]) in wanted
                else c
                for c in batch["changes"]
            ]
            applied = pc.call("library.apply", params)
        report["applied"] += applied["applied"]
        seen = applied["seen"]
        if not batch["more"]:
            break
    return report


def _quiet(pc: Env, hub: Env) -> None:
    """Nothing bounces: a second cycle finds nothing to send either way."""
    out = pc.call("library.outbox", {"hub": hub.place})
    assert out["changes"] == [], out["changes"]
    batch = hub.call("library.changes", {"seen": out["seen"], "for": pc.place["id"]})
    assert batch["changes"] == [], batch["changes"]


def test_a_first_sync_brings_the_whole_library_to_the_hub_and_nothing_bounces(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.skill("cut-video", "Use ffmpeg.")
    pc.call("memory.remember", {"topic": "editor", "text": "Uses neovim daily"})
    pc.call(
        "soul.create",
        {"id": "juno", "name": "Juno", "identity": "You are Juno, warm and precise."},
    )
    pc.call("soul.activate", {"id": "juno"})
    pc.call("instructions.global.set", {"content": "Answer in Spanish."})
    pc.services.skills.set_auto_learn("never")

    report = sync(pc, hub)
    assert ("skill", "cut-video", "accepted") in report["accepted"]

    hub_skill = Path(hub.services.skills.user_skills_dir()) / "cut-video" / "SKILL.md"
    assert "Use ffmpeg." in hub_skill.read_text(encoding="utf-8")
    assert any(row["text"] == "Uses neovim daily" for row in hub.services.memory.repo.user_live())
    assert (hub.home / "souls" / "juno" / "identity.md").is_file()
    assert (hub.home / "active_soul").read_text(encoding="utf-8").strip() == "juno"
    assert hub.call("instructions.global.get")["content"].strip() == "Answer in Spanish."
    assert hub.services.skills.auto_learn() == "never"
    _quiet(pc, hub)


def test_a_second_environment_adopts_the_hub_library(envs):
    hub, pc, laptop = envs("Servidor"), envs("PC de casa"), envs("Laptop")
    pc.call("instructions.global.set", {"content": "PC rules."})
    pc.skill("shared-skill", "From the PC.")
    sync(pc, hub)
    # The laptop has its own instructions and nothing else: after the first
    # link the hub's library is the one everybody adopts (R17)...
    laptop.call("instructions.global.set", {"content": "Laptop rules."})
    laptop.skill("laptop-only", "From the laptop.")
    sync(laptop, hub)
    assert laptop.call("instructions.global.get")["content"].strip() == "PC rules."
    assert (Path(laptop.services.skills.user_skills_dir()) / "shared-skill").is_dir()
    # ...and skills are a union: the laptop's goes everywhere.
    sync(pc, hub)
    assert (Path(pc.services.skills.user_skills_dir()) / "laptop-only").is_dir()
    _quiet(pc, hub)
    _quiet(laptop, hub)


def test_a_factory_value_never_covers_one_somebody_chose(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    hub.call("instructions.global.set", {"content": "Server rules."})
    sync(pc, hub)  # the PC never wrote a RINARI.md: «not set» does not win
    assert hub.call("instructions.global.get")["content"].strip() == "Server rules."
    assert pc.call("instructions.global.get")["content"].strip() == "Server rules."


def test_after_the_first_link_the_last_change_wins(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    sync(pc, hub)
    pc.call("instructions.global.set", {"content": "New rules from the PC."})
    sync(pc, hub)
    assert hub.call("instructions.global.get")["content"].strip() == "New rules from the PC."
    hub.call("instructions.global.set", {"content": None})
    sync(pc, hub)
    assert pc.call("instructions.global.get")["content"] is None


def test_two_versions_of_a_skill_keep_both_and_the_copy_is_off(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.skill("deploy", "Version one.")
    sync(pc, hub)
    hub.skill("deploy", "Edited on the server.")
    pc.skill("deploy", "Edited on the PC.")
    report = sync(pc, hub)
    assert report["conflicts"] == ["deploy-pc-de-casa"]
    for env in (hub, pc):
        base = Path(env.services.skills.user_skills_dir())
        assert "Edited on the server." in (base / "deploy" / "SKILL.md").read_text("utf-8")
        copy = (base / "deploy-pc-de-casa" / "SKILL.md").read_text("utf-8")
        assert "Edited on the PC." in copy and "name: deploy-pc-de-casa" in copy
        assert env.ctx.skill_repo.get("deploy-pc-de-casa")["enabled"] == 0
    view = pc.call("library.view")
    item = next(i for i in view["items"] if i["key"] == "deploy-pc-de-casa")
    assert item["conflict"] == {"of": "deploy", "from": "PC de casa"}
    _quiet(pc, hub)
    # Keeping the copy replaces the original everywhere.
    pc.call("library.conflict.resolve", {"name": "deploy-pc-de-casa", "keep": "copy"})
    sync(pc, hub)
    hub_md = Path(hub.services.skills.user_skills_dir()) / "deploy" / "SKILL.md"
    assert "Edited on the PC." in hub_md.read_text("utf-8")
    assert not (Path(hub.services.skills.user_skills_dir()) / "deploy-pc-de-casa").exists()
    _quiet(pc, hub)


def test_a_skill_deleted_elsewhere_waits_in_the_trash(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.skill("old-skill")
    sync(pc, hub)
    hub.services.skills.remove("old-skill")
    sync(pc, hub)
    base = Path(pc.services.skills.user_skills_dir())
    assert not (base / "old-skill").exists()
    trash = pc.call("library.view")["trash"]
    assert [item["name"] for item in trash] == ["old-skill"]
    pc.call("library.trash.restore", {"id": trash[0]["id"]})
    assert (base / "old-skill" / "SKILL.md").is_file()
    sync(pc, hub)  # restored here is a change of its own: it goes back
    assert (Path(hub.services.skills.user_skills_dir()) / "old-skill").is_dir()


def test_a_failed_read_is_not_a_deletion(envs, monkeypatch):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.skill("keep-me")
    sync(pc, hub)
    from rinari.library import kinds

    def broken(self):
        raise kinds.Unreadable("disk not ready")

    monkeypatch.setattr(kinds.SkillKind, "read", broken)
    out = pc.call("library.outbox", {"hub": hub.place})
    assert not [c for c in out["changes"] if c["kind"] == "skill"]
    monkeypatch.undo()
    assert (Path(hub.services.skills.user_skills_dir()) / "keep-me").is_dir()


def test_forgetting_wins_everywhere(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    remembered = pc.call("memory.remember", {"topic": "pet", "text": "Has a cat named Luna"})
    sync(pc, hub)
    assert any(r["text"] == "Has a cat named Luna" for r in hub.services.memory.repo.user_live())
    record = remembered["record"]
    pc.call("memory.forget", {"id": record["id"], "expected_revision": record["revision"]})
    sync(pc, hub)
    assert not any(
        r["text"] == "Has a cat named Luna" for r in hub.services.memory.repo.user_live()
    )
    # The hub refuses it back from anyone: forgetting always wins.
    other = envs("Laptop")
    other.call("memory.remember", {"topic": "pet", "text": "Has a cat named Luna"})
    sync(other, hub)
    assert not any(
        r["text"] == "Has a cat named Luna" for r in hub.services.memory.repo.user_live()
    )
    assert not any(
        r["text"] == "Has a cat named Luna" for r in other.services.memory.repo.user_live()
    )


def test_definitions_travel_without_secrets_and_what_is_local_stays(envs, monkeypatch):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.services.providers.add(
        AddProviderInput(
            alias="openrouter",
            provider_type="openai",
            endpoint="https://openrouter.ai/api/v1",
            account_hint="acct-1",
            secret="sk-not-a-real-key",
        )
    )
    pc.services.models.add("openrouter", "deepseek/deepseek-v4", "deepseek")
    pc.services.providers.add(
        AddProviderInput(
            alias="router-env",
            provider_type="openai",
            endpoint="https://api.example.com/v1",
            secret_env="EXAMPLE_API_KEY",
        )
    )
    pc.services.providers.add(
        AddProviderInput(
            alias="ollama",
            provider_type="custom",
            endpoint="http://localhost:11434/v1",
            auth_method="none",
        )
    )
    pc.services.mcp.add("docs", transport="http", url="https://mcp.example.com/mcp")
    pc.services.mcp.add("local-docs", transport="http", url="http://127.0.0.1:8123/mcp")
    pc.services.mcp.add("files", ["npx", "files-server"])
    sync(pc, hub)

    providers = {p.alias: p for p in hub.ctx.provider_repo.list()}
    assert "openrouter" in providers and "router-env" in providers
    assert "ollama" not in providers  # points at the PC itself
    assert hub.ctx.provider_repo.get_credential(providers["openrouter"].id) is None
    assert (
        hub.ctx.provider_repo.get_credential(providers["router-env"].id).secret_ref
        == "env://EXAMPLE_API_KEY"
    )
    models = hub.ctx.model_repo.list(providers["openrouter"].id)
    assert [m.provider_model_id for m in models] == ["deepseek/deepseek-v4"]
    view = {i["label"]: i for i in hub.call("library.view")["items"]}
    assert view["openrouter"]["connected"] is False  # «Falta conectar en Servidor»
    assert view["router-env"]["connected"] is True
    servers = {row["name"] for row in hub.ctx.mcp_server_repo.list()}
    assert "docs" in servers and "local-docs" not in servers and "files" not in servers
    _quiet(pc, hub)


def test_a_provider_alias_taken_here_gets_a_suffix_and_the_profile_finds_its_model(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    hub.services.providers.add(
        AddProviderInput(
            alias="cloud",
            provider_type="anthropic",
            account_hint="server-acct",
            secret="sk-not-real",
        )
    )
    pc.services.providers.add(
        AddProviderInput(
            alias="cloud",
            provider_type="openai",
            endpoint="https://api.openai.example/v1",
            account_hint="pc-acct",
            secret="sk-not-real-either",
        )
    )
    pc.services.models.add("cloud", "gpt-real-name", "fast")
    agent = next(iter(pc.services.agents.list()))
    pc.call(
        "profile_bundle.create",
        {"name": "Trabajo", "agents": {agent: {"model": "fast"}}},
    )
    sync(pc, hub)
    aliases = sorted(p.alias for p in hub.ctx.provider_repo.list())
    assert aliases == ["cloud", "cloud-pc-de-casa"]
    profile = hub.services.rinari_profiles.store.get("trabajo")
    # The model is matched by provider and real name, not by the PC's alias.
    model = hub.services.models.resolve(profile.agents[agent]["model"])
    assert model.provider_model_id == "gpt-real-name"
    _quiet(pc, hub)


def test_a_profile_whose_model_is_not_here_keeps_it_as_it_came(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.services.providers.add(
        AddProviderInput(
            alias="lan",
            provider_type="custom",
            endpoint="http://127.0.0.1:8080/v1",
            auth_method="none",
        )
    )
    pc.services.models.add("lan", "qwen-local", "qwen")
    agent = next(iter(pc.services.agents.list()))
    pc.call("profile_bundle.create", {"name": "Local", "agents": {agent: {"model": "qwen"}}})
    sync(pc, hub)
    entry = hub.services.rinari_profiles.store.get("local").agents[agent]
    assert "model" not in entry
    assert entry["model_from"]["model"] == "qwen-local"
    _quiet(pc, hub)


def test_an_older_hub_refuses_a_kind_it_does_not_know_and_the_pc_keeps_it(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.call("instructions.global.set", {"content": "Keep me."})
    out = pc.call("library.outbox", {"hub": hub.place})
    accepted = hub.call(
        "library.accept",
        {
            "from": pc.place,
            "first": True,
            "changes": [
                *out["changes"],
                {"kind": "future_kind", "key": "x", "hash": "h", "value": 1, "base": 0},
            ],
        },
    )
    statuses = {(r["kind"], r["status"]) for r in accepted["results"]}
    assert ("future_kind", "unknown_kind") in statuses
    pc.call("library.acknowledge", {"hub": hub.place, "results": accepted["results"]})
    # A hub that does not know a kind: the PC waits instead of sending it.
    narrowed = pc.call(
        "library.outbox",
        {"hub": hub.place, "hub_kinds": [k for k in out["kinds"] if k != "instructions"]},
    )
    assert narrowed["changes"] == []


def test_project_memory_follows_the_repo_and_says_where_it_was_learned(envs, tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    hub, pc = envs("Servidor"), envs("PC de casa")
    repo = tmp_path / "pc-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:Xainner/Demo.git"], cwd=repo, check=True
    )
    pc.services.projects.add(repo)
    pc.services.memory.remember_project(
        str(repo.resolve()), "Tests run with uv run pytest", topic="tests"
    )
    sync(pc, hub)
    rows = hub.services.memory.repo.project_all_live()
    assert [(r["project_root"], r["text"]) for r in rows] == [
        ("repo:github.com/xainner/demo", "Tests run with uv run pytest")
    ]
    # Cloned later on the server: its memory is already there.
    clone = tmp_path / "server-repo"
    clone.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=clone, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Xainner/Demo"], cwd=clone, check=True
    )
    hub.services.projects.add(clone)
    live = hub.services.memory.repo.project_live(str(clone.resolve()))
    assert [r["text"] for r in live] == ["Tests run with uv run pytest"]
    segment = hub.services.memory.prompt_segment(str(clone.resolve()), "tests")
    assert "learned in PC de casa" in segment
    _quiet(pc, hub)


def test_library_changed_is_said_after_a_write(envs):
    pc = envs("PC de casa")
    seen: list = []
    pc.server.turns.add_observer(lambda frame: seen.append(frame.get("event")))
    pc.server._library._look("write")  # nothing changed since it started
    assert "library.changed" not in seen
    pc.skill("new-one")
    pc.server._library._look("write")
    assert "library.changed" in seen


def test_the_windows_hear_when_a_cycle_brought_or_sent_something(envs):
    pc, hub = envs("PC de casa"), envs("Servidor")
    frames: list = []
    pc.server.turns.add_observer(lambda frame: frames.append(frame))
    pc.skill("cut-video")
    sync(pc, hub)
    synced = [f["payload"] for f in frames if f.get("event") == "library.synced"]
    assert synced and all(p["hub"] == hub.place["id"] for p in synced)
    assert sum(p["sent"] for p in synced) >= 1
    # A cycle with nothing to do still says it ended, once the whole cycle ran.
    frames.clear()
    sync(pc, hub)
    assert all(
        f["payload"]["sent"] == 0 and f["payload"]["received"] == 0
        for f in frames
        if f.get("event") == "library.synced"
    )
    assert not [f for f in frames if f.get("event") == "library.changed"]
