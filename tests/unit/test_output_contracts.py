"""What each tool says it answers (plan 0.4.6, P2b)."""

from __future__ import annotations

import dataclasses
import logging
import threading

import pytest

from rinari.tools.definition import ToolResult
from rinari.tools.output_contracts import (
    OPEN,
    REQUIRED,
    missing_fields,
    output_schema,
    types_only,
)
from rinari.tools.schema import validate_against
from tests.unit.test_every_tool import EVERY
from tests.unit.test_tool_contract import _ctx, _runtime


def test_only_the_tools_on_the_short_list_accept_an_empty_answer():
    accepting = {
        name
        for name in EVERY.names()
        if EVERY.get(name).output_schema is None
        or not validate_against(EVERY.get(name).output_schema, {})
    }
    assert accepting == set(OPEN)


def test_every_requirement_is_of_a_registered_tool():
    assert set(REQUIRED) <= set(EVERY.names())


@pytest.mark.parametrize(
    ("tool", "answer"),
    [
        ("shell.exec", {"exit_code": 0, "stdout": "", "stderr": "", "truncated": False}),
        ("shell.exec", {"handle": "p1", "background": True, "stdout": "", "stderr": ""}),
        ("fs.read", {"files": [], "file_count": 0}),
        ("git.status", {"is_repo": False}),
        ("agent.wait", {"agents": [], "timed_out": True}),
        ("agent.wait", {"status": "completed", "summary": "done"}),
        ("spreadsheets.query", {"datasets": []}),
        ("http.request", {"status": 200, "body": "ok"}),
    ],
)
def test_each_shape_of_an_answer_is_complete(tool, answer):
    assert missing_fields(tool, answer) == []
    assert validate_against(output_schema(tool), answer) == []


@pytest.mark.parametrize(
    ("tool", "lacking", "field"),
    [
        ("shell.exec", {"stdout": ""}, "exit_code"),
        ("documents.create", {"status": "running"}, "job_id"),
        ("fs.write", {"sha256": "0"}, "path"),
        ("desktop.click", {}, "did"),
    ],
)
def test_what_an_answer_lacks_is_named(tool, lacking, field):
    assert missing_fields(tool, lacking) == [field]


@pytest.mark.parametrize(
    ("tool", "really"),
    [
        ("http.request", ("body", "body_preview", "artifact")),
        ("verify.plan", ("test_commands", "targeted", "risk")),
        ("shell.exec", ("background", "handle")),
        ("agent.result", ("status", "summary")),
    ],
)
def test_the_contract_declares_the_fields_the_tool_answers_with(tool, really):
    assert set(really) <= set(output_schema(tool)["properties"])


@pytest.mark.fake_answers
def test_a_missing_field_is_logged_once_and_the_result_is_left_alone(tmp_path, caplog):
    stub = dataclasses.replace(
        EVERY.get("fs.stat"), handler=lambda args, ctx: ToolResult(ok=True, data={"size_bytes": 1})
    )
    runtime = _runtime([stub])
    with caplog.at_level(logging.WARNING, logger="rinari.tools.output_contracts"):
        first = runtime.execute("fs.stat", {"path": "a"}, _ctx(tmp_path, tmp_path))
        second = runtime.execute("fs.stat", {"path": "a"}, _ctx(tmp_path, tmp_path))
    assert first.ok and second.ok
    assert first.data == {"size_bytes": 1}
    logged = [r for r in caplog.records if r.name == "rinari.tools.output_contracts"]
    assert [r.getMessage() for r in logged] == ["tool fs.stat answered without 'type'"]


def test_the_office_answers_with_the_type_it_declares() -> None:
    from rinari.agency.tools import _said

    answer = _said({"name": "Web"}, {"hop": 0}, {"woken": ["b"]}, ["b"])
    assert not validate_against(types_only(output_schema("office.say")), answer.data)


def test_an_answer_belongs_to_the_test_that_started_its_thread() -> None:
    """A thread an earlier test left running does not fail this one."""
    from rinari.tools import output_contracts

    def answer():
        output_contracts.report_missing("git.log", {})

    def left_by_an_earlier_test():
        threading.current_thread().rinari_test = object()
        child = threading.Thread(target=answer)
        child.start()
        child.join()

    earlier = threading.Thread(target=left_by_an_earlier_test)
    earlier.start()
    earlier.join()
    assert not output_contracts.reported

    own = threading.Thread(target=answer)
    own.start()
    own.join()
    assert ("git.log", "entries") in output_contracts.reported
    output_contracts.reported.clear()


def test_an_answer_with_another_type_is_seen_by_the_test_that_got_it() -> None:
    from rinari.tools import output_contracts

    output_contracts.report_mistyped("office.say", ["posted: expected object"])
    assert ("office.say", "posted: expected object") in output_contracts.reported
    output_contracts.reported.clear()


@pytest.mark.parametrize(
    "name,answer",
    [
        ("agent.synthesize", {"agents": [], "contradictions": [], "all_ok": True}),
        ("browser.snapshot", {"nodes": [], "snapshot_id": "x", "target_id": "t"}),
        ("browser.launch", {"launched": "ws://127.0.0.1:1", "diagnostics": {}}),
        ("browser.network", {"requests": []}),
        ("lsp.signature", {"signatures": [], "active_signature": None}),
    ],
)
def test_the_contract_names_what_the_tool_answers(name, answer) -> None:
    assert not missing_fields(name, answer)
    declared = output_schema(name)["properties"]
    assert not {"conflicts", "endpoint", "events", "active_parameter"} & set(declared)
