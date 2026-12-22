"""What the terminal says of the models of a provider (2026-12 review, phases 2-3).

The commands run whole on a home of their own, against a provider whose list
the test writes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from rich.console import Console
from typer.testing import CliRunner

from rinari.cli import slash
from rinari.cli.main import app
from rinari.shared.paths import ENV_HOME, ensure_layout
from tests.unit import test_model_catalog as catalog

lists = catalog.lists
services = catalog.services


@pytest.fixture
def rinari(tmp_path, monkeypatch, lists):
    """`rinari <words>`: what it prints, or its data with `data=True`."""
    home = tmp_path / "rinari-home"
    monkeypatch.setenv(ENV_HOME, str(home))
    monkeypatch.setenv("RINARI_KEYRING", "0")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    ensure_layout(home)
    monkeypatch.setattr(
        "rinari.cli.deps.shared_client",
        lambda *_a, **_k: httpx.Client(transport=httpx.MockTransport(lists)),
    )

    def run(words: str, *, answers: str | None = None, data: bool = False, fails: bool = False):
        found = CliRunner().invoke(app, ["--json"] * data + words.split(), input=answers)
        assert (found.exit_code != 0) is fails, found.output
        return json.loads(found.output)["data"] if data else found.output

    run(f"providers add custom --name main --endpoint {catalog.HOST} --no-auth")
    return run


def _status(rinari) -> dict[str, str]:
    """The STATUS column of `models list`, by alias."""
    title, *rows = rinari("models list").splitlines()
    start, end = title.index("STATUS"), title.index("ACTIVE")
    return {row.split()[0]: row[start:end].strip() for row in rows}


def _pick(rinari, model: str) -> str:
    return rinari("models pick --provider main", answers=f"{model}\n")


def test_the_list_and_a_refresh_say_what_changed_and_what_each_model_is_worth(
    rinari, lists
) -> None:
    lists.offer(["mx-a", "mx-b"])
    _pick(rinari, "mx-a")
    _pick(rinari, "mx-b")
    rinari("models add --provider main --model mx-mine --name mine")
    assert _status(rinari) == {"mx-a": "available", "mx-b": "available", "mine": "not verified"}

    lists.offer(["mx-b"])
    said = "main: 1/3 available, 2 marked unavailable"
    assert rinari("models refresh").strip() == f"{said} · 1 no longer listed"
    assert rinari("models refresh").strip() == said
    assert _status(rinari)["mx-a"] == "no longer listed"
    assert _status(rinari)["mine"] == "not verified"
    for tested in ("mx-a", "mine"):
        rinari(f"models test {tested}")
        assert _status(rinari)[tested] == "works, unlisted"

    lists.offer(["mx-a", "mx-b"])
    told = rinari("models refresh", data=True)["main"]
    assert told["counts"] == {"new": 0, "unlisted": 0, "recovered": 1, "changed": 0}
    assert told["coverage"] == "complete" and told["marked_unavailable"] == 1
    lists.offer(httpx.Response(200, json={"data": [{"id": "mx-b"}], "next": "page-2"}))
    assert "(partial list: " in rinari("models refresh")
    assert _status(rinari)["mx-a"] == "available"

    rinari("providers disable main")
    assert set(_status(rinari).values()) == {"provider off"}
    assert rinari("models refresh").strip() == "main: turned off, not asked"


def test_a_list_that_cannot_be_read_is_no_list_without_models(rinari, lists) -> None:
    lists.offer(["mx-a"])
    _pick(rinari, "mx-a")
    lists.offer(httpx.Response(401, json={"error": {"message": "sign in again"}}))
    said = rinari("models refresh")
    assert "could not be read, its saved models stay as they were" in said
    assert "sign in again" in said and "unavailable" not in said
    assert _status(rinari)["mx-a"] == "available"


def test_a_model_picked_from_the_providers_list_is_the_providers(rinari, lists) -> None:
    lists.offer([{"id": "mx-a", "context_length": 64_000}, "mx-b"])
    _pick(rinari, "1")
    picked = rinari("models show mx-a", data=True)
    assert (picked["origin"], picked["selectable"]) == ("discovered", True)
    assert picked["selection"]["reason"] == "listed" and picked["active"] is True
    assert picked["settings"]["discovered_capabilities"] == {"max_context_tokens": 64_000}
    # One typed that the list does not name is the owner's.
    _pick(rinari, "mx-typed")
    typed = rinari("model show", data=True)
    assert (typed["origin"], typed["selection"]["reason"]) == ("manual", "not_verified")

    lists.offer(["mx-b"])
    rinari("models refresh")
    assert "no longer lists" in rinari("model use mx-a", fails=True)
    # Its list names it again: picking it there is enough, with nothing to refresh.
    lists.offer(["mx-a", "mx-b"])
    assert "Model 'mx-a' saved and active on 'main'" in _pick(rinari, "mx-a")


def test_what_a_provider_offers_is_shown_without_adding_it(rinari, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    assert "main: 2 models discovered" in rinari("models available --provider main")
    assert rinari("models list", data=True) == []


def test_a_provider_shows_how_many_models_can_be_chosen_and_how_old_its_list_is(
    rinari, lists
) -> None:
    def shown() -> dict[str, str]:
        rows = rinari("providers show main").splitlines()
        return {row[:12].strip(): row[12:] for row in rows}

    assert (shown()["models"], shown()["list"]) == ("0 saved, 0 can be chosen", "not read yet")
    lists.offer(["mx-a", "mx-b"])
    _pick(rinari, "mx-a")
    _pick(rinari, "mx-b")
    lists.offer(["mx-b"])
    rinari("models refresh")
    good = shown()
    assert good["models"] == "2 saved, 1 can be chosen"
    assert good["list"].startswith("complete, read 20") and "could not" not in good["list"]
    lists.offer(httpx.Response(401, json={"error": {"message": "sign in again"}}))
    rinari("models refresh")
    later = shown()["list"]
    assert later.startswith(good["list"] + ", could not be read 20") and later.endswith("(AUTH)")
    told = rinari("providers show main", data=True)
    assert (told["model_count"], told["selectable_count"]) == (2, 1)
    assert told["catalog"]["error"] == "AUTH"


def test_a_session_marks_the_models_that_cannot_be_chosen(services, lists) -> None:
    lists.offer(["mx-a", "mx-b"])
    services.models.discover("main")
    lists.offer(["mx-b"])
    services.models.refresh("main")
    provider = services.providers.get("main")
    record = SimpleNamespace(provider_id=provider.id, model_id=catalog._saved(services)["mx-a"].id)
    console = Console(record=True, width=100)
    slash.handle(SimpleNamespace(record=record, services=services), console, "/model")
    assert console.export_text().splitlines() == [
        " * mx-a  (mx-a)  no longer listed",
        "   mx-b  (mx-b)",
    ]
