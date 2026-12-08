"""Copy a key you typed to another environment (plan «Entornos», E7c, D30).

Real Engine servers on their own homes: the library carries the provider or
the connector there without its key; `secret.export` seals the key for the
destination's public key and `secret.import` opens it there. The helper does
what the desktop app's main process does: it takes the public key from the
destination's own description, never from a window.
"""

from __future__ import annotations

import json

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.library.sealed import open_sealed, seal
from tests.unit.test_library_sync import _call, envs, sync  # noqa: F401

KEY = "sk-not-a-real-key"


def destination(env) -> dict:
    described = env.call("environment.get")
    environment = described.get("environment", described)
    return {"id": environment["id"], "public_key": environment["public_key"]}


def copy(source, target, kind: str, key: str) -> dict:
    exported = source.call("secret.export", {"kind": kind, "key": key, "to": destination(target)})
    return target.call("secret.import", {"envelope": exported["envelope"]})


def view_item(env, kind: str, label: str) -> dict:
    items = env.call("library.view")["items"]
    return next(item for item in items if item["kind"] == kind and item["label"] == label)


def error(env, method: str, params: dict) -> dict:
    response = _call(env.server, method, params)
    assert response is not None and response["ok"] is False, response
    return response["error"]


def test_a_provider_key_goes_sealed_and_only_its_environment_opens_it(envs):  # noqa: F811
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.services.providers.add(
        AddProviderInput(
            alias="openrouter",
            provider_type="openai",
            endpoint="https://openrouter.ai/api/v1",
            account_hint="acct-1",
            secret=KEY,
        )
    )
    sync(pc, hub)
    item = view_item(hub, "provider", "openrouter")
    assert item["connected"] is False  # the definition arrived, not the key

    exported = pc.call(
        "secret.export", {"kind": "provider", "key": item["key"], "to": destination(hub)}
    )
    envelope = exported["envelope"]
    assert exported["fields"] == ["api_key"]
    assert KEY not in json.dumps(envelope)
    assert envelope["to"] == hub.place["id"] and envelope["slot"] == f"provider:{item['key']}"

    # Another environment cannot open it, even saying it is for it.
    third = envs("Laptop")
    assert error(third, "secret.import", {"envelope": envelope})["code"] == "WRONG_ENVIRONMENT"
    forged = {**envelope, "to": third.place["id"]}
    assert error(third, "secret.import", {"envelope": forged})["code"] == "SEAL_MISMATCH"
    # Nor can it be passed off as another secret.
    moved = {**envelope, "slot": "provider:id:something-else"}
    assert error(hub, "secret.import", {"envelope": moved})["code"] == "SEAL_MISMATCH"

    imported = hub.call("secret.import", {"envelope": envelope})
    assert imported == {
        "kind": "provider",
        "key": item["key"],
        "filled": ["api_key"],
        "from": pc.place["id"],
    }
    assert view_item(hub, "provider", "openrouter")["connected"] is True
    record = next(p for p in hub.ctx.provider_repo.list() if p.alias == "openrouter")
    ref = hub.ctx.provider_repo.get_credential(record.id).secret_ref
    assert hub.services.credentials.resolve(ref) == KEY


def test_what_is_not_typed_by_hand_is_never_exported(envs, monkeypatch):  # noqa: F811
    hub, pc = envs("Servidor"), envs("PC de casa")
    monkeypatch.setenv("EXAMPLE_API_KEY", "from-the-environment")
    pc.services.providers.add(
        AddProviderInput(
            alias="router-env",
            provider_type="openai",
            endpoint="https://api.example.com/v1",
            secret_env="EXAMPLE_API_KEY",
        )
    )
    sync(pc, hub)
    key = view_item(pc, "provider", "router-env")["key"]
    to = destination(hub)
    refused = error(pc, "secret.export", {"kind": "provider", "key": key, "to": to})
    assert refused["code"] == "NOTHING_TO_COPY" and "EXAMPLE_API_KEY" in refused["message"]
    assert (
        error(pc, "secret.export", {"kind": "provider", "key": "id:nope", "to": to})["code"]
        == "NOT_FOUND"
    )
    assert (
        error(pc, "secret.export", {"kind": "session", "key": "x", "to": to})["code"]
        == "INVALID_PARAMS"
    )
    # A destination without a key to receive cannot be sealed for.
    no_key = {"id": to["id"], "public_key": None}
    assert (
        error(pc, "secret.export", {"kind": "provider", "key": key, "to": no_key})["code"]
        == "NO_PUBLIC_KEY"
    )


def test_a_connector_token_and_secret_header_fill_their_slots_there(envs):  # noqa: F811
    hub, pc = envs("Servidor"), envs("PC de casa")
    pc.services.mcp.add(
        "docs",
        transport="http",
        url="https://mcp.example.com/mcp",
        auth={"kind": "bearer", "token": "tok-typed-by-hand"},
        headers={"X-Api-Key": {"value": "hdr-typed-by-hand", "secret": True}, "X-Team": "core"},
    )
    sync(pc, hub)
    assert view_item(hub, "mcp_remote", "docs")["needs_secret"] is True

    imported = copy(pc, hub, "mcp_remote", "docs")
    assert sorted(imported["filled"]) == ["auth-token", "header-x-api-key"]
    assert view_item(hub, "mcp_remote", "docs")["needs_secret"] is False
    from rinari.mcp.config import stored_config

    config = stored_config(hub.ctx.mcp_server_repo.find("docs", "global"))
    resolve = hub.services.credentials.resolve
    assert resolve(config["auth"]["token_ref"]) == "tok-typed-by-hand"
    assert resolve(config["headers"]["X-Api-Key"]["ref"]) == "hdr-typed-by-hand"
    assert config["headers"]["X-Team"] == {"value": "core"}
    # Nothing secret is in the row itself.
    row_text = json.dumps(hub.ctx.mcp_server_repo.find("docs", "global"))
    assert "typed-by-hand" not in row_text


def test_the_envelope_scheme_binds_origin_destination_and_slot():
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    key = X25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    private = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    public_key = "x25519:" + base64.urlsafe_b64encode(public).decode().rstrip("=")
    envelope = seal({"a": 1}, origin="pc", destination="srv", slot="s:1", public_key=public_key)
    header, payload = open_sealed(envelope, private_key=private, here="srv")
    assert payload == {"a": 1} and header["from"] == "pc"
    with pytest.raises(Exception, match="another environment"):
        open_sealed(envelope, private_key=private, here="other")
    with pytest.raises(Exception, match="changed on the way"):
        open_sealed({**envelope, "from": "intruder"}, private_key=private, here="srv")
