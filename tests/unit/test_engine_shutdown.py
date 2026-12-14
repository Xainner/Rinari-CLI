"""Closing the Engine waits for its background ticks.

The `ui:e2e` logs of 2026-12-14 showed «agency board tick failed …
sqlite3.ProgrammingError: Cannot operate on a closed database»: the server
never stopped the Agency board, and a tick still running read the database
after it closed. The scheduler and the resume loop stopped without waiting
for a tick in flight either.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.engine_protocol import agency_teams, resume, schedule
from rinari.engine_protocol.server import EngineServer


@pytest.fixture
def engine(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    services = build_services(app_ctx, user_home=user_home)
    services.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    services.models.add("fake", "fake-model-1", "fake-one")
    services.providers.use("fake")
    server = EngineServer(services, user_home=user_home)
    yield server
    server.close()


@pytest.mark.parametrize(
    ("attribute", "module"),
    [("_teams", agency_teams), ("_schedule", schedule), ("_resume", resume)],
)
def test_closing_waits_for_a_tick_in_flight_and_stays_quiet(
    engine, monkeypatch, caplog, attribute, module
) -> None:
    monkeypatch.setattr(module, "TICK_S", 0.01)
    loop = getattr(engine, attribute)
    started, finished = threading.Event(), threading.Event()

    def tick(*_args, **_kwargs):
        started.set()
        time.sleep(0.3)
        finished.set()
        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    monkeypatch.setattr(loop, "tick", tick)
    loop.start()
    assert started.wait(5)
    with caplog.at_level(logging.ERROR):
        engine.close()
    assert finished.is_set(), "close returned while a tick was still running"
    assert "tick failed" not in caplog.text
