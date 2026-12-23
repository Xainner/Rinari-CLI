import json
from types import SimpleNamespace

import pytest

from rinari.artifacts.store import ArtifactStore
from rinari.context.preparation import prepare, request_size
from rinari.context.projection import ContextPreparationError, project, render
from rinari.context.service import ContextService
from rinari.models.types import ChatMessage, ModelRequest, ModelResponse, ProviderCapabilities
from rinari.prompts.assembler import AssemblerContext
from rinari.runtime.agent import AgentContext
from rinari.runtime.cancellation import CancellationToken
from rinari.storage.records import SessionRecord


def setup(app_ctx):
    now = "2026-09-13T00:00:00Z"
    app_ctx.session_repo.insert(
        SessionRecord(
            id="compact",
            kind="CHAT",
            title="test",
            project_id=None,
            project_root_snapshot=None,
            created_cwd="/tmp",
            current_cwd="/tmp",
            provider_id="",
            model_id="fake",
            profile_id="",
            mode="default",
            state="active",
            compact_state=None,
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )
    history = [ChatMessage.user("old decision " + "x" * 500), ChatMessage.assistant("yes")] * 30
    # Real messages have distinct durable identities.
    history = [ChatMessage(role=m.role, content=m.content) for m in history]
    history.append(ChatMessage.user("continue"))
    ctx = AgentContext(
        session_id="compact",
        model_ref="fake",
        tool_ctx=None,
        assembler_base=AssemblerContext(),
        history=history,
    )
    service = ContextService(app_ctx, ArtifactStore(app_ctx))
    calls = []

    def invoke(request):
        calls.append(request)
        assert not request.tools
        return ModelResponse(content="Goal: continue. Earlier decision: keep the existing design.")

    caller = SimpleNamespace(
        capabilities=lambda: ProviderCapabilities(max_context_tokens=3000), invoke=invoke
    )

    def rebuild(context):
        return ModelRequest(
            model="fake",
            messages=(ChatMessage.system(context.compact_state_text or "rules"), *context.history),
        )

    return service, ctx, caller, calls, rebuild


def test_preflight_persists_projection_without_mutating_originals(app_ctx):
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    originals = list(ctx.history)
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _, payload: events.append(payload),
        CancellationToken(),
    )
    state = app_ctx.session_repo.get(ctx.session_id).compact_state
    assert request_size(result) <= 1800
    assert project(originals, state) == ctx.history
    assert len(originals) > len(ctx.history)
    assert render(state) == ctx.compact_state_text
    assert [e["status"] for e in events] == ["started", "completed"]
    assert events[0]["compaction_id"] == events[-1]["compaction_id"]
    before = len(calls)
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert len(calls) == before


def test_failed_summary_leaves_history_and_state_unchanged(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    original = list(ctx.history)
    caller.invoke = lambda request: ModelResponse(content="")
    with pytest.raises(ContextPreparationError):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert ctx.history == original
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def _fitting(app_ctx, ctx, caller, rebuild) -> int:
    """Trim the history until the request is past the threshold but fits the window."""
    from rinari.context.preparation import input_budget, resolve_window

    window = input_budget(app_ctx, caller, rebuild(ctx), resolve_window(app_ctx, caller))
    while request_size(rebuild(ctx)) >= window * 0.95:
        ctx.history.pop(0)
    assert request_size(rebuild(ctx)) > window * 0.85
    return window


def test_a_failed_automatic_compaction_goes_on_while_the_request_fits(app_ctx):
    """Audit 2026-11 A5: the summary failing used to end the whole turn."""
    from rinari.context.preparation import MIN_CALLS_BETWEEN_COMPACTIONS

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    _fitting(app_ctx, ctx, caller, rebuild)
    original = list(ctx.history)
    caller.invoke = lambda request: ModelResponse(content="")
    events = []
    request = rebuild(ctx)
    result = prepare(
        service, ctx, request, caller, rebuild, lambda _e, p: events.append(p), CancellationToken()
    )
    assert result is request
    assert ctx.history == original
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state
    assert [e["status"] for e in events] == ["started", "failed"]
    assert events[-1]["continued"] is True
    # Not tried again on the very next call, but a few calls later.
    events.clear()
    assert (
        prepare(
            service,
            ctx,
            rebuild(ctx),
            caller,
            rebuild,
            lambda _e, p: events.append(p),
            CancellationToken(),
        )
        is not None
    )
    assert events == []
    ctx.prepared_calls += MIN_CALLS_BETWEEN_COMPACTIONS
    prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _e, p: events.append(p),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "failed"]


@pytest.mark.parametrize(("reason", "force"), [("automatic", True), ("manual", False)])
def test_a_forced_or_manual_compaction_that_fails_still_fails(app_ctx, reason, force):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    _fitting(app_ctx, ctx, caller, rebuild)
    caller.invoke = lambda request: ModelResponse(content="")
    ctx.compaction_reason = reason
    ctx.force_compaction = force
    with pytest.raises(ContextPreparationError):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())


def test_legacy_summary_does_not_invent_a_cut():
    history = [ChatMessage.user("one"), ChatMessage.assistant("two")]
    assert project(history, {"goal": "old summary"}) == history


def test_latest_owner_message_cannot_be_silently_discarded(app_ctx):
    """Too large for the window, it goes cut to its beginning and end with a line
    saying where to read it whole (lote 0.4.6): never dropped, and the compaction
    no longer fails because of it."""
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    owner = ChatMessage.user("required " * 4000)
    ctx.history.append(owner)
    result = prepare(
        service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken()
    )
    [sent] = [m for m in result.messages if m.message_id == owner.message_id]
    assert sent.content.startswith("required required")
    assert "left out here to fit the context window. Read it whole: artifact.read" in sent.content


def test_database_reload_uses_exact_persisted_projection(app_ctx):
    from rinari.application.services import build_services
    from rinari.cli.agent_runtime import _persist_new_messages, _restore_history

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    services = build_services(app_ctx)
    record = app_ctx.session_repo.get(ctx.session_id)
    originals = list(ctx.history)
    _persist_new_messages(services, record, originals, "original-turn")
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    fresh = app_ctx.session_repo.get(ctx.session_id)
    restored = _restore_history(services, fresh)
    assert [m.message_id for m in restored] == [m.message_id for m in ctx.history]
    assert len(restored) < len(originals)


def test_context_settings_preserve_manual_windows_and_existing_config(app_ctx):
    from rinari.context.settings import load, save

    service = SimpleNamespace(
        ctx=app_ctx, models=SimpleNamespace(resolve=lambda ref: SimpleNamespace(id=ref))
    )
    result = save(
        service,
        {
            "enabled": True,
            "compact_at_percent": 72,
            "model_id": None,
            "model_windows": {"configured": 64000},
        },
    )
    assert result == load(app_ctx)
    assert result["compact_at_percent"] == 72
    assert result["model_windows"] == {"configured": 64000}


def test_cancellation_does_not_publish_summary(app_ctx):
    from rinari.shared.errors import CancelledError

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    token = CancellationToken()
    original = list(ctx.history)

    def cancelled(request):
        token.cancel()
        return ModelResponse(content="summary")

    caller.invoke = cancelled
    with pytest.raises(CancelledError):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, token)
    assert ctx.history == original
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def test_normalization_separates_input_and_output_contracts():
    from rinari.context.windows import normalize

    assert normalize(
        {"context_length": 64000, "max_input_tokens": 32000, "max_output_tokens": 8192}
    ) == {"max_context_tokens": 64000, "max_input_tokens": 32000, "max_output_tokens": 8192}
    assert normalize({"context_length": True, "max_output_tokens": 4096}) == {
        "max_output_tokens": 4096
    }


def test_loop_compacts_before_first_conversation_request(app_ctx):
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.prompts.assembler import PromptAssembler
    from rinari.runtime.agent import AgentLoop
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    service, ctx, caller, calls, _rebuild = setup(app_ctx)
    loop = AgentLoop(
        caller,
        ToolRuntime(ToolRegistry(), PolicyEngine(), ApprovalEngine()),
        PromptAssembler(),
        prepare_context=service.prepare,
    )
    result = loop.turn(ctx, "continue the work")
    assert result.kind == "answer"
    assert len(calls) >= 2
    assert calls[0].messages[0].content.startswith("Summarize conversation evidence")
    assert not calls[-1].messages[0].content.startswith("Summarize conversation evidence")
    assert request_size(calls[-1]) <= 1800


def test_successive_compaction_includes_previous_summary(app_ctx):
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    previous = app_ctx.session_repo.get(ctx.session_id).compact_state
    ctx.history.extend(ChatMessage.user("new evidence " + "z" * 500) for _ in range(40))
    ctx.history.append(ChatMessage.user("continue"))
    before = len(calls)
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    state = app_ctx.session_repo.get(ctx.session_id).compact_state
    assert previous["summary"] in calls[before].messages[-1].content
    assert set(previous["covered_message_ids"]) < set(state["covered_message_ids"])
    assert state["revision"] == 2


def test_persistence_failure_does_not_change_running_projection(app_ctx, monkeypatch):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    history = list(ctx.history)

    def fail(_record):
        raise OSError("disk unavailable")

    monkeypatch.setattr(app_ctx.session_repo, "update", fail)
    with pytest.raises(OSError):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert ctx.history == history
    assert ctx.compact_state_text is None


def test_explicit_overflow_retries_only_after_reducing_context(app_ctx):
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.prompts.assembler import PromptAssembler
    from rinari.providers.errors import ProviderError, ProviderErrorCode
    from rinari.runtime.agent import AgentLoop
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    service, ctx, caller, _calls, _rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=50000)
    requests = []

    def invoke(request):
        requests.append(request)
        if len(requests) == 1:
            raise ProviderError("Too large", code=ProviderErrorCode.CONTEXT_OVERFLOW)
        return ModelResponse(content="Keep the original decision.")

    caller.invoke = invoke
    loop = AgentLoop(
        caller,
        ToolRuntime(ToolRegistry(), PolicyEngine(), ApprovalEngine()),
        PromptAssembler(),
        prepare_context=service.prepare,
    )
    assert loop.turn(ctx, "continue").kind == "answer"
    assert len(requests) == 3
    assert request_size(requests[-1]) < request_size(requests[0])
    assert not ctx.force_compaction


def test_timeout_does_not_start_compaction_recovery(app_ctx):
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.engine import PolicyEngine
    from rinari.prompts.assembler import PromptAssembler
    from rinari.providers.errors import ProviderError, ProviderErrorCode
    from rinari.runtime.agent import AgentLoop
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    service, ctx, caller, _calls, _rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=50000)
    requests = []

    def invoke(request):
        requests.append(request)
        raise ProviderError("Timed out", code=ProviderErrorCode.TIMEOUT)

    caller.invoke = invoke
    loop = AgentLoop(
        caller,
        ToolRuntime(ToolRegistry(), PolicyEngine(), ApprovalEngine()),
        PromptAssembler(),
        prepare_context=service.prepare,
    )
    with pytest.raises(ProviderError):
        loop.turn(ctx, "continue")
    assert len(requests) == 1
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def test_summary_evidence_does_not_treat_approval_requests_as_grants(app_ctx):
    service, ctx, *_ = setup(app_ctx)
    service._persist_event(
        ctx.session_id, "PolicyDecision", {"action": "ask", "capability": "fs.write"}
    )
    service._persist_event(ctx.session_id, "ApprovalDenied", {"capability": "fs.write"})
    service._persist_event(ctx.session_id, "ToolApproved", {"capability": "fs.read"})
    assert service.build_evidence(ctx.session_id, None)["approvals"] == ["fs.read"]


def test_changed_durable_history_invalidates_inflight_summary(app_ctx):
    from rinari.storage.records import SessionMessageRecord

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    changed = []

    def invoke(_request):
        if not changed:
            app_ctx.message_repo.append_many(
                ctx.session_id,
                [
                    SessionMessageRecord(
                        id="new-source",
                        session_id=ctx.session_id,
                        seq=0,
                        role="user",
                        content="new evidence",
                    )
                ],
            )
            changed.append(True)
        return ModelResponse(content="summary")

    caller.invoke = invoke
    original = list(ctx.history)
    with pytest.raises(ContextPreparationError, match="Context changed"):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert ctx.history == original
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def test_what_is_forgotten_between_two_calls_of_a_summary_is_not_sent_again(app_ctx):
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert len(calls) > 1  # This one takes several.

    app_ctx.session_repo.update_fields("compact", compact_state=None)
    ctx.compact_state_text = None
    ctx.history = [
        ChatMessage(role=role, content=f"{n} " + "x" * 500)
        for n in range(30)
        for role in ("user", "assistant")
    ] + [ChatMessage.user("continue")]
    asked = []

    def invoke(request):
        asked.append(request)
        app_ctx.memory_repo.source_suppression_insert("compact", ctx.history[40].message_id, "now")
        return ModelResponse(content="summary")

    caller.invoke = invoke
    ctx.force_compaction = True
    with pytest.raises(ContextPreparationError, match="Context changed"):
        prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert len(asked) == 1
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def _manual(ctx):
    ctx.force_compaction = True
    ctx.compaction_reason = "manual"
    return ctx


def _run(service, ctx, caller, rebuild):
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _, payload: events.append(payload),
        CancellationToken(),
    )
    return result, events


def test_manual_compaction_summarizes_all_but_the_latest_exchange(app_ctx):
    """/compact used to answer «not needed» when the history still fit the
    retained tail; the owner asked, so everything older is summarized."""
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=1_000_000)
    _manual(ctx)
    harness = ChatMessage.harness("Runtime: delegated work has returned. x", "subagents")
    ctx.history.extend([ChatMessage.assistant("working"), harness])
    _result, events = _run(service, ctx, caller, rebuild)
    assert [e["status"] for e in events] == ["started", "completed"]
    assert len(calls) == 1
    # The latest exchange starts at the owner's message, not at the runtime note.
    assert [m.content for m in ctx.history] == ["continue", "working", harness.content]
    assert events[-1]["dropped_messages"] == 60


def test_manual_compaction_with_nothing_older_says_why(app_ctx):
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=1_000_000)
    _manual(ctx)
    del ctx.history[:-1]
    _result, events = _run(service, ctx, caller, rebuild)
    assert [e["status"] for e in events] == ["started", "skipped"]
    assert events[-1]["skip_reason"] == "only_latest_exchange"
    assert events[-1]["history_messages"] == 1
    assert events[-1]["history_tokens"] > 0
    ctx.history.clear()
    _result, events = _run(service, ctx, caller, rebuild)
    assert events[-1]["skip_reason"] == "empty_history"
    assert calls == []
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def test_manual_compaction_does_not_publish_a_summary_that_is_not_smaller(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=1_000_000)
    _manual(ctx)
    ctx.history[:] = [ChatMessage.user("hola"), ChatMessage.assistant("hola"), ctx.history[-1]]
    caller.invoke = lambda request: ModelResponse(content="Summary: " + "long " * 400)
    original = list(ctx.history)
    _result, events = _run(service, ctx, caller, rebuild)
    assert events[-1]["status"] == "skipped"
    assert events[-1]["skip_reason"] == "summary_not_smaller"
    assert ctx.history == original
    assert not app_ctx.session_repo.get(ctx.session_id).compact_state


def test_an_automatic_compaction_is_not_repeated_a_few_calls_later(app_ctx):
    """Seen: 8 compactions in 10 minutes, each followed by re-reading files."""
    from rinari.context.preparation import MIN_CALLS_BETWEEN_COMPACTIONS

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    events = []

    def emit(_event, payload):
        events.append(payload.get("status"))

    prepare(service, ctx, rebuild(ctx), caller, rebuild, emit, CancellationToken())
    assert events.count("completed") == 1
    assert ctx.compacted_at_call == 1
    # The work refills the context past the threshold, below the window.
    from rinari.context.preparation import input_budget, resolve_window

    window = input_budget(app_ctx, caller, rebuild(ctx), resolve_window(app_ctx, caller))
    while request_size(rebuild(ctx)) < window * 0.85:
        ctx.history.append(ChatMessage(role="user", content="new " + "y" * 100))
    request = rebuild(ctx)
    assert request_size(request) < window * 0.95
    assert prepare(service, ctx, request, caller, rebuild, emit, CancellationToken()) is request
    assert events.count("completed") == 1
    # Enough calls later it may compact again.
    ctx.prepared_calls += MIN_CALLS_BETWEEN_COMPACTIONS
    prepare(service, ctx, rebuild(ctx), caller, rebuild, emit, CancellationToken())
    assert events.count("started") == 2


def test_a_compactions_model_calls_reach_durable_usage_and_live_cost(app_ctx):
    from rinari.engine_protocol.observability import usage_from_events
    from rinari.engine_protocol.token_usage import TurnTokenTracker
    from rinari.models.types import Usage
    from rinari.models.usage_tracking import observe_call

    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    tracker = TurnTokenTracker()
    events = []

    def invoke(request):
        # What the router does for every call: report through the observer.
        return observe_call(
            request,
            lambda _delta: ModelResponse(
                content="Goal: continue. Earlier decision: keep the existing design.",
                usage=Usage(input_tokens=1200, output_tokens=40, source="complete"),
            ),
        )

    caller.invoke = invoke

    def sink(name, payload):
        events.append(name)
        if name.startswith("usage.call."):
            tracker.observe(name, payload)

    prepare(service, ctx, rebuild(ctx), caller, rebuild, sink, CancellationToken())
    usage = usage_from_events(app_ctx.event_repo.list(ctx.session_id))
    assert usage["model_calls"] >= 1
    assert usage["tokens"]["input"] >= 1200 and usage["tokens"]["output"] >= 40
    invoked = app_ctx.event_repo.latest(ctx.session_id, ["ModelInvoked"]).payload
    assert invoked["purpose"] == "compaction" and "context_anchor" not in invoked
    snapshot = tracker.finish()
    # Cost of the turn, but not the size of the conversation.
    assert snapshot["input_tokens"] >= 1200
    assert snapshot["context_tokens"] == 0


def test_an_amount_compacts_before_the_percentage_and_aims_below_it():
    from rinari.context.accounting import thresholds

    assert thresholds(1_000_000, 80) == {
        "compact_at_percent": 80,
        "compact_at_tokens": 800_000,
        "compact_at_source": "percent",
        "compact_at_limit_tokens": None,
        "target_tokens": 600_000,
    }
    # 500k on a 1M model: it compacts at 500k and aims for three quarters of it.
    points = thresholds(1_000_000, 80, 500_000, "model")
    assert points["compact_at_tokens"] == 500_000
    assert points["target_tokens"] == 375_000
    assert points["compact_at_source"] == "model"
    # An amount above the percentage changes nothing: whichever comes first.
    later = thresholds(200_000, 80, 500_000, "settings")
    assert later["compact_at_tokens"] == 160_000
    assert later["compact_at_source"] == "percent"
    assert later["compact_at_limit_tokens"] == 500_000


def test_context_settings_keep_amounts_an_older_client_does_not_send(app_ctx):
    from rinari.context.settings import compact_limit, load, save
    from rinari.shared.errors import ConfigurationError

    service = SimpleNamespace(
        ctx=app_ctx, models=SimpleNamespace(resolve=lambda ref: SimpleNamespace(id=ref))
    )
    base = {"enabled": True, "compact_at_percent": 80, "model_id": None, "model_windows": {}}
    saved = save(
        service, {**base, "compact_at_tokens": 500_000, "model_compact_at": {"opus": 300_000}}
    )
    assert saved["compact_at_tokens"] == 500_000
    assert saved["model_compact_at"] == {"opus": 300_000}
    # The app from before this change sends only the old fields.
    assert save(service, {**base, "compact_at_percent": 75})["model_compact_at"] == {
        "opus": 300_000
    }
    assert load(app_ctx)["compact_at_tokens"] == 500_000
    # The model's own amount (/autocompact) wins; the others use the general one.
    assert compact_limit(app_ctx, SimpleNamespace(model_id="opus")) == (300_000, "model")
    assert compact_limit(app_ctx, SimpleNamespace(model_id="otro")) == (500_000, "settings")
    cleared = save(service, {**base, "compact_at_tokens": None, "model_compact_at": {}})
    assert compact_limit(app_ctx, SimpleNamespace(model_id="opus")) == (None, None)
    assert cleared["compact_at_tokens"] is None
    with pytest.raises(ConfigurationError):
        save(service, {**base, "compact_at_tokens": 500})
    with pytest.raises(ConfigurationError):
        save(service, {**base, "model_compact_at": {"opus": "500k"}})


def test_the_preflight_compacts_at_the_amount_on_a_big_window(app_ctx):
    from rinari.context.settings import save

    service, ctx, _caller, calls, rebuild = setup(app_ctx)
    ctx.history[:] = [
        ChatMessage(role=m.role, content=m.content * 40) for m in ctx.history[:-1]
    ] + [ctx.history[-1]]

    def invoke(request):
        calls.append(request)
        return ModelResponse(content="Goal: continue. Earlier decision: keep the existing design.")

    big = SimpleNamespace(
        capabilities=lambda: ProviderCapabilities(max_context_tokens=1_000_000), invoke=invoke
    )
    # Far below 80% of a million tokens: nothing happens.
    _run(service, ctx, big, rebuild)
    assert calls == []
    settings = SimpleNamespace(
        ctx=app_ctx, models=SimpleNamespace(resolve=lambda ref: SimpleNamespace(id=ref))
    )
    save(
        settings,
        {
            "enabled": True,
            "compact_at_percent": 80,
            "model_id": None,
            "model_windows": {},
            "compact_at_tokens": 10_000,
        },
    )
    result, events = _run(service, ctx, big, rebuild)
    assert [e["status"] for e in events] == ["started", "completed"]
    assert request_size(result) < 10_000


@pytest.mark.parametrize(
    ("text", "tokens"),
    [("500k", 500_000), ("1.2M", 1_200_000), ("500000", 500_000), ("500 000", 500_000)],
)
def test_amounts_read_the_way_people_write_them(text, tokens):
    from rinari.context.settings import parse_token_amount

    assert parse_token_amount(text) == tokens


def test_off_clears_and_a_tiny_or_unreadable_amount_is_refused():
    from rinari.context.settings import parse_token_amount
    from rinari.shared.errors import ConfigurationError

    assert parse_token_amount("off") is None
    assert parse_token_amount("0") is None
    for bad in ("2k", "mucho"):
        with pytest.raises(ConfigurationError):
            parse_token_amount(bad)


def test_the_summarizer_reads_what_the_model_saw_not_the_raw_results(app_ctx):
    """Audit 2026-11 B7: a compaction sent every old tool result in full, so it
    took one or several full-window calls for reads the model had acted on."""
    from rinari.context.settle import SettleState
    from rinari.models.types import ToolCall

    service, ctx, caller, calls, rebuild = setup(app_ctx)
    caller.capabilities = lambda: ProviderCapabilities(max_context_tokens=1_000_000)
    _manual(ctx)
    rounds = []
    for i in range(3):
        call = ToolCall(id=f"r{i}", name="fs.read", arguments={"path": f"big{i}.py"})
        rounds += [
            ChatMessage.assistant("", (call,)),
            ChatMessage.tool_result(f"r{i}", "fs.read", f"FILE{i} " + "y" * 30_000),
        ]
    latest = ctx.history.pop()
    ctx.history.extend([*rounds, ChatMessage.assistant("read them"), latest])
    # The requests had already settled the first round's result.
    ctx.settle_state = SettleState()
    settled_to = ctx.history.index(rounds[2])
    ctx.settle_state.move_to(settled_to, ctx.history)
    before = ctx.settle_state.to_json()

    _run(service, ctx, caller, rebuild)
    sent = "".join(m.content or "" for request in calls for m in request.messages)
    assert "y" * 30_000 not in sent
    # Settled: the same note the model saw. Not settled: its beginning, marked.
    assert "Earlier result of fs.read (30006 characters) left out" in sent
    assert "FILE2 " + "y" * 100 in sent
    assert "more characters of this result left out of the summary input" in sent
    assert len(sent) < 40_000  # raw, it was over 100 000
    # Reading the boundary did not move it.
    assert ctx.settle_state.to_json() == before


def test_a_subagent_compacts_without_a_session_record(app_ctx):
    """Audit 2026-11, D2: a child has no record; it failed when its context
    filled up. Its state now stays with its context, and a second compaction
    builds on the first."""
    service, ctx, caller, calls, rebuild = setup(app_ctx)
    ctx.session_id = "compact-agent_1"  # the id a child runs under, never stored
    originals = list(ctx.history)
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _, payload: events.append(payload),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "completed"]
    assert request_size(result) <= 1800
    state = ctx.detached_compact_state
    assert state and render(state) == ctx.compact_state_text
    assert project(originals, state) == ctx.history
    assert app_ctx.session_repo.get("compact-agent_1") is None
    ctx.history.extend(ChatMessage.user("new evidence " + "z" * 500) for _ in range(40))
    ctx.history.append(ChatMessage.user("continue"))
    before = len(calls)
    prepare(service, ctx, rebuild(ctx), caller, rebuild, lambda *_: None, CancellationToken())
    assert state["summary"] in calls[before].messages[-1].content
    assert ctx.detached_compact_state["revision"] == 2


def test_a_compaction_says_once_that_its_summary_model_was_deleted(app_ctx) -> None:
    (app_ctx.home / "context-policy.json").write_text(
        json.dumps({"model_id": "mdl_deleted"}), encoding="utf-8"
    )
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    _manual(ctx)
    said = []
    for _ in range(2):
        ctx.history.extend([ChatMessage.assistant("more " + "x" * 500), ChatMessage.user("go on")])
        _result, events = _run(service, ctx, caller, rebuild)
        said.append(any(data.get("summary_model_missing") for data in events))
    assert said == [True, False]
