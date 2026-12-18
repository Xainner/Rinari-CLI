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

import httpx
import pytest

from rinari.application.context import build_app_context
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol.server import EngineServer
from rinari.shared.clock import FakeClock
from rinari.storage.records import ConfigValue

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


def test_first_link_looks_at_the_environments_linked_now(envs):
    """R17: an environment that linked and was removed does not change the rule
    for ever. Removing it forgets its row in the hub; with nobody linked now,
    the next one to link is the first again."""
    hub = envs("Servidor")
    hub.call("instructions.global.set", {"content": "Server rules."})
    trial = envs("Prueba")
    trial.call("instructions.global.set", {"content": "Trial rules."})
    sync(trial, hub)  # the first to link brings its own
    assert hub.call("instructions.global.get")["content"].strip() == "Trial rules."
    assert hub.call("library.status", {"hub": True})["hub"]["peers"] == 1

    assert hub.call("library.peer.forget", {"environment": trial.place}) == {
        "forgotten": True,
        "peers": 0,
    }
    pc = envs("PC de casa")
    pc.call("instructions.global.set", {"content": "PC rules."})
    sync(pc, hub)  # linked alone now: it is the first link again
    assert hub.call("instructions.global.get")["content"].strip() == "PC rules."
    assert hub.call("library.status", {"hub": True})["hub"]["peers"] == 1
    # Forgetting it twice changes nothing.
    assert hub.call("library.peer.forget", {"environment": trial.place})["forgotten"] is False


def test_an_environment_that_comes_back_is_linked_again(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.call("instructions.global.set", {"content": "PC rules."})
    sync(pc, hub)
    hub.call("library.peer.forget", {"environment": pc.place})
    # Back with nothing new to send: the Gateway skips accept and only asks
    # the hub what it has for it. That is enough to count it again.
    out = pc.call("library.outbox", {"hub": hub.place})
    assert out["changes"] == [] and out["first"] is False
    hub.call("library.changes", {"seen": out["seen"], "for": pc.place["id"]})
    assert hub.call("library.status", {"hub": True})["hub"]["peers"] == 1
    laptop = envs("Laptop")
    laptop.call("instructions.global.set", {"content": "Laptop rules."})
    sync(laptop, hub)  # the PC is linked: the laptop adopts the hub's
    assert laptop.call("instructions.global.get")["content"].strip() == "PC rules."
    assert hub.call("library.status", {"hub": True})["hub"]["peers"] == 2


def test_forgetting_an_environment_needs_its_id(envs):
    hub = envs("Servidor")
    response = _call(hub.server, "library.peer.forget", {"environment": {"name": "x"}})
    assert response["ok"] is False and response["error"]["code"] == "INVALID_PARAMS"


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
    # Round 0.4.5: the version set aside is said as such, and comes back as a copy.
    [aside] = pc.call("library.view")["trash"]
    assert aside["name"] == "deploy" and aside["replaced"] is True
    restored = pc.call("library.trash.restore", {"id": aside["id"]})["restored"]
    assert restored == "deploy-previous"
    pc_base = Path(pc.services.skills.user_skills_dir())
    assert "Edited on the server." in (pc_base / restored / "SKILL.md").read_text("utf-8")
    assert "name: deploy-previous" in (pc_base / restored / "SKILL.md").read_text("utf-8")
    assert pc.ctx.skill_repo.get(restored)["enabled"] == 0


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


def test_a_provider_that_came_without_its_key_says_so_and_calls_nobody(envs, monkeypatch):
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.services.providers.add(
        AddProviderInput(alias="anthropic", provider_type="anthropic", secret="dummy-not-real")
    )
    sync(pc, hub)
    sent: list[str] = []

    def refuse(self, request, **_):
        sent.append(str(request.url))
        raise AssertionError(f"no request without the key: {request.url}")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    health = hub.call("provider.test", {"ref": "anthropic"})
    assert health["connected"] is False
    assert health["detail"] == "anthropic has no API key in this environment"
    assert sent == []
    view = {i["label"]: i for i in hub.call("library.view")["items"]}
    assert view["anthropic"]["connected"] is False  # «Falta conectar en Servidor»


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


def _opencode(env: Env, secret: str, model: str) -> str:
    env.services.providers.add(
        AddProviderInput(
            alias="opencode-go",
            provider_type="openai",
            endpoint="https://opencode.example/v1",
            secret=secret,
        )
    )
    env.services.models.add("opencode-go", model, model)
    return env.ctx.provider_repo.get_by_alias("opencode-go").id


def _providers(env: Env) -> list[str]:
    return sorted(p.alias for p in env.ctx.provider_repo.list())


def test_the_same_provider_on_both_sides_joins_instead_of_copying(envs):
    """K1: both had opencode-go before linking; each keeps its own key."""
    hub, pc = envs("Servidor"), envs("PC de casa")
    hub_id = _opencode(hub, "sk-hub-not-real", "model-a")
    pc_id = _opencode(pc, "sk-pc-not-real", "model-b")
    sync(pc, hub)
    sync(pc, hub)
    assert _providers(hub) == ["opencode-go"] and _providers(pc) == ["opencode-go"]
    assert hub.ctx.provider_repo.get(hub_id) and pc.ctx.provider_repo.get(pc_id)
    for env, own in ((hub, "sk-hub-not-real"), (pc, "sk-pc-not-real")):
        record = env.ctx.provider_repo.get_by_alias("opencode-go")
        assert env.services.providers.secret_for_call(record) == own
        models = {m.provider_model_id for m in env.ctx.model_repo.list(record.id)}
        assert models == {"model-a", "model-b"}
    # «Tu biblioteca» shows it once.
    shown = [i for i in pc.call("library.view")["items"] if i["kind"] == "provider"]
    assert [i["label"] for i in shown] == ["opencode-go"]
    _quiet(pc, hub)


def test_an_old_copy_folds_into_its_original_and_nothing_goes_elsewhere(envs, monkeypatch):
    """K1: copies made before 0.4.6 («opencode-go-servidor») join their original."""
    from rinari.application.provider_service import KEY_ACTIVE_PROVIDER
    from rinari.library import kinds

    hub, pc = envs("Servidor"), envs("PC de casa")
    hub_id = _opencode(hub, "sk-hub-not-real", "model-a")
    pc_id = _opencode(pc, "sk-pc-not-real", "model-b")
    with monkeypatch.context() as old_engine:
        old_engine.setattr(kinds, "same_provider", lambda record, value: False)
        old_engine.setattr(kinds.ProviderKind, "_fold_copies", lambda self: None)
        sync(pc, hub)
        sync(pc, hub)
        assert _providers(pc) == ["opencode-go", "opencode-go-servidor"]
        assert _providers(hub) == ["opencode-go", "opencode-go-pc-de-casa"]
    copy = pc.ctx.provider_repo.get_by_alias("opencode-go-servidor")
    pc.ctx.config_repo.set(
        ConfigValue(key=KEY_ACTIVE_PROVIDER, value=copy.id, updated_at="2026-12-08T00:00:00Z")
    )
    sync(pc, hub)
    sync(pc, hub)
    assert _providers(pc) == ["opencode-go"] and _providers(hub) == ["opencode-go"]
    # The originals are the ones left, with their keys.
    assert pc.ctx.provider_repo.get(pc_id) and hub.ctx.provider_repo.get(hub_id)
    assert pc.ctx.provider_repo.get_credential(pc_id) is not None
    assert hub.ctx.provider_repo.get_credential(hub_id) is not None
    assert pc.ctx.config_repo.get(KEY_ACTIVE_PROVIDER) == pc_id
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


# -- precisions of the plan (section 15) ---------------------------------------------


def test_a_project_skill_switch_stays_in_its_place(envs):
    hub, pc = envs("Servidor"), envs("PC de casa")
    when = "2026-12-08T00:00:00Z"
    # A repo's own skill turned off on the PC, and one of the owner's.
    pc.ctx.skill_repo.upsert("repo-tool", origin="project", enabled=False, updated_at=when)
    pc.skill("mine")
    pc.ctx.skill_repo.upsert("mine", origin="installed", enabled=False, updated_at=when)
    sync(pc, hub)
    on_hub = {row["name"]: row for row in hub.ctx.skill_repo.list()}
    assert "repo-tool" not in on_hub  # a project's switch never travels
    assert on_hub["mine"]["enabled"] == 0
    # The owner turns a skill of theirs off somewhere else; on the PC that name
    # is a repo's skill: its switch is the PC's and stays as it was.
    hub.ctx.skill_repo.upsert("shared-name", origin="installed", enabled=False, updated_at=when)
    pc.ctx.skill_repo.upsert("shared-name", origin="project", enabled=True, updated_at=when)
    sync(pc, hub)
    assert pc.ctx.skill_repo.get("shared-name")["enabled"] == 1
    assert pc.ctx.skill_repo.get("repo-tool")["enabled"] == 0
    _quiet(pc, hub)


def _package(path: Path, members: dict[str, bytes], link: str | None = None) -> Path:
    import stat
    import zipfile

    with zipfile.ZipFile(path, "w") as package:
        for name, data in members.items():
            package.writestr(name, data)
        if link is not None:
            info = zipfile.ZipInfo(link)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            package.writestr(info, "../../outside")
    return path


@pytest.mark.parametrize(
    ("name", "link"),
    [
        ("../escape.md", None),
        ("/etc/escape.md", None),
        ("C:/escape.md", None),
        ("sub/../../escape.md", None),
        (None, "sub/link"),
    ],
)
def test_a_skill_package_that_reaches_outside_its_folder_is_refused(envs, name, link):
    from rinari.library.kinds import INCOMING_DIR

    pc = envs("PC de casa")
    original = pc.skill("deploy", "The version here.")
    members = {"SKILL.md": b"---\nname: deploy\ndescription: x\n---\n\nArrived.\n"}
    if name is not None:
        members[name] = b"outside"
    package = _package(pc.work / "deploy.zip", members, link)
    kind = pc.server._library.sync._kinds["skill"]
    with pytest.raises(ValueError):
        kind.apply("deploy", None, path=package, expected=None)
    assert "The version here." in (original / "SKILL.md").read_text("utf-8")
    assert not list((original.parent / INCOMING_DIR).iterdir())
    assert not (pc.work.parent / "escape.md").exists()


def test_a_cut_halfway_never_loses_the_skill(envs, monkeypatch):
    from rinari.library import kinds as kinds_module
    from rinari.library.hashing import tree_hash
    from rinari.library.kinds import INCOMING_DIR

    hub, pc = envs("Servidor"), envs("PC de casa")
    folder = pc.skill("deploy", "The version here.")
    (folder / "notes").mkdir()
    (folder / "notes" / "a.md").write_text("one", encoding="utf-8")
    kind = pc.server._library.sync._kinds["skill"]
    incoming = folder.parent / INCOMING_DIR
    source = hub.skill("deploy", "The new version.")
    (source / "notes").mkdir()
    (source / "notes" / "a.md").write_text("two", encoding="utf-8")
    (source / "notes" / "b.md").write_text("three", encoding="utf-8")
    expected, _size = tree_hash(source)
    package = Path(_carry(hub, pc, "skill", "deploy"))

    # 1. Cut while unpacking: nothing changed and nothing is left half done.
    calls = {"n": 0}
    real_copy = shutil.copyfileobj

    def cut(src, dst, *args):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_copy(src, dst, *args)

    monkeypatch.setattr(kinds_module.shutil, "copyfileobj", cut)
    with pytest.raises(OSError):
        kind.apply("deploy", None, path=package, expected=expected)
    monkeypatch.undo()
    assert "The version here." in (folder / "SKILL.md").read_text("utf-8")
    assert not list(incoming.iterdir())

    # 2. A package that does not match what was announced is not applied.
    with pytest.raises(ValueError, match="fingerprint"):
        kind.apply("deploy", None, path=package, expected="0" * 64)
    assert "The version here." in (folder / "SKILL.md").read_text("utf-8")

    # 3. The process dies between the two moves: the next read puts it back
    # and no deletion goes out.
    sync(pc, hub)  # both know the PC's version (the hub keeps a conflict copy)
    aside = incoming / f"deploy~{'a' * 32}.old"
    folder.replace(aside)
    stray = incoming / ("b" * 32)
    stray.mkdir()
    out = pc.call("library.outbox", {"hub": hub.place})
    assert not [c for c in out["changes"] if c["key"] == "deploy" and c.get("deleted")]
    assert (folder / "SKILL.md").is_file() and not aside.exists() and not stray.exists()

    # 4. Whole and verified, it changes at once.
    kind.apply("deploy", None, path=package, expected=expected)
    assert "The new version." in (folder / "SKILL.md").read_text("utf-8")
    assert sorted(p.name for p in (folder / "notes").iterdir()) == ["a.md", "b.md"]
    assert not list(incoming.iterdir())


def test_editing_a_file_deep_in_a_skill_is_seen(envs):
    import os

    pc = envs("PC de casa")
    folder = pc.skill("deploy")
    deep = folder / "refs" / "more"
    deep.mkdir(parents=True)
    note = deep / "note.md"
    note.write_text("first", encoding="utf-8")
    library = pc.server._library
    before = library.sync.fingerprint()
    piece = library.sync._kinds["skill"].read()[0]["deploy"].hash
    stamp = os.stat(deep).st_mtime_ns
    note.write_text("second", encoding="utf-8")
    os.utime(deep, ns=(stamp, stamp))  # the folder's own date says nothing
    later = note.stat().st_mtime_ns + 5_000_000_000
    os.utime(note, ns=(later, later))
    assert library.sync.fingerprint() != before
    assert library.sync._kinds["skill"].read()[0]["deploy"].hash != piece


#: Namespaces where some state is a piece of the library.
LIBRARY_NAMESPACES = {
    "advanced",
    "instructions",
    "mcp",
    "memory",
    "model",
    "models",
    "profile_bundle",
    "project",
    "provider",
    "skill",
    "soul",
}
#: Words of a method name that may write.
WRITE_WORDS = {
    "accept", "activate", "add", "alias", "apply", "approve", "archive", "callback",
    "cancel", "clear", "create", "default", "delete", "disable", "edit", "enable",
    "forget", "import", "install", "learn", "login", "logout", "merge", "move", "pin",
    "refresh", "reject", "remember", "remove", "rename", "reset", "resolve", "restore",
    "revert", "save", "set", "signout", "start", "toggle", "trust", "unhide",
    "uninstall", "update", "write",
}  # fmt: skip
#: They may write, but nothing of the library: why each one is not watched.
NOT_THE_LIBRARY = {
    "mcp.auth.callback": "a sign-in never travels",
    "mcp.auth.cancel": "a sign-in never travels",
    "mcp.auth.signout": "a sign-in never travels",
    "mcp.auth.start": "a sign-in never travels",
    "mcp.disable": "on or off is this place's; the definition travels without it",
    "mcp.enable": "on or off is this place's; the definition travels without it",
    "memory.settings.set": "how memory works here is this place's",
    "model.discovery.start": "lists what a provider offers; adding one is model.add",
    "model.vision.set": "whether a model sees images is not part of the definition",
    "models.roles.set": "which model does what is this place's",
    "profile_bundle.activate": "the profile in use is this place's",
    "profile_bundle.apply": "the profile in use is this place's",
    "project.folder.add": "a project's folders are this place's",
    "project.folder.remove": "a project's folders are this place's",
    "project.init.start": "writes the repo's own RINARI.md, not the global one",
    "project.instructions.resolve": "the repo's own instructions",
    "project.move_profile": "a project's profile is this place's",
    "project.trust": "trusting a folder is this place's",
    "provider.auth.callback": "a subscription sign-in never travels",
    "provider.auth.cancel": "a subscription sign-in never travels",
    "provider.auth.logout": "a subscription sign-in never travels",
    "provider.auth.start": "a subscription sign-in never travels",
    "skill.job.start": "its result is skill.job.completed, which is watched",
    "skill.pending.reject": "a pending skill is not in the library yet",
}


def test_every_method_that_may_write_the_library_is_watched():
    """A new method that writes in a library namespace fails here until it is
    in WRITERS or says above why it is not the library's."""
    from rinari.engine_protocol.library import WRITERS

    schema = json.loads(
        (Path(__file__).parents[2] / "src/rinari/engine_protocol/schema/v1.json").read_text(
            encoding="utf-8"
        )
    )
    methods = set(schema["$defs"]["method"]["enum"])
    assert not set(WRITERS) - methods, "WRITERS names a method that no longer exists"
    assert not set(NOT_THE_LIBRARY) - methods, "a method above no longer exists"
    assert not set(WRITERS) & set(NOT_THE_LIBRARY)
    unwatched = sorted(
        method
        for method in methods
        if method.split(".")[0] in LIBRARY_NAMESPACES
        and set(method.split(".")[-1].split("_")) & WRITE_WORDS
        and method not in WRITERS
        and method not in NOT_THE_LIBRARY
    )
    assert unwatched == [], f"may write the library and is not watched: {unwatched}"
