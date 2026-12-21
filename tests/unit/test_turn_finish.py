"""The turn's one answer: `turn.finish`, and the standing answer without it.

Real sessions of 2026-12-08/09 (plan 0.4.6 §7.2): Rinari wrote its summary,
a runtime note asked it to «say what is left in one line», and that line
became the turn's answer while the summary went into the folded work. The
answer is now handed in with `turn.finish` and ends the turn on that call;
a model that answers in plain text keeps its answer when a note makes it go
on, and only one text per turn ever goes out as `final`.
"""

from __future__ import annotations

import pytest

from rinari.models.types import ModelResponse, StopReason, ToolCall
from rinari.runtime.agent import AgentLoop
from rinari.tools.definition import (
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolDefinition,
    ToolResult,
)
from tests.unit.test_agent_loop import FakeModel, env  # noqa: F401

#: Another alphabet than the owner writes in (no punctuation the linter flags).
CHINESE = "所有模块都已完成并在游戏中通过测试 但多人模式还没有开始 需要你来测试 " * 3
SUMMARY = (
    "Los seis bloques ya están hechos y pasan en el juego, pero el trabajo no está "
    "terminado: falta el pase multijugador."
)


def _loop(env, scripted):  # noqa: F811
    model = FakeModel(scripted=scripted)
    activity: list[tuple[str, dict]] = []
    events: list[str] = []
    loop = AgentLoop(
        model,
        env["runtime"],
        env["assembler"],
        event_sink=lambda sid, t, p: events.append(t),
        activity_sink=lambda name, payload: activity.append((name, payload)),
    )
    return model, loop, activity, events


def _finals(activity):
    return [
        p
        for name, p in activity
        if name == "model.content.completed" and p.get("output_kind") == "final"
    ]


def _keep_tool(name="note.keep", ok=True):
    """A bookkeeping tool that succeeds (or fails) without any service."""

    def handler(_args, _ctx):
        return ToolResult(ok=ok, data={"kept": True}) if ok else ToolResult.failure("no store")

    return ToolDefinition(
        name=name,
        bookkeeping=True,
        description="keeps a record",
        input_schema={"type": "object", "additionalProperties": True},
        side_effects=SIDE_EFFECT_NONE,
        handler=handler,
        classify=lambda _input: ClassifiedAction("state.mutate"),
    )


def _finish(answer=SUMMARY, left=None, call_id="f1"):
    arguments = {"answer": answer}
    if left is not None:
        arguments["left"] = left
    return ToolCall(call_id, "turn.finish", arguments)


def test_finish_ends_the_turn_with_its_answer_and_no_further_model_call(env):  # noqa: F811
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(
                content="Reviso la estructura.",
                tool_calls=(ToolCall("l1", "fs.list", {"path": str(env["root"])}),),
            ),
            ModelResponse(content="", tool_calls=(_finish(),)),
        ],
    )
    result = loop.turn(env["ctx"], "Revisa el proyecto")
    assert result.kind == "answer"
    assert result.content == SUMMARY
    assert len(model.requests) == 2
    finals = _finals(activity)
    assert [p["content"] for p in finals] == [SUMMARY]
    # The response's own text stays work; the answer has its own id.
    progress = [
        p["content"]
        for name, p in activity
        if name == "model.content.completed" and p.get("output_kind") == "progress"
    ]
    assert progress == ["Reviso la estructura."]
    assert finals[0]["model_call_id"].endswith("/finish")
    # Stored: call → result → the answer as a plain reply, so a fork, an
    # export or search reads it like any other answer.
    history = env["ctx"].history
    assert [m.role for m in history][-3:] == ["assistant", "tool", "assistant"]
    assert history[-1].content == SUMMARY and not history[-1].tool_calls


def test_the_model_sees_a_handed_in_answer_once(env):  # noqa: F811
    left = [{"what": "Pase multijugador", "why": "solo lo puedes probar tú"}]
    model, loop, _, _ = _loop(
        env,
        [
            # The provider names it turn_finish; the history keeps that name.
            ModelResponse(
                content="",
                tool_calls=(ToolCall("f1", "turn_finish", {"answer": SUMMARY, "left": left}),),
            ),
            ModelResponse(content="Claro, sigo."),
        ],
    )
    loop.turn(env["ctx"], "Dale a todo")
    loop.turn(env["ctx"], "Gracias")
    sent = model.requests[-1].messages
    calls = [m for m in sent if m.role == "assistant" and m.tool_calls]
    assert calls and calls[-1].tool_calls[0].arguments["answer"] == SUMMARY
    # The plain copy is left out of the request, and only that copy.
    assert not any(
        m.role == "assistant" and not m.tool_calls and SUMMARY in (m.content or "") for m in sent
    )
    assert any(m.role == "user" and "Gracias" in (m.content or "") for m in sent)


def test_what_is_left_goes_under_the_answer(env):  # noqa: F811
    left = [{"what": "Pase multijugador (M7)", "why": "solo lo puedes probar tú con otra persona"}]
    _, loop, activity, _ = _loop(env, [ModelResponse(content="", tool_calls=(_finish(left=left),))])
    result = loop.turn(env["ctx"], "Dale a todo")
    assert result.left == left
    # Readers without the app (a channel, the CLI) get it as a list after the answer.
    assert (
        result.content
        == SUMMARY + "\n\n- Pase multijugador (M7): solo lo puedes probar tú con otra persona"
    )
    assert _finals(activity)[0]["left"] == left
    assert _finals(activity)[0]["content"] == SUMMARY


def test_finish_sent_along_with_real_work_is_refused_and_the_work_runs(env):  # noqa: F811
    listing = {"path": str(env["root"])}
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("l1", "fs.list", listing), _finish(call_id="f1")),
            ),
            ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], "Revisa el proyecto")
    assert result.content == SUMMARY
    assert len(model.requests) == 2
    failed = [p for name, p in activity if name == "tool.failed" and p["tool_call_id"] == "f1"]
    assert failed and "written before their results" in failed[0]["observation"]
    assert next(p["tool_call_id"] for name, p in activity if name == "tool.completed") == "l1"
    assert len(_finals(activity)) == 1


def test_finish_with_bookkeeping_runs_after_it(env):  # noqa: F811
    env["runtime"].registry.register(_keep_tool())
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(
                content="",
                tool_calls=(_finish(call_id="f1"), ToolCall("k1", "note.keep", {})),
            ),
        ],
    )
    result = loop.turn(env["ctx"], "Anótalo y cierra")
    assert result.content == SUMMARY
    assert len(model.requests) == 1
    done = [p["tool_call_id"] for name, p in activity if name == "tool.completed"]
    assert done == ["k1", "f1"]


def test_finish_with_verify_evaluate_is_accepted(env):  # noqa: F811
    """verify.evaluate reads the gate and changes nothing: it cost a whole extra
    round when it went with turn.finish (tool review 2026-12, B2)."""
    from dataclasses import replace

    from rinari.verify.gate import OUTCOME_DONE, GateDecision

    class _Gate:
        def has_test_suite(self, root):
            return False

        def evaluate(self, root, **_kwargs):
            return GateDecision(outcome=OUTCOME_DONE, reasons=["all required kinds passed"])

    env["ctx"].tool_ctx = replace(env["ctx"].tool_ctx, validation=_Gate())
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("v1", "verify.evaluate", {}), _finish(call_id="f1")),
            ),
        ],
    )
    result = loop.turn(env["ctx"], "Comprueba y cierra")
    assert result.content == SUMMARY
    assert len(model.requests) == 1
    done = [p["tool_call_id"] for name, p in activity if name == "tool.completed"]
    assert done == ["v1", "f1"]


def test_a_failed_bookkeeping_call_keeps_the_turn_open(env):  # noqa: F811
    env["runtime"].registry.register(_keep_tool("note.broken", ok=False))
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(
                content="",
                tool_calls=(ToolCall("k1", "note.broken", {}), _finish(call_id="f1")),
            ),
            ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], "Anótalo y cierra")
    assert result.content == SUMMARY
    assert len(model.requests) == 2
    refused = [p for name, p in activity if name == "tool.failed" and p["tool_call_id"] == "f1"]
    assert refused and "note.broken failed" in refused[0]["observation"]


def test_an_answer_in_another_alphabet_is_sent_back_once(env):  # noqa: F811
    _, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content="", tool_calls=(_finish(CHINESE, call_id="f1"),)),
            ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], "Perfecto, dale a todo")
    assert result.content == SUMMARY
    refused = [p for name, p in activity if name == "tool.failed" and p["tool_call_id"] == "f1"]
    assert refused and "language the user writes in" in refused[0]["observation"]


def test_the_checklist_note_never_puts_its_one_line_in_place_of_the_answer(env):  # noqa: F811
    """ses_01M9BZX693M65WK458WY8T8FA1: summary, note, list update, one line."""
    env["runtime"].registry.register(_keep_tool("checklist.keep"))
    env["ctx"].checklist_final_check = lambda: (
        "Checklist check before you finish: the user's list still says «M7» pending."
    )
    _, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content=SUMMARY),
            ModelResponse(content="", tool_calls=(ToolCall("k1", "checklist.keep", {}),)),
            ModelResponse(content="Queda M7, el pase multijugador."),
        ],
    )
    result = loop.turn(env["ctx"], "Perfecto, dale a todo")
    assert result.content == SUMMARY + "\n\nQueda M7, el pase multijugador."
    finals = _finals(activity)
    assert len(finals) == 1
    first_call = next(
        p["model_call_id"]
        for name, p in activity
        if name == "model.content.completed" and p["content"] == SUMMARY
    )
    # The summary went out as progress while the turn went on, and the
    # answer takes it back out of the work.
    assert finals[0]["absorbed"] == [first_call]
    # Marked as part of the answer, so a channel does not send it twice.
    standing = [
        p
        for name, p in activity
        if name == "model.content.completed" and p["model_call_id"] == first_call
    ]
    assert standing[0]["output_kind"] == "progress" and standing[0]["standing"] is True


def test_the_note_answered_with_the_update_alone_keeps_the_answer(env):  # noqa: F811
    env["runtime"].registry.register(_keep_tool("checklist.keep"))
    env["ctx"].checklist_final_check = lambda: "Checklist check before you finish: «M7»."
    _, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content=SUMMARY),
            ModelResponse(content="", tool_calls=(ToolCall("k1", "checklist.keep", {}),)),
            ModelResponse(content=""),
        ],
    )
    result = loop.turn(env["ctx"], "Perfecto, dale a todo")
    assert result.content == SUMMARY
    assert [p["content"] for p in _finals(activity)] == [SUMMARY]


def test_real_work_after_a_standing_answer_starts_over(env):  # noqa: F811
    env["ctx"].checklist_final_check = lambda: "Checklist check before you finish: «M7»."
    listing = {"path": str(env["root"])}
    _, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content=SUMMARY),
            ModelResponse(content="", tool_calls=(ToolCall("l1", "fs.list", listing),)),
            ModelResponse(content="Ahora sí quedó todo."),
        ],
    )
    result = loop.turn(env["ctx"], "Perfecto, dale a todo")
    assert result.content == "Ahora sí quedó todo."
    assert "absorbed" not in _finals(activity)[0]


def test_a_rewrite_in_the_users_alphabet_is_the_only_final(env):  # noqa: F811
    _, loop, activity, _ = _loop(
        env, [ModelResponse(content=CHINESE), ModelResponse(content=SUMMARY)]
    )
    result = loop.turn(env["ctx"], "Perfecto, dale a todo")
    assert result.content == SUMMARY
    assert [p["content"] for p in _finals(activity)] == [SUMMARY]


def test_a_plain_reply_needs_no_tool(env):  # noqa: F811
    model, loop, activity, _ = _loop(env, [ModelResponse(content="¡Hola! ¿En qué te ayudo?")])
    result = loop.turn(env["ctx"], "hola")
    assert result.content == "¡Hola! ¿En qué te ayudo?"
    assert len(model.requests) == 1
    assert len(_finals(activity)) == 1


def test_truncated_answers_still_end_as_truncated(env):  # noqa: F811
    # The model goes on twice from where the limit cut it; cut a third time,
    # the turn ends as truncated with all of it.
    cut = [
        ModelResponse(content=text, stop_reason=StopReason.MAX_TOKENS)
        for text in ("Una respuesta ", "muy ", "cortada")
    ]
    _, loop, _, _ = _loop(env, cut)
    result = loop.turn(env["ctx"], "Escribe mucho")
    assert result.kind == "truncated" and result.content == "Una respuesta muy cortada"


def test_the_answer_streams_while_the_model_writes_the_call():
    import json

    from rinari.runtime.agent import FinishStream

    answer = 'Listo, "ya" quedó.\nLínea 2 \\ ok 😀'
    for raw in (
        json.dumps({"answer": answer, "left": []}),
        json.dumps({"answer": answer}, ensure_ascii=False),
    ):
        events: list[tuple[str, dict]] = []
        stream = FinishStream(
            lambda name, payload, seen=events: seen.append((name, payload)), "model_3"
        )
        for i in range(0, len(raw), 3):  # pieces cut anywhere, escapes included
            stream("turn_finish", raw[i : i + 3])
        assert "".join(p["delta"] for _, p in events) == answer
        assert {p["model_call_id"] for _, p in events} == {"model_3/finish"}
        assert {name for name, _ in events} == {"model.content.delta"}
    other: list = []
    FinishStream(lambda *a: other.append(a), "model_3")("fs.write", '{"answer": "no"}')
    assert other == []


# -- 2026-12 review: what subagents brought back is read before the answer ---------------


def test_results_of_delegated_work_are_read_before_the_answer(env):  # noqa: F811
    """A turn ended on turn.finish while a subagent's result was unread: the
    result was lost (the text path waited for it, the finish path did not)."""
    pending = ['[{"agent_id": "agt_1", "status": "completed", "summary": "3 bugs found"}]']
    waited: list[object] = []

    def collect(cancel):
        waited.append(cancel)
        return pending.pop() if pending else None

    env["ctx"].collect_subagent_results = collect
    model, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content="", tool_calls=(_finish(call_id="f1"),)),
            ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], "Revisa el módulo con un subagente")
    assert result.content == SUMMARY
    assert len(model.requests) == 2 and len(waited) == 2
    refused = [p for name, p in activity if name == "tool.failed" and p["tool_call_id"] == "f1"]
    assert refused and "delegated work came back" in refused[0]["observation"]
    seen = " ".join(m.content or "" for m in model.requests[1].messages)
    assert "delegated work has returned" in seen and "3 bugs found" in seen


def test_a_subagent_past_its_deadline_is_said_once_and_the_answer_goes(env):  # noqa: F811
    def collect(cancel):
        raise TimeoutError("Subagent did not finish within its execution deadline")

    env["ctx"].collect_subagent_results = collect
    model, loop, _, _ = _loop(
        env,
        [
            ModelResponse(content="", tool_calls=(_finish(call_id="f1"),)),
            ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], "Revisa el módulo con un subagente")
    assert result.content == SUMMARY and len(model.requests) == 2
    seen = " ".join(m.content or "" for m in model.requests[1].messages)
    assert "ran past its deadline and was stopped" in seen


class _Delegated:
    """An orchestrator with runs that report (`A`, `C`) and one stuck past its
    deadline (`stuck`), which ignores its cancellation until released."""

    def __init__(self, *objectives, deadline=0.2):
        import threading

        from rinari.agents.orchestrator import AgentOrchestrator, AgentResult

        self.release = threading.Event()

        class Runner:
            def run(runner, spec):
                status = "completed"
                if spec.objective == "stuck":
                    self.release.wait(timeout=5)
                    status = "cancelled" if spec.token.cancelled else status
                elif spec.objective == "slow":  # ends as soon as it is stopped
                    while not spec.token.cancelled:
                        self.release.wait(timeout=0.02)
                    status = "cancelled"
                return AgentResult(
                    agent="explore",
                    objective=spec.objective,
                    status=status,
                    summary=f"report of {spec.objective}",
                )

        self.orch = AgentOrchestrator(Runner())
        self.ids = {
            objective: self.orch.spawn(
                "explore",
                objective,
                timeout_s=deadline if objective in ("stuck", "slow") else 600.0,
            )
            for objective in objectives
        }

    def wire(self, ctx):
        ctx.collect_subagent_results = self.orch.collect_for_final
        ctx.collect_agent_notices = self.orch.completion_notices


def test_a_run_past_its_deadline_does_not_lose_the_reports_of_the_others():
    """With A done, B stuck and C done, the stuck run raised and A, already
    marked delivered, was lost with C (2026-12 review)."""
    import json

    from rinari.runtime.cancellation import CancellationToken

    work = _Delegated("A", "stuck", "C")
    try:
        returned = work.orch.collect_for_final(CancellationToken())
        items = {item["agent_id"]: item for item in json.loads(returned)}
        assert items[work.ids["A"]]["summary"] == "report of A"
        assert items[work.ids["C"]]["summary"] == "report of C"
        assert items[work.ids["stuck"]]["status"] == "timeout"
        assert "ran past its deadline" in items[work.ids["stuck"]]["summary"]
        # Nothing is marked before the model has it: the same comes back.
        assert not work.orch.result_delivered(work.ids["A"])
        assert work.orch.collect_for_final(CancellationToken()) == returned
        returned.delivered()
        assert work.orch.result_delivered(work.ids["A"])
        assert work.orch.result_delivered(work.ids["C"])
        # Each report once, and the stuck run named once.
        assert work.orch.collect_for_final(CancellationToken()) is None
    finally:
        work.release.set()


def test_a_run_stopped_at_its_deadline_comes_back_once_with_what_it_had_done():
    """Named as late, it came back again as «cancelled» once it had ended: the
    answer was refused twice for the same run."""
    import json

    from rinari.runtime.cancellation import CancellationToken

    work = _Delegated("slow", "stuck")
    try:
        returned = work.orch.collect_for_final(CancellationToken())
        items = {item["agent_id"]: item for item in json.loads(returned)}
        slow, stuck = items[work.ids["slow"]], items[work.ids["stuck"]]
        assert slow["status"] == stuck["status"] == "timeout"
        assert "ran past its deadline" in slow["summary"]
        assert "report of slow" in slow["summary"] and "report of" not in stuck["summary"]
        returned.delivered()
        work.release.set()  # the stuck one ends now, cancelled
        work.orch._state(work.ids["stuck"])["thread"].join(timeout=5)
        assert work.orch.collect_for_final(CancellationToken()) is None
        # Its end is one line that holds nothing back.
        [notice] = work.orch.completion_notices()
        assert work.ids["stuck"] in notice and "cancelled" in notice
    finally:
        work.release.set()


def test_the_reports_of_the_others_reach_the_model_once_with_the_late_one_named(env):  # noqa: F811
    work = _Delegated("A", "stuck", "C")
    work.wire(env["ctx"])
    try:
        model, loop, _, _ = _loop(
            env,
            [
                ModelResponse(content="", tool_calls=(_finish(call_id="f1"),)),
                ModelResponse(content="", tool_calls=(_finish(call_id="f2"),)),
            ],
        )
        result = loop.turn(env["ctx"], "Revisa el proyecto con tus agentes")
    finally:
        work.release.set()
    assert result.content == SUMMARY and len(model.requests) == 2
    seen = " ".join(m.content or "" for m in model.requests[1].messages)
    assert seen.count("report of A") == 1 and seen.count("report of C") == 1
    assert "ran past its deadline" in seen and "has finished" not in seen
    assert work.orch.result_delivered(work.ids["A"])


def _budget_spent(env, kind):  # noqa: F811
    """A budget with no model call (or time) left after the first one."""
    from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits

    if kind == "model-calls":
        return BudgetMeter(TurnBudgetLimits(max_model_calls=1), env["clock"]), None
    budget = BudgetMeter(TurnBudgetLimits(max_wall_time_s=60), env["clock"])
    return budget, lambda: env["clock"].advance(61)


def _spending(env, scripted, spend):  # noqa: F811
    model, loop, _, _ = _loop(env, scripted)
    if spend is not None:
        invoke = model.invoke

        def spent(request):
            spend()
            return invoke(request)

        model.invoke = spent
    return model, loop


@pytest.mark.parametrize("kind", ["model-calls", "wall-time"])
@pytest.mark.parametrize("how", ["finish", "plain"])
def test_an_answer_handed_in_stands_when_no_call_is_left_to_read_what_came_back(
    env,  # noqa: F811
    kind,
    how,
):
    """The refusal to end on an answer while delegated work came back lost the
    answer to the budget stop that followed (2026-12 review)."""
    work = _Delegated("A")
    work.wire(env["ctx"])
    budget, spend = _budget_spent(env, kind)
    answer = (
        ModelResponse(content="", tool_calls=(_finish(call_id="f1"),))
        if how == "finish"
        else ModelResponse(content=SUMMARY)
    )
    model, loop = _spending(env, [answer], spend)
    result = loop.turn(env["ctx"], "Termina", budget=budget)
    assert (result.kind, result.content) == ("answer", SUMMARY)
    assert len(model.requests) == 1
    # Not read, so not marked: the next turn hears of it and gets it.
    assert not work.orch.result_delivered(work.ids["A"])
    assert any(work.ids["A"] in notice for notice in work.orch.completion_notices())


# -- 2026-12 review: a translation the user asked for is not rewritten ------------------

TRANSLATE = "Traduce al chino el párrafo sobre los módulos y el modo multijugador"


def test_a_translation_the_user_asked_for_goes_out_in_that_language(env):  # noqa: F811
    """The check sent any answer in another alphabet back «in their language»,
    so a requested translation came back in Spanish."""
    _, loop, activity, _ = _loop(
        env,
        [
            ModelResponse(content="", tool_calls=(_finish(CHINESE, call_id="f1"),)),
            ModelResponse(content="", tool_calls=(_finish(CHINESE, call_id="f2"),)),
        ],
    )
    result = loop.turn(env["ctx"], TRANSLATE)
    assert result.content == CHINESE.strip()
    refused = [p for name, p in activity if name == "tool.failed" and p["tool_call_id"] == "f1"]
    assert refused and "call turn.finish again with the same answer" in refused[0]["observation"]


def test_a_plain_answer_in_the_asked_language_may_be_sent_again_as_is(env):  # noqa: F811
    model, loop, _, _ = _loop(env, [ModelResponse(content=CHINESE), ModelResponse(content=CHINESE)])
    result = loop.turn(env["ctx"], TRANSLATE)
    assert result.content == CHINESE.strip()
    notes = [m.content or "" for m in model.requests[1].messages if m.role != "assistant"]
    assert any("send the same answer again, unchanged" in note for note in notes)
