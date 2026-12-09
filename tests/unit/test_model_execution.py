import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rinari.models.execution import destination_slot, validate
from rinari.models.router import ModelRouter
from rinari.models.types import ChatMessage, ModelRequest, Usage
from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import SystemClock


@pytest.mark.parametrize("limit", [1, 3])
def test_destination_shared_across_sessions_and_callers(tmp_path, limit):
    (tmp_path / "model-execution.json").write_text(
        json.dumps({"max_concurrency": 8, "providers": {"p": limit}})
    )
    active = peak = 0
    lock = threading.Lock()

    def call(_):
        nonlocal active, peak
        with destination_slot(tmp_path, "p"):
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1

    with ThreadPoolExecutor(max_workers=9) as executor:
        list(executor.map(call, range(12)))
    assert peak == limit


def test_cancelled_waiter_never_dispatches_or_blocks_next(tmp_path):
    (tmp_path / "model-execution.json").write_text(json.dumps({"max_concurrency": 1}))
    token = CancellationToken()
    entered = threading.Event()

    def wait():
        entered.set()
        with destination_slot(tmp_path, "p", token.throw_if_cancelled):
            pytest.fail("cancelled request dispatched")

    with ThreadPoolExecutor() as pool, destination_slot(tmp_path, "p"):
        pending = pool.submit(wait)
        entered.wait(1)
        token.cancel()
        with pytest.raises(Exception, match="cancelled"):
            pending.result(timeout=1)
    with destination_slot(tmp_path, "p"):
        pass


def test_destination_and_installations_are_independent(tmp_path):
    (tmp_path / "model-execution.json").write_text(json.dumps({"max_concurrency": 1}))
    with (
        destination_slot(tmp_path, "p"),
        destination_slot(tmp_path, "other"),
        destination_slot(tmp_path / "another-install", "p"),
    ):
        pass


def test_budget_reservations_are_atomic_across_threads():
    parent = BudgetMeter(TurnBudgetLimits(max_model_calls=3), SystemClock())
    child = parent.spawn_child()
    others = [parent.spawn_child() for _ in range(4)]

    def reserve(meter):
        try:
            meter.reserve_model_call()
            meter.note_usage(Usage(2, 3))
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor() as executor:
        # One meter's own ceiling holds under concurrent reservations.
        assert sum(executor.map(reserve, [child] * 10)) == 3
        # Each child has its own ceiling; the parent's ledger stays exact.
        assert sum(executor.map(reserve, others * 2)) == 8
    assert (parent.model_calls, parent.input_tokens, parent.output_tokens) == (11, 22, 33)


def test_generation_inherits_model_and_explicit_request_wins(tmp_path):
    router = ModelRouter.__new__(ModelRouter)
    router.adapter = lambda p: SimpleNamespace(default_max_tokens=None)
    router._providers = SimpleNamespace(_ctx=SimpleNamespace(home=tmp_path))
    provider = SimpleNamespace(
        type="custom", endpoint=None, settings={"generation": {"max_tokens": 10000}}
    )
    model = SimpleNamespace(
        id="m",
        provider_model_id="remote",
        capabilities=None,
        settings={"generation": {"max_tokens": 18000}},
    )
    request = ModelRequest(model="m", messages=(ChatMessage.user("hi"),))
    assert router.generation_request(provider, model, request).max_tokens == 18000
    (tmp_path / "model-execution.json").write_text(json.dumps({"models": {"m": 22000}}))
    assert router.generation_request(provider, model, request).max_tokens == 22000
    assert (
        router.generation_request(provider, model, replace(request, max_tokens=99)).max_tokens == 99
    )


def test_unconfigured_generation_omits_vision_cap(tmp_path):
    router = ModelRouter.__new__(ModelRouter)
    router.adapter = lambda p: SimpleNamespace(default_max_tokens=None)
    router._providers = SimpleNamespace(_ctx=SimpleNamespace(home=tmp_path))
    result = router.generation_request(
        SimpleNamespace(type="custom", endpoint=None, settings={}),
        SimpleNamespace(id="m", provider_model_id="remote", settings={}, capabilities=None),
        ModelRequest(model="m", messages=(ChatMessage.user("image"),)),
    )
    assert result.max_tokens is None


@pytest.mark.parametrize(
    "value", [{"max_concurrency": 0}, {"providers": []}, {"models": {"m": -1}}]
)
def test_invalid_policy_rejected(value):
    with pytest.raises(ValueError):
        validate(value)


@pytest.mark.parametrize(
    ("known", "expected"), [(128_000, 32_000), (20_000, 20_000), (4_096, 8192), (None, 8192)]
)
def test_a_provider_that_needs_a_limit_gets_what_the_model_can_write(tmp_path, known, expected):
    """G-1: Opus was cut at the adapter's 8192 while the catalog said 128k."""
    router = ModelRouter.__new__(ModelRouter)
    router.adapter = lambda p: SimpleNamespace(default_max_tokens=8192)
    router._providers = SimpleNamespace(_ctx=SimpleNamespace(home=tmp_path))
    capabilities = {"max_output_tokens": known} if known else None
    result = router.generation_request(
        SimpleNamespace(type="custom", endpoint=None, settings={}),
        SimpleNamespace(id="m", provider_model_id="remote", settings={}, capabilities=capabilities),
        ModelRequest(model="m", messages=(ChatMessage.user("write a lot"),)),
    )
    assert result.max_tokens == expected
