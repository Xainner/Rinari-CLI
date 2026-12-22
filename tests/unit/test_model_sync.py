"""What the clients read of the models, and how they know it is old
(2026-12 review, phase 3).

Everything here goes through the protocol. The provider is a list the test
writes, and the fields are checked against what the schema says of them, which
is where the clients take their types from.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from rinari.application.introspection import Introspection
from rinari.engine_protocol import protocol
from tests.unit import test_model_catalog as catalog
from tests.unit import test_model_selection as selection

lists = catalog.lists
services = catalog.services
server = catalog.server
_call = catalog._call
_news = catalog._news
_provider = catalog._provider
_saved = catalog._saved
public = selection.public

SCHEMA = json.loads((Path(protocol.__file__).parent / "schema/v1.json").read_text(encoding="utf-8"))


def _fits(value: object, name: str) -> None:
    """`value` has the fields and the words the schema gives to `name`."""
    _matches(value, SCHEMA["$defs"][name], name)
    assert name in SCHEMA["x-codegen-definitions"]


def _matches(value: object, rule: dict, where: str) -> None:
    if "$ref" in rule:
        return _matches(value, SCHEMA["$defs"][rule["$ref"].rsplit("/", 1)[1]], where)
    if "enum" in rule:
        assert value in rule["enum"], (where, value)
    kinds = rule.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        types = {
            "object": dict,
            "array": list,
            "string": str,
            "boolean": bool,
            "integer": int,
            "null": type(None),
        }
        assert type(value) in [types[kind] for kind in kinds], (where, value)
    if isinstance(value, dict) and "properties" in rule:
        assert set(rule.get("required", ())) <= set(value) <= set(rule["properties"]), where
        for key, item in value.items():
            _matches(item, rule["properties"][key], f"{where}.{key}")
    if isinstance(value, list) and "items" in rule:
        for item in value:
            _matches(item, rule["items"], f"{where}[]")
    return None


def _shown(server, provider: str = "main") -> dict[str, dict]:
    """The models of a provider, as Settings asks for them."""
    found = _call(server, "model.list", provider=provider, include_disabled=True)
    return {model["provider_model_id"]: model for model in found["models"]}


def _card(server, alias: str = "main") -> dict:
    found = _call(server, "provider.list")["providers"]
    return next(provider for provider in found if provider["alias"] == alias)


def _partly(*ids: str) -> httpx.Response:
    """A list that says there is more, and not how to read it."""
    return httpx.Response(200, json={"data": [{"id": i} for i in ids], "next": "page-2"})


# -- why each one can or cannot be chosen ------------------------------------------------


def test_a_client_reads_what_each_model_is_worth(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b", "mx-c"])
    _call(server, "model.discover", provider="main")
    lists.offer(["mx-a"])
    _call(server, "model.refresh", provider="main")
    _call(server, "model.test", ref="mx-b")
    _provider(services, "part", catalog.OTHER)
    lists.offer(_partly("mx-seen"), catalog.OTHER)
    _call(server, "model.discover", provider="part")
    for name in ("mx-mine", "mx-tried"):
        _call(server, "model.add", provider="part", provider_model_id=name, alias=name)
    _call(server, "model.test", ref="mx-tried")

    main, part = _shown(server), _shown(server, "part")
    told = {
        name: (model["selectable"], *(model["selection"][k] for k in ("reason", "verified")))
        for name, model in {**main, **part}.items()
    }
    assert told == {
        "mx-a": (True, "listed", True),
        "mx-b": (True, "works_unlisted", True),
        "mx-c": (False, "unlisted", False),
        "mx-seen": (True, "listed", True),
        "mx-mine": (True, "not_verified", False),
        "mx-tried": (True, "answered", True),
    }
    assert main["mx-a"]["selection"]["actions"] == []
    assert main["mx-b"]["selection"]["actions"] == ["test"]
    assert main["mx-c"]["selection"]["actions"] == ["test", "choose_another"]
    assert part["mx-mine"]["selection"]["actions"] == ["test", "refresh"]
    _call(server, "provider.update", ref="part", enabled=False)
    off = _shown(server, "part")["mx-seen"]
    assert off["selectable"] is False
    assert off["selection"]["reason"] == "provider_off"
    assert off["selection"]["actions"] == ["enable_provider", "choose_another"]
    for model in (*main.values(), *part.values(), off):
        _fits(model["selection"], "modelSelection")
        if model["last_check"] is not None:
            _fits(model["last_check"], "modelCheck")


def test_a_client_reads_where_a_model_came_from_and_how_it_went(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    _call(server, "model.add", provider="main", provider_model_id="mx-mine", alias="mine")
    lists.offer(["mx-a"])
    _call(server, "model.refresh", provider="main")
    lists.says = httpx.Response(500, json={"error": {"message": "the secret of the failure"}})
    _call(server, "model.test", ref="mx-b")

    shown = _shown(server)
    assert [shown[i]["origin"] for i in ("mx-a", "mx-b", "mx-mine")] == [
        "discovered",
        "discovered",
        "manual",
    ]
    a, b, mine = shown["mx-a"], shown["mx-b"], shown["mx-mine"]
    assert a["listed_at"] > b["listed_at"] and a["unlisted_at"] is None
    assert b["unlisted_at"] == a["listed_at"]
    assert (a["last_check"], a["last_success_at"]) == (None, None)
    assert mine["listed_at"] is None
    failed = b["last_check"]
    assert (failed["kind"], failed["ok"], failed["error"]) == ("test", False, "SERVER_ERROR")
    assert b["last_success_at"] is None
    lists.says = catalog._said("OK")
    _call(server, "model.test", ref="mx-b")
    worked = _shown(server)["mx-b"]
    assert worked["last_check"]["ok"] is True and worked["last_check"]["error"] is None
    assert worked["last_success_at"] == worked["last_check"]["at"] > worked["unlisted_at"]
    # What an older client reads of it does not change with a test.
    assert worked["availability"] == b["availability"] == "unavailable"


def test_the_uses_of_a_model_follow_what_the_owner_and_the_catalogue_say(
    services, server, lists, public
) -> None:
    public["mx-talks"] = {
        "tool_call": True,
        "modalities": {"input": ["text"], "output": ["text"]},
    }
    public["mx-draws"] = {"modalities": {"input": ["text"], "output": ["image"]}}
    lists.offer([*public, "mx-nobody-knows"])
    _call(server, "model.discover", provider="main")
    uses = {name: model["selection"]["uses"] for name, model in _shown(server).items()}
    assert uses["mx-talks"] == {
        "chat": True,
        "subagent": True,
        "fallback": True,
        "auxiliary": True,
        "vision": False,
        "image": False,
    }
    assert uses["mx-draws"]["chat"] is False and uses["mx-draws"]["image"] is True
    assert set(uses["mx-nobody-knows"].values()) == {None}

    talks = _saved(services)["mx-talks"]
    _call(server, "vision.settings.set", model_overrides={talks.id: True})
    assert _shown(server)["mx-talks"]["selection"]["uses"]["vision"] is True
    # A file that cannot be read takes nothing away but the owner's word on it.
    (services.ctx.home / "vision.json").write_text("{broken", encoding="utf-8")
    assert _shown(server)["mx-talks"]["selection"]["uses"]["vision"] is False


def test_who_assigns_a_model_reads_the_same_rule(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    lists.offer(["mx-b"])
    _call(server, "model.refresh", provider="main")
    asked = _call(server, "model.capabilities", provider="main", provider_model_id="mx-a")
    assert asked["selectable"] is False and asked["selection"]["reason"] == "unlisted"
    assert asked["availability"] == "unavailable"
    # And Rinari, when she is asked about her own models.
    view = Introspection(services).status(include_models=True)
    rows = {row["alias"]: row for row in view["models"]}
    assert rows["mx-a"]["selection"] == "unlisted" and "selection" not in rows["mx-b"]


# -- how old the list is -----------------------------------------------------------------


def test_a_list_that_cannot_be_read_again_says_why_and_how_old_it_is(
    services, server, lists
) -> None:
    before = _card(server)
    assert before["catalog"] == {
        "coverage": None,
        "answered_at": None,
        "complete_at": None,
        "checked_at": None,
        "error": None,
    }
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    good = _card(server)
    _fits(good["catalog"], "modelCatalogState")
    assert good["catalog"]["coverage"] == "complete" and good["catalog"]["error"] is None
    assert good["catalog"]["answered_at"] == good["catalog"]["complete_at"]
    assert (good["model_count"], good["selectable_count"]) == (2, 2)
    revision = _call(server, "provider.list")["revision"]

    for answer, why in (
        (httpx.Response(401, json={"error": {"message": "expired sk-first-not-real"}}), "AUTH"),
        (httpx.Response(503, json={"error": {"message": "busy"}}), "SERVER_ERROR"),
        (httpx.Response(200, json={"message": "hello"}), "NO_LIST"),
        (httpx.Response(404, json={"error": {"message": "models not found"}}), "NO_LIST"),
    ):
        lists.offer(answer)
        result = _call(server, "model.refresh", provider="main")["providers"]["main"]
        assert result["error"]
        card = _card(server)
        _fits(card["catalog"], "modelCatalogState")
        assert card["catalog"]["error"] == why
        # What it was good for stands, with its own date.
        assert card["catalog"]["coverage"] == "complete"
        assert card["catalog"]["answered_at"] == good["catalog"]["answered_at"]
        assert card["catalog"]["checked_at"] > good["catalog"]["checked_at"]
        assert (card["model_count"], card["selectable_count"]) == (2, 2)
        assert all(model["selectable"] for model in _shown(server).values())
        assert "sk-first" not in json.dumps(card)
    assert _call(server, "provider.list")["revision"] == revision

    lists.offer(_partly("mx-a"))
    _call(server, "model.refresh", provider="main")
    part = _card(server)["catalog"]
    assert part["coverage"] == "partial" and part["error"] is None
    assert part["answered_at"] > part["complete_at"] == good["catalog"]["complete_at"]


def test_a_provider_says_how_many_of_its_models_can_be_chosen(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b", "mx-c"])
    _call(server, "model.discover", provider="main")
    lists.offer(["mx-b", "mx-c"])
    _call(server, "model.refresh", provider="main")
    assert [_card(server)[k] for k in ("model_count", "selectable_count")] == [3, 2]
    snapshot = _call(server, "runtime.snapshot.get")["snapshot"]
    (told,) = snapshot["providers"]
    assert (told["model_count"], told["selectable_count"]) == (3, 2)
    assert told["catalog"] == _card(server)["catalog"]
    assert snapshot["models_revision"] == _call(server, "model.list")["revision"]
    _call(server, "provider.update", ref="main", enabled=False)
    assert [_card(server)[k] for k in ("model_count", "selectable_count")] == [3, 0]


# -- whether what a client shows is old ----------------------------------------------------


def test_a_client_asks_whether_its_list_is_old_without_reading_it_again(
    services, server, lists
) -> None:
    lists.offer(["mx-a"])
    _call(server, "model.discover", provider="main")
    first = _call(server, "model.list")
    assert [model["alias"] for model in first["models"]] == ["mx-a"]
    assert "unchanged" not in first
    same = _call(server, "model.list", known_revision=first["revision"])
    assert same == {"models": [], "revision": first["revision"], "unchanged": True}
    # Another program on the same home, which tells this one nothing.
    services.models.alias("mx-a", "favourite")
    after = _call(server, "model.list", known_revision=first["revision"])
    assert after["revision"] > first["revision"] and "unchanged" not in after
    assert [model["alias"] for model in after["models"]] == ["favourite"]


def test_a_revision_that_is_no_number_is_refused(server) -> None:
    for wrong in ("3", True, 1.5):
        line = {"id": f"r{wrong}", "method": "model.list", "params": {"known_revision": wrong}}
        assert server.handle_line(json.dumps(line))["error"]["code"] == "INVALID_PARAMS"


def test_the_clients_are_told_that_this_engine_says_all_that() -> None:
    assert protocol.CAPABILITIES["model_catalog_v1"] is True
