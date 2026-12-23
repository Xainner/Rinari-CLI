"""What the clients read of the models, and how they know it is old
(2026-12 review, phase 3).

Everything here goes through the protocol. The provider is a list the test
writes, and the fields are checked against what the schema says of them, which
is where the clients take their types from.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from rinari.application.introspection import Introspection
from rinari.application.vision import remember_vision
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


# -- what reading a list changed ----------------------------------------------------------


def _refreshed(server, provider: str = "main", **params) -> dict:
    return _call(server, "model.refresh", provider=provider, **params)["providers"][provider]


def test_a_refresh_tells_what_changed_apart_from_its_totals(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.refresh", provider="main", add_new=True)
    a = _saved(services)["mx-a"].id
    told = []
    for offer in (["mx-b", "mx-c"], ["mx-b", "mx-c"], ["mx-a", "mx-b", "mx-c"]):
        lists.offer(offer)
        told.append(_refreshed(server, add_new=True))
    c = _saved(services)["mx-c"].id
    for result in told:
        _fits(
            {k: result[k] for k in SCHEMA["$defs"]["modelListUpdate"]["properties"]},
            "modelListUpdate",
        )
        assert result["coverage"] == "complete" and result["detail"] == ""
        assert result["error"] is None and result["error_kind"] is None
    assert [result["counts"] for result in told] == [
        {"new": 1, "unlisted": 1, "recovered": 0, "changed": 0},
        {"new": 0, "unlisted": 0, "recovered": 0, "changed": 0},
        {"new": 0, "unlisted": 0, "recovered": 1, "changed": 0},
    ]
    assert told[0]["changes"] == {"new": [c], "unlisted": [a], "recovered": [], "changed": []}
    # The totals say how things stand, and still say it when nothing changed.
    assert [result["marked_unavailable"] for result in told] == [1, 1, 0]
    assert [result["saved"] for result in told] == [3, 3, 3]
    assert told[0]["revision"] == told[1]["revision"] < told[2]["revision"]


def test_a_refresh_that_got_no_list_tells_the_kind_of_its_failure(services, server, lists) -> None:
    lists.offer(["mx-a"])
    _call(server, "model.discover", provider="main")
    lists.offer(httpx.Response(401, json={"error": {"message": "sign in again"}}))
    failed = _refreshed(server)
    assert failed["error_kind"] == "AUTH" and "sign in again" in failed["error"]
    assert failed["coverage"] is None and set(failed["counts"].values()) == {0}
    # One that is off is no failure, and nothing was asked.
    _call(server, "provider.update", ref="main", enabled=False)
    asked = len(lists.asked)
    off = _refreshed(server)
    assert (off["error"], off["error_kind"], len(lists.asked)) == ("disabled", None, asked)


def test_the_first_list_after_an_update_is_no_news_when_it_confirms(
    services, server, lists
) -> None:
    """A model saved by an earlier version has no note of being listed. That the
    next list names it changes nothing of what the owner sees."""
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    services.ctx.db.execute("UPDATE models SET origin = NULL, listed = NULL")
    services.ctx.db.execute("DELETE FROM provider_catalogs")
    before = _shown(server)
    revision = _call(server, "model.list")["revision"]
    server.drain_events()
    result = _refreshed(server)
    assert set(result["counts"].values()) == {0} and result["revision"] == revision
    assert _news(server) == []
    after = _shown(server)
    assert {k: v["selection"] for k, v in after.items()} == {
        k: v["selection"] for k, v in before.items()
    }


# -- a discovery that finished ---------------------------------------------------------------


def _finished(server, job_id: str) -> dict:
    """The payload the job ended with, whichever way."""
    for _ in range(500):
        for item in server.drain_events():
            if item["event"].startswith("model.discovery.") and item["payload"]["job_id"] == job_id:
                return {"event": item["event"], **item["payload"]}
        time.sleep(0.01)
    raise AssertionError("the discovery never ended")


def _discover(server, provider: str = "main") -> dict:
    started = _call(server, "model.discovery.start", provider=provider)
    assert started["cached"] is False and started["status"] == "running"
    return _finished(server, started["job_id"])


def test_a_fresh_discovery_is_shared_and_tells_what_it_changed(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    done = _discover(server)
    assert done["event"] == "model.discovery.completed"
    assert done["added"] == {"main": ["mx-a", "mx-b"]}
    _fits(done["updates"]["main"], "modelListUpdate")
    assert done["updates"]["main"]["counts"]["new"] == 2
    asked = len(lists.asked)
    again = _call(server, "model.discovery.start", provider="main")
    assert again["cached"] is True and again["job_id"] == done["job_id"]
    assert [m["provider_model_id"] for m in again["providers"]["main"]] == ["mx-a", "mx-b"]
    # By another name, and the active provider when none is named: it is the same one.
    by_id = _call(server, "model.discovery.start", provider=services.providers.get("main").id)
    assert by_id["job_id"] == done["job_id"]
    services.providers.use("main")
    assert _call(server, "model.discovery.start")["job_id"] == done["job_id"]
    assert len(lists.asked) == asked


def _another_key(services, server) -> None:
    _call(server, "provider.update", ref="main", secret="sk-second-not-real")


def _another_address(services, server) -> None:
    _call(server, "provider.update", ref="main", endpoint=f"{catalog.HOST}/beta")


def _off_and_on(services, server) -> None:
    for enabled in (False, True):
        _call(server, "provider.update", ref="main", enabled=enabled)


def _by_hand(services, server) -> None:
    assert _refreshed(server)["counts"]["unlisted"] == 1


def _by_another_program(services, server) -> None:
    assert services.models.refresh("main")["main"].changes.counts()["unlisted"] == 1


@pytest.mark.parametrize(
    "change", [_by_hand, _by_another_program, _another_key, _another_address, _off_and_on]
)
def test_an_old_discovery_never_brings_its_list_back(services, server, lists, change) -> None:
    lists.offer(["mx-a", "mx-b"])
    _discover(server)
    lists.offer(["mx-b"])
    change(services, server)
    done = _discover(server)
    assert [m["provider_model_id"] for m in done["providers"]["main"]] == ["mx-b"]
    assert _shown(server)["mx-a"]["selectable"] is False


def test_an_old_discovery_does_not_hide_that_the_list_cannot_be_read(server, lists) -> None:
    lists.offer(["mx-a"])
    _discover(server)
    lists.offer(httpx.Response(503, json={"error": {"message": "busy"}}))
    assert _refreshed(server)["error_kind"] == "SERVER_ERROR"
    assert _discover(server)["event"] == "model.discovery.failed"
    lists.offer(["mx-a"])
    assert _discover(server)["event"] == "model.discovery.completed"


def test_a_discovery_under_way_is_shared_only_while_the_setup_is_the_same(
    services, server, lists
) -> None:
    held, go = threading.Event(), threading.Event()

    def wait() -> None:
        held.set()
        assert go.wait(10)

    lists.offer(["mx-old"])
    lists.meanwhile = [wait]
    first = _call(server, "model.discovery.start", provider="main")
    assert held.wait(10)
    same = _call(server, "model.discovery.start", provider="main")
    assert (same["job_id"], same["status"]) == (first["job_id"], "running")
    running = _call(server, "runtime.snapshot.get")["snapshot"]["model_discovery_jobs"]
    assert [set(job) for job in running] == [{"job_id", "provider", "status", "started_at"}]

    _another_key(services, server)
    lists.offer(["mx-new"])
    other = _call(server, "model.discovery.start", provider="main")
    assert other["job_id"] != first["job_id"]
    _finished(server, other["job_id"])
    go.set()
    # The first one found its setup gone and asked again: no list of the old account.
    for _ in range(500):
        if not _call(server, "runtime.snapshot.get")["snapshot"]["model_discovery_jobs"]:
            break
        time.sleep(0.01)
    assert set(_saved(services)) == {"mx-new"}


def test_a_discovery_that_failed_tells_its_kind_and_is_tried_again(server, lists) -> None:
    lists.offer(httpx.Response(401, json={"error": {"message": "sign in again"}}))
    failed = _discover(server)
    assert failed["event"] == "model.discovery.failed"
    assert failed["error"]["kind"] == "AUTH" and failed["error"]["retryable"] is True
    lists.offer(["mx-a"])
    assert _discover(server)["event"] == "model.discovery.completed"
    unknown = _discover(server, "nobody")
    assert unknown["event"] == "model.discovery.failed" and "nobody" in unknown["error"]["message"]


def test_finished_discoveries_do_not_pile_up(server, lists, monkeypatch) -> None:
    monkeypatch.setattr("rinari.engine_protocol.server.DISCOVERY_KEPT_S", 0)
    lists.offer(["mx-a"])
    for _ in range(3):
        _discover(server)
    assert len(server._model_jobs) == 1


# -- what the event says -------------------------------------------------------------------------


def test_every_change_is_told_in_the_words_of_the_schema(services, server, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    lists.offer([{"id": "mx-a", "context_length": 128_000}])
    _call(server, "model.refresh", provider="main")
    _call(server, "model.alias", ref="mx-a", new_alias="favourite")
    _call(server, "model.test", ref="mx-b")
    _call(server, "model.remove", ref="mx-b")
    told = _news(server)
    assert [news["reason"] for news in told] == [
        "added",
        "refreshed",
        "renamed",
        "checked",
        "hidden",
    ]
    for news in told:
        _fits(news, "modelsChanged")
    assert told[1]["counts"] == {"new": 0, "unlisted": 1, "recovered": 0, "changed": 1}
    assert [news["revision"] for news in told] == sorted({news["revision"] for news in told})


# -- everything else the lists show ----------------------------------------------------------------


@pytest.fixture
def settled(services, server, lists):
    """Two providers, one model in use, and every window up to date."""
    lists.offer(["mx-a", "mx-b"])
    _call(server, "model.discover", provider="main")
    lists.offer(["mx-c"], catalog.OTHER)
    _provider(services, "part", catalog.OTHER)
    _call(server, "model.discover", provider="part")
    _call(server, "model.use", ref="mx-a")
    server.drain_events()
    return _call(server, "model.list")["revision"]


def _a_new_name(services, server) -> None:
    _call(server, "provider.update", ref="main", alias="mine")


def _turned_off(services, server) -> None:
    _call(server, "provider.update", ref="part", enabled=False)


def _signed_out(services, server) -> None:
    _call(server, "provider.auth.logout", ref="main")


def _removed(services, server) -> None:
    _call(server, "provider.remove", ref="part")


def _another_in_use(services, server) -> None:
    _call(server, "model.use", ref="mx-b")


def _another_provider_in_use(services, server) -> None:
    _call(server, "provider.use", ref="part")


def _what_it_sees(services, server) -> None:
    seen = {_saved(services)["mx-b"].id: True}
    _call(server, "vision.settings.set", model_overrides=seen)


@pytest.mark.parametrize(
    "change",
    [
        _a_new_name,
        _another_key,
        _another_address,
        _turned_off,
        _signed_out,
        _removed,
        _another_in_use,
        _another_provider_in_use,
        _what_it_sees,
    ],
)
def test_what_a_request_changed_reaches_every_window_once(
    services, server, settled, change
) -> None:
    change(services, server)
    (news,) = _news(server)
    _fits(news, "modelsChanged")
    assert news["reason"] == "updated" and news["revision"] > settled
    after = _call(server, "model.list", known_revision=settled)
    assert "unchanged" not in after and after["revision"] == news["revision"]
    _call(server, "provider.list")
    assert _news(server) == []


def test_a_request_that_changes_nothing_tells_nothing(services, server, settled) -> None:
    _call(server, "model.use", ref="mx-a")
    _call(server, "provider.use", ref="main")
    _call(server, "provider.update", ref="main", enabled=True)
    _call(server, "provider.update", ref="main", settings={}, endpoint=catalog.HOST)
    _call(server, "vision.settings.set", mode="automatic")
    for method in ("provider.list", "model.list", "vision.settings.get", "models.roles.get"):
        _call(server, method)
    assert _news(server) == []
    assert _call(server, "model.list", known_revision=settled)["unchanged"] is True


def test_what_another_program_changed_is_told_with_the_next_request(
    services, server, settled
) -> None:
    services.models.alias("mx-b", "favourite")
    assert _news(server) == []
    _call(server, "model.capabilities", provider="main", provider_model_id="mx-a")
    assert [news["reason"] for news in _news(server)] == ["updated"]
    _call(server, "model.list")
    assert _news(server) == []


def test_the_revision_follows_what_a_turn_learned_and_what_was_downloaded(
    services, lists, settled
) -> None:
    model = _saved(services)["mx-b"]
    raised, last = [], settled

    def after(name: str) -> None:
        nonlocal last
        now = services.ctx.catalog_repo.revision()
        if now != last:
            raised.append(name)
        last = now

    for name in ("learned", "learned again"):
        remember_vision(services, model.id, False)
        after(name)
    public = {"openai": {"models": {"mx-b": {"limit": {"context": 64_000}}}}}
    lists.says = httpx.Response(200, json=public)
    for name in ("downloaded", "downloaded again"):
        services.models.refresh(public_catalog=True)
        after(name)
    lists.says = httpx.Response(503)
    services.models.refresh(public_catalog=True)
    after("not downloaded")
    assert "error" in services.models.last_catalog_refresh
    assert raised == ["learned", "downloaded"]
