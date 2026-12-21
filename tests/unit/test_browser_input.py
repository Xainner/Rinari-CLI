"""Clicking and typing reach the element named, and nothing else (fix 046).

The desktop host is faked with a small page model: it answers the manager's
input helper (`page_input`) the way a page does, and the snippets before it
the way Chromium did, so each test shows the reported case. What the helper
itself does in a page is in `tests/e2e/test_browser_elements.py`.
"""

from __future__ import annotations

import json
import re

import pytest

from rinari.browser.manager import TYPE_CHUNK, BrowserError, BrowserManager
from rinari.tools.definition import ToolErrorCode
from rinari.tools.native.browse import _browser_failure

_OP = re.compile(r'const op = "(\w+)";\nconst spec = (.*);\nconst arg = (.*);\n')


class FakePage:
    """One page: a field, a button, a list and what covers or takes the focus."""

    runs_on_nodes = True  # an app from 0.4.6 on

    def __init__(self) -> None:
        self.gone = False  # the node of the snapshot is no longer in the page
        self.nodes: list[int] = []
        self.calls: list[tuple[str, dict]] = []
        self.cover: str | None = None  # what sits over the button
        self.link: str | None = None  # the card's link, laid over its title
        self.shows: str | None = None  # what the field shows once filled
        self.center = (60.0, 400.0)  # the element's centre once scrolled in
        self.box = [10.0, 1500.0, 110.0, 1530.0]  # border box, below the fold
        self.refuse: dict[str, str] = {}  # selector -> why it takes no text
        self.focus_leaves_after: int | None = None  # keys until the focus moves
        self.cancel_after: int | None = None
        self.options = ["a", "b"]
        self.selected = "a"
        self.values: dict[str, str] = {}
        self.specs: list[dict] = []

    # -- the host ---------------------------------------------------------------

    def send(self, target_id, method, params=None, *, domain=None, timeout_s=None, cancelled=None):
        params = params or {}
        self.calls.append((method, params))
        if method == "DOM.getBoxModel":
            return {"model": {"border": _quad(self.box), "content": _quad(self.box)}}
        typing = method == "Input.dispatchKeyEvent" and params.get("type") == "keyDown"
        if typing and self.cancel_after is not None and len(self.keys) > self.cancel_after:
            raise BrowserError("CANCELLED", "browser operation cancelled")
        if method not in ("Runtime.evaluate", "Runtime.callFunctionOn"):
            return {}
        on_node = method == "Runtime.callFunctionOn"
        expression = params["functionDeclaration" if on_node else "expression"]
        if on_node:
            assert "objectId" not in params and params["returnByValue"]
            self.nodes.append(params["backendNodeId"])
            if self.gone:
                raise BrowserError("TARGET_NOT_FOUND", "the element is no longer on the page")
        match = _OP.search(expression)
        if match is None:
            return self._before_the_fix(expression)
        op, spec, arg = match.group(1), json.loads(match.group(2)), json.loads(match.group(3))
        if spec is not None:
            self.specs.append(spec)
        return {"result": {"value": self._input(op, spec, arg)}}

    @property
    def keys(self) -> list[str]:
        return [
            p.get("key", "")
            for m, p in self.calls
            if m == "Input.dispatchKeyEvent" and p.get("type") == "keyDown"
        ]

    @property
    def clicks(self) -> list[tuple[float, float]]:
        return [
            (p["x"], p["y"])
            for m, p in self.calls
            if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"
        ]

    # -- the page, as `page_input` sees it ----------------------------------------

    def _input(self, op, spec, arg):
        name = spec.get("selector", "node") if spec else None
        if op == "point":
            if self.cover:
                return {
                    "refused": "TARGET_COVERED",
                    "reason": f"Not clicked: {self.cover} covers it",
                }
            on = {"on": self.link} if self.link else {}
            return {"x": self.center[0], "y": self.center[1], **on}
        if op in ("type", "fill") and name in self.refuse:
            return {"refused": "NOT_EDITABLE", "reason": f"Nothing typed: {self.refuse[name]}."}
        if op == "type":
            return {"focused": True}
        if op == "focused":
            moved = self.focus_leaves_after is not None and len(self.keys) > self.focus_leaves_after
            return {"focused": False, "now": "input#search"} if moved else {"focused": True}
        if op == "fill":
            self.values[name] = arg
            return {"filled": True, **({"shows": self.shows} if self.shows else {})}
        if op == "select":
            if arg not in self.options:
                return {"refused": "OPTION_NOT_FOUND", "reason": "no option has that value"}
            self.selected = arg
            return {"selected": arg}
        raise AssertionError(op)

    # -- the page, as the snippets before the fix saw it --------------------------

    def _before_the_fix(self, expression: str) -> dict:
        if 'querySelector("node:' in expression:
            # An element_id is no CSS selector: Chromium threw.
            return {
                "result": {},
                "exceptionDetails": {"exception": {"description": "SyntaxError: not valid"}},
            }
        if "scrollIntoView" in expression:  # click: the centre, covered or not
            return {"result": {"value": {"x": self.center[0], "y": self.center[1]}}}
        if "el.selectedIndex < 0" in expression:
            value = json.loads(expression.split("el.value = ", 1)[1].split(";", 1)[0])
            if value not in self.options:
                self.selected = ""  # the value was set before the check
                return {
                    "result": {},
                    "exceptionDetails": {"exception": {"description": "no matching option"}},
                }
            self.selected = value
            return {"result": {"value": {"selected": value}}}
        if "d.set.call" in expression:
            selector = json.loads(
                expression.split("document.querySelector(", 1)[1].split(")", 1)[0]
            )
            self.values[selector] = "filled"
        return {"result": {"value": True}}


def _quad(box: list[float]) -> list[float]:
    left, top, right, bottom = box
    return [left, top, right, top, right, bottom, left, bottom]


@pytest.fixture
def page(tmp_path):
    fake = FakePage()
    manager = BrowserManager(session_id="s", home_root=tmp_path, backend=fake)
    manager._elements["node:0:7"] = ("t1", 7)
    return fake, manager


def test_a_covered_element_is_not_clicked_and_the_cover_is_named(page) -> None:
    fake, manager = page
    fake.cover = "div#consent.banner «Accept cookies»"
    with pytest.raises(BrowserError) as refused:
        manager.click("t1", selector="#send")
    assert refused.value.code == "TARGET_COVERED"
    assert "div#consent.banner «Accept cookies»" in refused.value.message
    assert fake.clicks == []
    result = _browser_failure(refused.value, None)
    assert result.error.code is ToolErrorCode.CONFLICT and not result.error.retryable
    assert result.data["outcome"] == "failed"


def test_an_element_id_below_the_visible_area_is_scrolled_in_before_the_click(page) -> None:
    fake, manager = page
    out = manager.click("t1", selector="node:0:7")
    # It ran on that very node, whatever else lies in its place, and clicked
    # where it is once scrolled in, not at the box below the fold (y = 1515).
    assert fake.nodes == [7] and fake.specs == [{"node": True}]
    assert fake.clicks == [(60.0, 400.0)]
    assert out == {"clicked": {"x": 60.0, "y": 400.0}}


def test_an_app_that_cannot_name_a_node_is_given_its_box(page) -> None:
    fake, manager = page
    fake.runs_on_nodes = False  # before 0.4.6
    manager.click("t1", selector="node:0:7")
    manager.fill("t1", "node:0:7", "Ada")
    assert fake.specs == [{"box": [10.0, 1500.0, 110.0, 1530.0]}] * 2 and fake.nodes == []
    assert fake.clicks == [(60.0, 400.0)]


def test_an_element_id_whose_element_left_the_page_is_not_found(page) -> None:
    fake, manager = page
    fake.gone = True
    for act in (
        lambda: manager.click("t1", selector="node:0:7"),
        lambda: manager.fill("t1", "node:0:7", "Ada"),
        lambda: manager.type_text("t1", "node:0:7", "Ada"),
    ):
        with pytest.raises(BrowserError) as gone:
            act()
        assert _browser_failure(gone.value, None).error.code is ToolErrorCode.NOT_FOUND
    assert fake.clicks == [] and fake.keys == [] and fake.values == {}


def test_what_the_click_or_the_value_became_is_in_the_result(page) -> None:
    fake, manager = page
    fake.link = "a#open «Blue shoes»"
    assert manager.click("t1", selector="#title")["on"] == "a#open «Blue shoes»"
    fake.shows = "500"
    assert manager.fill("t1", "#price", "900")["shows"] == "500"


def test_two_elements_in_one_place_are_a_conflict_to_settle(page) -> None:
    refused = BrowserError("TARGET_AMBIGUOUS", "Nothing done: input#min and input#max ...")
    result = _browser_failure(refused, None)
    assert result.error.code is ToolErrorCode.CONFLICT and not result.error.retryable


def test_uploading_by_element_id_says_how_to_name_the_input(page, tmp_path) -> None:
    fake, manager = page
    with pytest.raises(BrowserError) as refused:
        manager.set_file_input("t1", "node:0:7", tmp_path / "a.txt")
    assert refused.value.code == "INVALID_ARGUMENT" and "input[type=file]" in refused.value.message
    assert fake.calls == []


def test_each_character_is_the_key_that_makes_it(page) -> None:
    fake, manager = page
    manager.type_text("t1", "#to", "a.B(é", press_enter=True)
    sent = [p for m, p in fake.calls if m == "Input.dispatchKeyEvent" and p["type"] == "keyDown"]
    told = [
        (p["text"], p.get("code"), p["windowsVirtualKeyCode"], p.get("modifiers", 0)) for p in sent
    ]
    # "." is the key 190: sent as 46, its character code, it is Delete.
    assert told == [
        ("a", "KeyA", 65, 0),
        (".", "Period", 190, 0),
        ("B", "KeyB", 66, 8),
        ("(", "Digit9", 57, 8),
        ("é", None, 0, 0),
        ("\r", "Enter", 13, 0),
    ]


def test_a_line_break_does_not_press_enter(page) -> None:
    fake, manager = page
    manager.type_text("t1", "#note", "a\r\nb\tc")
    sent = [p for m, p in fake.calls if m == "Input.dispatchKeyEvent" and p["type"] != "keyUp"]
    assert [(p["type"], p["text"], p.get("modifiers", 0)) for p in sent] == [
        ("keyDown", "a", 0),
        ("keyDown", "\r", 8),  # Shift+Enter: the message is not sent half written
        ("keyDown", "b", 0),
        ("char", "\t", 0),  # and the tab does not leave the field
        ("keyDown", "c", 0),
    ]


def test_typing_stops_when_the_focus_leaves_the_field(page) -> None:
    fake, manager = page
    fake.focus_leaves_after = TYPE_CHUNK + 2
    text = "x" * (TYPE_CHUNK * 2 + 5)
    with pytest.raises(BrowserError) as moved:
        manager.type_text("t1", "#to", text, press_enter=True)
    sent = TYPE_CHUNK * 2
    assert moved.value.code == "FOCUS_MOVED"
    assert f"Stopped after {sent} of {len(text)} characters" in moved.value.message
    assert "input#search" in moved.value.message
    assert len(fake.keys) == sent and "Enter" not in fake.keys
    result = _browser_failure(moved.value, None)
    assert result.data["typed"] == sent and result.data["total"] == len(text)
    assert result.data["outcome"] == "unknown" and not result.error.retryable


def test_enter_is_not_pressed_once_the_focus_left(page) -> None:
    fake, manager = page
    fake.focus_leaves_after = 2
    with pytest.raises(BrowserError) as moved:
        manager.type_text("t1", "#to", "abc", press_enter=True)
    assert moved.value.code == "FOCUS_MOVED"
    assert "Typed all 3 characters, but Enter was not pressed" in moved.value.message
    assert fake.keys == ["a", "b", "c"]


def test_a_field_that_takes_no_text_is_neither_typed_nor_filled(page) -> None:
    fake, manager = page
    fake.refuse["#total"] = "input#total is read-only"
    for act in (
        lambda: manager.type_text("t1", "#total", "42"),
        lambda: manager.fill("t1", "#total", "42"),
    ):
        with pytest.raises(BrowserError) as refused:
            act()
        assert refused.value.code == "NOT_EDITABLE"
        assert "read-only" in refused.value.message
    assert fake.keys == [] and "#total" not in fake.values
    result = _browser_failure(refused.value, None)
    assert result.error.code is ToolErrorCode.CONFLICT and result.data["outcome"] == "failed"


def test_an_element_id_from_a_semantic_snapshot_works_in_fill_and_type(page) -> None:
    fake, manager = page
    assert manager.fill("t1", "node:0:7", "Ada")["chars"] == 3
    assert manager.type_text("t1", "node:0:7", "hi")["typed"] == 2
    assert fake.specs[0] == {"node": True} and fake.nodes == [7, 7]
    assert fake.keys == ["h", "i"]


def test_a_missing_option_leaves_the_list_as_it_was(page) -> None:
    fake, manager = page
    with pytest.raises(BrowserError) as missing:
        manager.select_option("t1", "#country", "zz")
    assert missing.value.code == "OPTION_NOT_FOUND"
    assert fake.selected == "a"
    assert _browser_failure(missing.value, None).error.code is ToolErrorCode.NOT_FOUND
    assert manager.select_option("t1", "#country", "b") == {"selected": "b"}


def test_typing_cut_short_says_how_far_it_got(page) -> None:
    fake, manager = page
    fake.cancel_after = 4
    with pytest.raises(BrowserError) as cut:
        manager.type_text("t1", "#to", "abcdefgh")
    assert cut.value.code == "CANCELLED"
    assert "after 4 of 8 characters were typed" in cut.value.message
    assert cut.value.uncertain and cut.value.details == {"typed": 4, "total": 8}
