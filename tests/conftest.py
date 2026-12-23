"""Tests use isolated credential storage unless a case explicitly overrides it."""

import threading

import pytest


@pytest.fixture(autouse=True)
def isolate_native_credential_store(monkeypatch):
    monkeypatch.setenv("RINARI_KEYRING", "0")


@pytest.fixture(autouse=True)
def isolate_opened_copies(monkeypatch, tmp_path):
    """The Engine cleans them when it starts: never the ones of whoever tests."""
    monkeypatch.setattr("rinari.shared.open_copies.root", lambda: tmp_path / "rinari-open")


@pytest.fixture(autouse=True)
def instant_model_retries(monkeypatch):
    """A transient model failure is retried without the real wait."""
    monkeypatch.setattr("rinari.runtime.agent.MODEL_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr("rinari.runtime.agent.MAX_RETRY_AFTER_S", 0.0)


@pytest.fixture(autouse=True)
def titles_in_order(monkeypatch, request):
    """Scripted models answer in order; a title asked beside the turn would race
    for their answers. Cases marked `background_title` keep it beside (V2-4)."""
    if request.node.get_closest_marker("background_title") is None:
        monkeypatch.setattr("rinari.cli.agent_runtime.TITLE_IN_BACKGROUND", False)


def pytest_configure(config):
    config.addinivalue_line("markers", "fake_answers: a real tool name answers with a stub")
    config.addinivalue_line(
        "markers", "background_title: ask the conversation title beside the turn (V2-4)"
    )


_start_thread = threading.Thread.start


def _start_owned_thread(thread):
    """A thread belongs to the test that started it, and so does one it starts."""
    thread.rinari_test = getattr(threading.current_thread(), "rinari_test", _running_test)
    _start_thread(thread)


threading.Thread.start = _start_owned_thread
_running_test: object = None


class _ReportsOf(set):
    """What one test saw: an answer a thread of an earlier one gave is nobody's."""

    def __init__(self, test):
        super().__init__()
        self.test = test

    def add(self, item):
        if getattr(threading.current_thread(), "rinari_test", self.test) is self.test:
            super().add(item)


@pytest.fixture(autouse=True)
def built_in_answers_keep_their_contract(request, monkeypatch):
    """A built-in that answers without a field its contract requires, or with
    another type, fails the test that saw it (at run time it is only logged).
    Cases marked `fake_answers` replace a real tool's handler with a stub."""
    global _running_test
    _running_test = object()
    reported = _ReportsOf(_running_test)
    monkeypatch.setattr("rinari.tools.output_contracts.reported", reported)
    yield
    broken = sorted(reported)
    if broken and request.node.get_closest_marker("fake_answers") is None:
        pytest.fail(f"answers that break their contract: {broken}", pytrace=False)
