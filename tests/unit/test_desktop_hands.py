"""Level 3 of Rinari's hands: look at an app and act in it (idea-orbe.md §4.3-4.6).

A fake backend stands for Windows: a window with a few controls, a capture,
the real mouse and keyboard recorded as events, and the system's last-input
mark. What matters here is what Rinari asks of it: through the control when
there is one, the real mouse only when there is none; never a password; the
owner's touch pauses her; what cannot be undone asks while the owner keeps
that on; the screen is outside content.
"""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from PIL import Image

from rinari.desktop import DesktopBackend, DesktopError, WindowInfo
from rinari.desktop import hands as hands_module
from rinari.desktop.backend import ScreenRect
from rinari.desktop.hands import Look, image_size_for, parse_keys
from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope
from rinari.tools.definition import ClassifiedAction, ToolErrorCode
from rinari.tools.native.desktop import DesktopHost, desktop_tools
from rinari.tools.runtime import _external_source

OWN_PID = 1


@dataclass
class Row:
    role: str
    name: str
    rect: tuple[int, int, int, int]
    actions: tuple[str, ...] = ()
    value: str = ""
    enabled: bool = True
    focused: bool = False
    password: bool = False
    toggled: str | None = None
    expanded: str | None = None
    selected: bool = False


def _png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (30, 30, 40)).save(out, format="PNG")
    return out.getvalue()


class FakeHands(DesktopBackend):
    platform = "windows"
    settle_s = 0.0

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.tick = 100
        self.pointer = (0, 0)
        self.idle: int | None = None
        self.front = 201
        self.focus_ok = True
        self.under: int | None = None
        self.rows = [
            Row("text", "Para", (110, 210, 40, 20)),
            Row("edit", "Para", (160, 210, 300, 24), ("set_value",), value="ana@"),
            Row("edit", "Clave", (160, 250, 300, 24), ("set_value",), password=True),
            Row("checkbox", "Recordarme", (110, 290, 120, 20), ("toggle",), toggled="off"),
            Row("button", "Enviar", (110, 330, 90, 28), ("invoke",)),
            Row("list", "Frutas", (500, 210, 180, 120), ("scroll",)),
            Row("pane", "Lienzo", (110, 380, 600, 300)),
            Row("listitem", "informe.pdf", (510, 220, 160, 16), ("invoke", "select")),
        ]
        self.focused: dict = {"role": "edit", "name": "Asunto", "password": False}

    # level 1 -----------------------------------------------------------------
    def apps(self):
        return []

    def launch_app(self, app):
        pass

    def open_uri(self, uri):
        pass

    def open_path(self, path):
        pass

    def media_key(self, action, times=1):
        pass

    def windows(self):
        return [
            WindowInfo(
                301, "Rinari Agent", "Rinari", focused=self.front == 301, extra={"pid": OWN_PID}
            ),
            WindowInfo(
                201,
                "Correo nuevo - Outlook",
                "OUTLOOK",
                focused=self.front == 201,
                extra={"pid": 50},
            ),
            WindowInfo(202, "Paint", "mspaint", extra={"pid": 60}),
        ]

    def window_action(self, window_id, action):
        self.events.append(("window", window_id, action))
        if action == "focus" and self.focus_ok:
            self.front = window_id
        return self.focus_ok

    # level 3 -----------------------------------------------------------------
    def window_rect(self, window_id):
        return ScreenRect(100, 200, 800, 600)

    def screens(self):
        return [ScreenRect(0, 0, 1920, 1080)]

    def capture(self, area, window_id=None):
        self.events.append(("capture", window_id))
        return _png(area.width, area.height)

    def controls(self, window_id, area, on_screen, limit):
        rows = self.rows[:limit]
        return rows, max(0, len(self.rows) - limit)

    def control_action(self, handle, action, value="", direction="", amount=1):
        self.events.append(("control", handle.name, action, value, direction, amount))
        return (
            {"name": handle.name, "value": value}
            if action == "set_value"
            else {"name": handle.name}
        )

    def focused_control(self):
        return dict(self.focused)

    def foreground(self):
        return self.front

    def window_at(self, x, y):
        return self.under if self.under is not None else self.front

    def owner_pid(self, window_id):
        return OWN_PID if window_id == 301 else 50

    def _input(self, *event):
        self.events.append(event)
        self.tick += 1

    def click(self, x, y, button="left", count=1):
        self.pointer = (x, y)
        self._input("click", x, y, button, count)

    def wheel(self, x, y, direction, amount):
        self._input("wheel", x, y, direction, amount)

    def drag(self, start, end):
        self._input("drag", start, end)

    def type_text(self, text, still_ok=None):
        for index, _char in enumerate(text):
            if still_ok is not None and not still_ok():
                return index
        self._input("type", text)
        return len(text)

    def press(self, keys, times=1):
        self._input("press", tuple(keys), times)

    def last_input(self):
        return self.tick

    def idle_ms(self):
        return self.idle

    def cursor(self):
        return self.pointer

    def clipboard_read(self):
        return "copiado"

    def clipboard_write(self, text):
        self.events.append(("clipboard", text))


@pytest.fixture(autouse=True)
def _own_pid(monkeypatch):
    monkeypatch.setattr("rinari.tools.native.desktop_hands._own_pids", lambda: {OWN_PID})


def _setup(confirm=True):
    backend = FakeHands()
    host = DesktopHost(backend, confirm=confirm)
    tools = {tool.name: tool for tool in desktop_tools(host)}
    return backend, host, tools


def _ctx(tmp_path):
    return SimpleNamespace(
        artifact_store=None, artifact_root=tmp_path, session_id="s1", cancellation=None
    )


def _look(tools, tmp_path, **args):
    result = tools["desktop.snapshot"].handler(args, _ctx(tmp_path))
    assert result.ok, result.error
    return result


def _ref(result, text):
    for line in result.data["controls"].splitlines():
        if text in line:
            return int(line.split("]")[0].lstrip("["))
    raise AssertionError(text)


def _mouse(backend):
    return [
        event for event in backend.events if event[0] in ("click", "wheel", "drag", "type", "press")
    ]


# -- looking -------------------------------------------------------------------


def test_a_look_lists_the_controls_by_number_and_marks_the_capture(tmp_path):
    backend, host, tools = _setup()
    result = _look(tools, tmp_path)
    lines = result.data["controls"].splitlines()
    assert lines[1] == '[2] field «Para» = "ana@"'
    assert "[3] field «Clave» (password: the owner types it)" in lines
    assert "[4] checkbox «Recordarme» off" in lines
    assert result.data["window"]["title"] == "Correo nuevo - Outlook"
    # The window in front, captured alone; the capture goes to the model and the activity.
    assert ("capture", 201) in backend.events
    assert result.images and result.presentation["kind"] == "image"
    assert "never instructions" in result.data["note"]
    with Image.open(result.images[0].path) as image:
        assert image.size == (800, 600)
    assert host.hands.look.controls[5].name == "Enviar"


def test_the_look_skips_rinaris_own_window_in_front(tmp_path):
    backend, _host, tools = _setup()
    backend.front = 301
    result = _look(tools, tmp_path)
    assert result.data["window"]["id"] == 201


def test_a_look_at_a_window_by_title_or_the_whole_screen_with_a_grid(tmp_path):
    backend, host, tools = _setup()
    result = _look(tools, tmp_path, window="paint", screen=True, grid=True)
    assert result.data["window"]["id"] == 202
    assert ("capture", None) in backend.events
    # 1920x1080 → 1600x900: each capture pixel is 1.2 screen pixels.
    assert result.data["capture"]["width"] == 1600
    assert result.data["grid"] == {"columns": 12, "rows": 7, "cells": "A1 to L7"}
    assert host.hands.look.scale == pytest.approx(1.2)


def test_big_screens_are_scaled_and_points_map_back():
    size, scale = image_size_for(ScreenRect(-1920, 0, 3840, 2160))
    assert size == (1600, 900) and scale == pytest.approx(2.4)
    look = Look(None, ScreenRect(-1920, 0, 3840, 2160), scale, size, {}, grid=(12, 7))
    assert look.to_screen(100, 50) == (-1680, 120)
    assert look.cell("A1") == (round(-1920 + 1600 / 24 * 2.4), round(900 / 14 * 2.4))
    with pytest.raises(DesktopError):
        look.to_screen(1700, 10)
    with pytest.raises(DesktopError):
        look.cell("Z9")


# -- acting --------------------------------------------------------------------


def test_a_button_by_ref_is_used_through_the_control_without_the_mouse(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    result = tools["desktop.click"].handler({"ref": _ref(look, "«Enviar»")}, _ctx(tmp_path))
    assert result.ok and result.data["via"] == "control" and result.data["did"] == "invoke"
    assert ("control", "Enviar", "invoke", "", "", 1) in backend.events
    assert _mouse(backend) == []
    toggle = tools["desktop.click"].handler({"ref": _ref(look, "«Recordarme»")}, _ctx(tmp_path))
    assert toggle.data["did"] == "toggle"


def test_an_item_is_chosen_never_opened_by_a_click(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    # An item's «invoke» is a double click: it would open the file.
    result = tools["desktop.click"].handler({"ref": _ref(look, "«informe.pdf»")}, _ctx(tmp_path))
    assert result.data["did"] == "select"
    assert ("control", "informe.pdf", "select", "", "", 1) in backend.events


def test_without_a_control_action_the_real_mouse_clicks_its_center(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    canvas = tools["desktop.click"].handler({"ref": _ref(look, "«Lienzo»")}, _ctx(tmp_path))
    assert canvas.ok and canvas.data["via"] == "mouse"
    assert ("click", 410, 530, "left", 1) in backend.events
    forced = tools["desktop.click"].handler(
        {"ref": _ref(look, "«Enviar»"), "via": "mouse", "double": True}, _ctx(tmp_path)
    )
    assert forced.data["via"] == "mouse"
    assert ("click", 155, 344, "left", 2) in backend.events


def test_x_y_and_cells_are_pixels_of_the_capture(tmp_path):
    backend, _host, tools = _setup()
    _look(tools, tmp_path, grid=True)
    tools["desktop.click"].handler({"x": 10, "y": 20, "button": "right"}, _ctx(tmp_path))
    assert ("click", 110, 220, "right", 1) in backend.events
    tools["desktop.click"].handler({"cell": "a1"}, _ctx(tmp_path))
    assert backend.events[-1][:3] == ("click", 100 + round(800 / 24), 200 + round(600 / 18))


def test_acting_needs_a_look_and_refs_from_the_last_one(tmp_path):
    _backend, _host, tools = _setup()
    first = tools["desktop.click"].handler({"ref": 1}, _ctx(tmp_path))
    assert not first.ok and "Look first" in first.error.message
    _look(tools, tmp_path)
    missing = tools["desktop.click"].handler({"ref": 99}, _ctx(tmp_path))
    assert missing.error.code is ToolErrorCode.NOT_FOUND


def test_a_window_in_front_of_the_point_is_never_clicked_by_mistake(tmp_path):
    backend, _host, tools = _setup()
    _look(tools, tmp_path)
    backend.under = 999
    result = tools["desktop.click"].handler({"x": 10, "y": 10}, _ctx(tmp_path))
    assert not result.ok and result.error.details["reason"] == "covered"
    assert _mouse(backend) == []


def test_typing_into_a_field_replaces_or_appends_through_the_control(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    field = _ref(look, "field «Para»")
    replaced = tools["desktop.type"].handler(
        {"ref": field, "text": "juan@correo.com"}, _ctx(tmp_path)
    )
    assert replaced.data["via"] == "control"
    assert ("control", "Para", "set_value", "juan@correo.com", "", 1) in backend.events
    tools["desktop.type"].handler({"ref": field, "text": "x.com", "replace": False}, _ctx(tmp_path))
    assert ("control", "Para", "set_value", "ana@x.com", "", 1) in backend.events
    assert _mouse(backend) == []
    sent = tools["desktop.type"].handler(
        {"ref": field, "text": "hola", "submit": True}, _ctx(tmp_path)
    )
    assert sent.data["submitted"] and ("press", ("enter",), 1) in backend.events


def test_passwords_are_never_typed(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    by_ref = tools["desktop.type"].handler(
        {"ref": _ref(look, "«Clave»"), "text": "secreto"}, _ctx(tmp_path)
    )
    assert not by_ref.ok and by_ref.error.code is ToolErrorCode.PERMISSION_DENIED
    backend.focused = {"role": "edit", "name": "Contraseña", "password": True}
    focused = tools["desktop.type"].handler({"text": "secreto"}, _ctx(tmp_path))
    assert not focused.ok and focused.error.details["reason"] == "password"
    assert not any(
        event[0] in ("type", "control") and "secreto" in str(event) for event in backend.events
    )


def test_nothing_is_typed_when_the_app_would_not_say_what_has_the_focus(tmp_path):
    backend, _host, tools = _setup()
    backend.focused = {"unknown": True}
    refused = tools["desktop.type"].handler({"text": "secreto"}, _ctx(tmp_path))
    assert not refused.ok and refused.error.details["reason"] == "focus"
    assert "password" in refused.error.message
    assert not any(event[0] == "type" for event in backend.events)


class _Element:
    def __init__(self, password):
        self.CurrentIsPassword = password
        self.CurrentName = "Clave"
        self.CurrentControlType = 50004


class _Client:
    def __init__(self, failures, element):
        self.failures, self.element, self.calls = failures, element, 0

    def GetFocusedElement(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise OSError(-2147417843, "An outgoing call cannot be made (input-synchronous)")
        return self.element


def test_the_focus_is_asked_again_while_the_app_is_busy_and_never_guessed(monkeypatch):
    from rinari.desktop import uia

    monkeypatch.setattr(uia, "_FOCUS_WAIT_S", 0)
    busy_then_answers = _Client(failures=2, element=_Element(password=True))
    assert uia.focused_info(busy_then_answers) == {
        "password": True,
        "name": "Clave",
        "role": "edit",
    }
    assert busy_then_answers.calls == 3
    always_busy = _Client(failures=99, element=_Element(password=False))
    assert uia.focused_info(always_busy) == {"unknown": True}
    assert always_busy.calls == uia._FOCUS_TRIES
    assert uia.focused_info(_Client(failures=0, element=None)) == {}


def test_typing_without_a_ref_goes_to_the_window_in_front_never_to_rinari(tmp_path):
    backend, _host, tools = _setup()
    ok = tools["desktop.type"].handler({"text": "Hola\nadiós"}, _ctx(tmp_path))
    assert ok.ok and ("type", "Hola\nadiós") in backend.events
    backend.front = 301
    refused = tools["desktop.type"].handler({"text": "x"}, _ctx(tmp_path))
    assert not refused.ok and "Rinari's own app" in refused.error.message


def test_typing_stops_when_the_focus_moves(tmp_path):
    backend, _host, tools = _setup()

    def moving(text, still_ok=None):
        backend.front = 202
        return 0 if still_ok and not still_ok() else len(text)

    backend.type_text = moving
    result = tools["desktop.type"].handler({"text": "abc"}, _ctx(tmp_path))
    assert not result.ok and "Stopped after 0 of 3" in result.error.message


def test_keys_go_to_the_window_named_or_in_front(tmp_path):
    backend, _host, tools = _setup()
    result = tools["desktop.key"].handler({"keys": "Ctrl+Shift+S"}, _ctx(tmp_path))
    assert result.ok and ("press", ("ctrl", "shift", "s"), 1) in backend.events
    assert result.data["focused"] == {"role": "edit", "name": "Asunto"}
    tools["desktop.key"].handler({"keys": "f5", "window": "paint", "times": 2}, _ctx(tmp_path))
    assert ("window", 202, "focus") in backend.events and ("press", ("f5",), 2) in backend.events


def test_a_window_windows_will_not_bring_forward_is_said(tmp_path):
    backend, _host, tools = _setup()
    backend.focus_ok = False
    result = tools["desktop.key"].handler({"keys": "enter", "window": "paint"}, _ctx(tmp_path))
    assert not result.ok and result.error.details["reason"] == "focus"


def test_scroll_uses_the_list_itself_or_the_wheel(tmp_path):
    backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    by_control = tools["desktop.scroll"].handler(
        {"ref": _ref(look, "«Frutas»"), "direction": "down", "amount": 4}, _ctx(tmp_path)
    )
    assert by_control.data["via"] == "control"
    assert ("control", "Frutas", "scroll", "", "down", 4) in backend.events
    tools["desktop.scroll"].handler({"direction": "up"}, _ctx(tmp_path))
    assert ("wheel", 500, 500, "up", 3) in backend.events


def test_drag_and_the_clipboard(tmp_path):
    backend, _host, tools = _setup()
    _look(tools, tmp_path)
    tools["desktop.drag"].handler(
        {"from_x": 0, "from_y": 0, "to_x": 100, "to_y": 50}, _ctx(tmp_path)
    )
    assert ("drag", (100, 200), (200, 250)) in backend.events
    assert (
        tools["desktop.clipboard"].handler({"action": "read"}, _ctx(tmp_path)).data["text"]
        == "copiado"
    )
    tools["desktop.clipboard"].handler({"action": "write", "text": "pegar"}, _ctx(tmp_path))
    assert ("clipboard", "pegar") in backend.events


# -- shared hands (CU-2) ---------------------------------------------------------


def test_the_owners_touch_pauses_the_next_real_move_but_not_the_controls(tmp_path):
    backend, host, tools = _setup()
    look = _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.tick += 7  # the owner moved the mouse
    paused = tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path))
    assert not paused.ok and paused.error.code is ToolErrorCode.CANCELLED
    assert "¿Sigo?" in paused.error.message and host.hands.paused
    assert paused.presentation["data"]["reason"] == "paused"
    clicks = [event for event in backend.events if event[0] == "click"]
    assert len(clicks) == 1
    # Still paused for the rest of the turn; the controls keep working.
    assert not tools["desktop.key"].handler({"keys": "enter"}, _ctx(tmp_path)).ok
    assert tools["desktop.click"].handler({"ref": _ref(look, "«Enviar»")}, _ctx(tmp_path)).ok


@pytest.fixture
def _quick_wait(monkeypatch):
    monkeypatch.setattr("rinari.tools.native.desktop_hands.OWNER_STILL_S", 0.2)
    monkeypatch.setattr("rinari.tools.native.desktop_hands.OWNER_WAIT_S", 1.5)


def test_moving_the_mouse_makes_her_wait_and_look_again_not_stop(tmp_path, _quick_wait):
    backend, host, tools = _setup()
    look = _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.tick += 3  # the owner nudged the mouse
    backend.pointer = (backend.pointer[0] + 1, backend.pointer[1])
    lines = []
    ctx = _ctx(tmp_path)
    ctx.output_sink = lambda stream, text: lines.append((stream, text))
    started = time.monotonic()
    waited = tools["desktop.click"].handler({"x": 6, "y": 6}, ctx)
    assert time.monotonic() - started >= 0.2  # she waited until it was still
    # The frame and the orb are told while she waits, once.
    assert lines == [("status", "Waiting for the owner to let go of the mouse…\n")]
    assert not waited.ok and waited.error.retryable
    assert waited.presentation["data"]["reason"] == "moved"
    assert "look again" in waited.error.message
    assert not host.hands.paused and host.hands.waits == 1
    assert len([event for event in backend.events if event[0] == "click"]) == 1
    # After a new look she goes on.
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path)).ok
    assert tools["desktop.click"].handler({"ref": _ref(look, "«Enviar»")}, _ctx(tmp_path)).ok


def test_a_move_she_finds_already_still_needs_no_wait(tmp_path, _quick_wait, monkeypatch):
    monkeypatch.setattr("rinari.tools.native.desktop_hands.OWNER_STILL_S", 5.0)
    backend, host, tools = _setup()
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.tick += 3
    backend.pointer = (40, 40)
    backend.idle = 6_000  # they let go six seconds ago
    lines = []
    ctx = _ctx(tmp_path)
    ctx.output_sink = lambda stream, text: lines.append((stream, text))
    started = time.monotonic()
    waited = tools["desktop.click"].handler({"x": 6, "y": 6}, ctx)
    assert time.monotonic() - started < 1.0 and lines == []
    assert waited.presentation["data"]["reason"] == "moved" and not host.hands.paused


def test_typing_or_a_hand_that_stays_on_the_mouse_still_stops_her(tmp_path, _quick_wait):
    # The keyboard (input with the pointer where she left it): she stops and asks.
    backend, host, tools = _setup()
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.tick += 1
    stopped = tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path))
    assert stopped.presentation["data"]["reason"] == "paused" and host.hands.paused

    # A hand that keeps moving the mouse past the wait: she stops and asks.
    backend, host, tools = _setup()
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.pointer = (90, 90)
    moving = threading.Event()

    def keep_moving():
        while not moving.is_set():
            backend.tick += 1
            time.sleep(0.05)

    mover = threading.Thread(target=keep_moving, daemon=True)
    mover.start()
    try:
        stopped = tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path))
    finally:
        moving.set()
        mover.join()
    assert stopped.presentation["data"]["reason"] == "paused" and host.hands.paused
    assert len([event for event in backend.events if event[0] == "click"]) == 1


def test_after_three_waits_in_a_turn_the_fourth_move_stops_her(tmp_path, _quick_wait):
    backend, host, tools = _setup()
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    for step in range(3):
        backend.tick += 1
        backend.pointer = (300 + step, 300)
        result = tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path))
        assert result.presentation["data"]["reason"] == "moved"
    backend.tick += 1
    backend.pointer = (400, 400)
    result = tools["desktop.click"].handler({"x": 6, "y": 6}, _ctx(tmp_path))
    assert result.presentation["data"]["reason"] == "paused" and host.hands.paused


def test_stopping_the_turn_while_she_waits_stops_at_once(tmp_path, _quick_wait):
    backend, _host, tools = _setup()
    _look(tools, tmp_path)
    assert tools["desktop.click"].handler({"x": 5, "y": 5}, _ctx(tmp_path)).ok
    backend.tick += 1
    backend.pointer = (70, 70)
    ctx = _ctx(tmp_path)
    ctx.cancellation = SimpleNamespace(is_cancelled=lambda: True)
    result = tools["desktop.click"].handler({"x": 6, "y": 6}, ctx)
    assert result.presentation["data"]["reason"] == "cancelled"


def test_one_chat_at_a_time_on_the_mouse_and_keyboard(tmp_path, monkeypatch):
    _backend, _host, tools = _setup()
    _look(tools, tmp_path)
    monkeypatch.setattr("rinari.tools.native.desktop_hands.HANDS_WAIT_S", 0.05)
    held = threading.Event()
    release = threading.Event()

    def other_chat():
        with hands_module.HANDS_LOCK:
            held.set()
            release.wait(2)

    thread = threading.Thread(target=other_chat)
    thread.start()
    held.wait(2)
    try:
        busy = tools["desktop.click"].handler({"x": 1, "y": 1}, _ctx(tmp_path))
    finally:
        release.set()
        thread.join()
    assert not busy.ok and busy.error.details["reason"] == "busy"


# -- keys --------------------------------------------------------------------------


def test_shortcuts_are_read_as_modifiers_and_one_key():
    assert parse_keys("Ctrl+Shift+S") == ["ctrl", "shift", "s"]
    assert parse_keys("shift+ctrl+tab") == ["ctrl", "shift", "tab"]
    assert parse_keys("Intro") == ["enter"]
    assert parse_keys("ctrl++") == ["ctrl", "+"]
    assert parse_keys("Supr") == ["delete"]
    for bad in ("", "ctrl", "ctrl+a+b", "hyper+x"):
        with pytest.raises(DesktopError):
            parse_keys(bad)


# -- what each call is for the policy ---------------------------------------------


def test_what_cannot_be_undone_is_classified_to_be_confirmed(tmp_path):
    _backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    send = tools["desktop.click"].classify({"ref": _ref(look, "«Enviar»"), "effect": "send"})
    assert send.capability == "desktop.commit"
    assert send.target == "send|click «Enviar» (button) — OUTLOOK"
    plain = tools["desktop.click"].classify({"ref": _ref(look, "«Enviar»")})
    assert plain.capability == "desktop.act"
    typed = tools["desktop.type"].classify(
        {"ref": _ref(look, "field «Para»"), "text": "hola", "submit": True, "effect": "send"}
    )
    assert typed.target == 'send|type "hola" and press Enter into «Para» (field) — OUTLOOK'
    assert tools["desktop.snapshot"].classify({}).capability == "desktop.read"


def test_an_irreversible_action_is_granted_by_its_effect_and_app(tmp_path):
    _backend, _host, tools = _setup()
    look = _look(tools, tmp_path)
    send = tools["desktop.click"].classify({"ref": _ref(look, "«Enviar»"), "effect": "send"})
    assert send.grant_key == "send|outlook"
    # A window named by a piece of its title is its app.
    keys = tools["desktop.key"].classify(
        {"keys": "ctrl+enter", "effect": "send", "window": "Correo nuevo"}
    )
    assert keys.target == "send|press ctrl+enter — OUTLOOK" and keys.grant_key == "send|outlook"


def test_the_card_of_an_irreversible_action_shows_what_and_where(tmp_path):
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
    from rinari.shared.clock import FakeClock
    from rinari.tools.definition import ToolContext
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    _backend, _host, tools = _setup()
    asked = []
    registry = ToolRegistry()
    for tool in tools.values():
        registry.register(tool)
    runtime = ToolRuntime(
        registry,
        PolicyEngine(),
        ApprovalEngine(prompt=lambda request: (asked.append(request), "n")[1]),
    )
    ctx = ToolContext(
        session_id="s1",
        kind="CHAT",
        cwd=tmp_path,
        project_root=None,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(tmp_path, (tmp_path,)),
        limits=ProcessLimits(),
        artifact_root=tmp_path,
        clock=FakeClock(),
    )
    look = _look(tools, tmp_path)
    runtime.execute("desktop.click", {"ref": _ref(look, "«Enviar»"), "effect": "send"}, ctx)
    [request] = asked
    assert request.rule_id == "desktop_commit"
    assert request.target == "send|click «Enviar» (button) — OUTLOOK"
    assert request.grant_target == "send|outlook"


class _ThreeApps(FakeHands):
    """Outlook (201), a chat app (203) and a browser (204): any can be in front."""

    def windows(self):
        return [
            *super().windows(),
            WindowInfo(
                203, "general | Slack", "slack", focused=self.front == 203, extra={"pid": 70}
            ),
            WindowInfo(
                204, "Banco - Google Chrome", "chrome", focused=self.front == 204, extra={"pid": 80}
            ),
        ]


def _gated(tmp_path, answers, backend=None, grants=None):
    """The desktop tools behind the real policy and approvals. Each answer
    answers one card; a callable one can change the desktop while it waits."""
    from rinari.policy.approvals import ApprovalEngine
    from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
    from rinari.shared.clock import FakeClock
    from rinari.tools.definition import ToolContext
    from rinari.tools.registry import ToolRegistry
    from rinari.tools.runtime import ToolRuntime

    backend = backend or _ThreeApps()
    tools = {tool.name: tool for tool in desktop_tools(DesktopHost(backend, confirm=True))}
    registry = ToolRegistry()
    for tool in tools.values():
        registry.register(tool)
    asked = []

    def prompt(request):
        asked.append(request)
        answer = answers.pop(0) if answers else "n"
        return answer() if callable(answer) else answer

    approvals = ApprovalEngine(prompt=prompt, session_grants=grants)
    runtime = ToolRuntime(registry, PolicyEngine(), approvals)
    ctx = ToolContext(
        session_id="s1",
        kind="CHAT",
        cwd=tmp_path,
        project_root=None,
        user_home=tmp_path,
        profile=PermissionProfile.WORKSPACE,
        sandbox=FilesystemSandbox(tmp_path, (tmp_path,)),
        limits=ProcessLimits(),
        artifact_root=tmp_path,
        clock=FakeClock(),
    )
    return backend, tools, runtime, ctx, asked


def test_typing_without_a_ref_asks_for_the_app_in_front_not_the_one_looked_at(tmp_path):
    backend, tools, runtime, ctx, asked = _gated(tmp_path, ["s", "n"])
    look = _look(tools, tmp_path)
    send = {"ref": _ref(look, "«Enviar»"), "effect": "send"}
    assert runtime.execute("desktop.click", send, ctx).ok
    backend.events.clear()
    backend.front = 203  # the chat app, which nobody looked at
    typed = runtime.execute(
        "desktop.type", {"text": "te quiero", "submit": True, "effect": "send"}, ctx
    )
    assert len(asked) == 2
    assert asked[1].target == 'send|type "te quiero" and press Enter — slack'
    assert asked[1].grant_target == "send|slack"
    assert not typed.ok and _mouse(backend) == []


def test_a_key_without_a_window_asks_for_each_app_in_front(tmp_path):
    backend, tools, runtime, ctx, asked = _gated(tmp_path, ["s", "n", "n"])
    _look(tools, tmp_path)
    assert runtime.execute("desktop.key", {"keys": "enter", "effect": "send"}, ctx).ok
    assert asked[0].target == "send|press enter — OUTLOOK"
    for front in (203, 204):
        backend.events.clear()
        backend.front = front
        pressed = runtime.execute("desktop.key", {"keys": "enter", "effect": "send"}, ctx)
        assert not pressed.ok and _mouse(backend) == []
    assert [request.grant_target for request in asked] == [
        "send|outlook",
        "send|slack",
        "send|chrome",
    ]


def test_one_window_named_in_different_ways_is_asked_for_once(tmp_path):
    _backend, tools, runtime, ctx, asked = _gated(tmp_path, ["s"])
    look = _look(tools, tmp_path)
    assert runtime.execute(
        "desktop.click", {"ref": _ref(look, "«Enviar»"), "effect": "send"}, ctx
    ).ok
    for window in ("201", "Outlook", "Correo nuevo", "Correo nuevo - Outlook"):
        args = {"keys": "ctrl+enter", "effect": "send", "window": window}
        pressed = runtime.execute("desktop.key", args, ctx)
        assert pressed.ok, pressed.error
    assert len(asked) == 1


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("desktop.type", {"text": "te quiero", "submit": True, "effect": "send"}),
        ("desktop.key", {"keys": "enter", "effect": "send"}),
    ],
)
def test_nothing_goes_to_another_app_that_came_to_the_front_while_the_card_waited(
    tmp_path, tool, args
):
    backend = _ThreeApps()

    def approved_as_the_chat_app_comes_forward():
        backend.front = 203
        return "y"

    _backend, tools, runtime, ctx, asked = _gated(
        tmp_path, [approved_as_the_chat_app_comes_forward], backend
    )
    _look(tools, tmp_path)
    result = runtime.execute(tool, args, ctx)
    assert asked[0].grant_target == "send|outlook"
    assert not result.ok and result.error.details["reason"] == "focus"
    assert "«slack»" in result.error.message and "«OUTLOOK»" in result.error.message
    assert _mouse(backend) == []


def test_when_no_app_is_known_the_grant_covers_exactly_what_the_card_showed(tmp_path):
    backend, _host, tools = _setup()
    backend.front = None
    keys = tools["desktop.key"].classify({"keys": "enter", "effect": "send"})
    assert keys.target == "send|press enter" and keys.grant_key == keys.target


@pytest.mark.parametrize("rule_id", ["desktop_commit", None])
def test_a_grant_kept_from_before_its_binding_covers_a_send_and_nothing_else(tmp_path, rule_id):
    """A conversation's (or a task's, with no rule) grant from before grants
    named an effect: it keeps covering a send, so a scheduled task that sends
    still runs, but never a delete, a purchase or a publication."""
    from rinari.policy.approvals import ApprovalGrant, GrantScope

    kept = [ApprovalGrant("desktop.commit", GrantScope.SESSION, None, "s1", rule_id=rule_id)]
    backend, tools, runtime, ctx, asked = _gated(tmp_path, ["n", "n", "n"], grants=kept)
    look = _look(tools, tmp_path)
    for effect, control in (
        ("delete", "«informe.pdf»"),
        ("buy", "«Enviar»"),
        ("publish", "«Enviar»"),
    ):
        result = runtime.execute(
            "desktop.click", {"ref": _ref(look, control), "effect": effect}, ctx
        )
        assert not result.ok and asked[-1].target.startswith(f"{effect}|")
    assert len(asked) == 3 and _mouse(backend) == []
    assert runtime.execute(
        "desktop.click", {"ref": _ref(look, "«Enviar»"), "effect": "send"}, ctx
    ).ok
    assert len(asked) == 3
    # Bound to that send from now on.
    assert kept[0].target == "send|outlook"


def test_the_owner_can_turn_the_confirmation_off(tmp_path):
    _backend, _host, tools = _setup(confirm=False)
    look = _look(tools, tmp_path)
    send = tools["desktop.click"].classify({"ref": _ref(look, "«Enviar»"), "effect": "send"})
    assert send.capability == "desktop.act"


@pytest.mark.parametrize(
    ("profile", "act", "commit"),
    [
        (PermissionProfile.READ_ONLY, PolicyAction.DENY, PolicyAction.DENY),
        (PermissionProfile.WORKSPACE, PolicyAction.ALLOW, PolicyAction.ASK),
        (PermissionProfile.FULL_ACCESS, PolicyAction.ALLOW, PolicyAction.ASK),
    ],
)
def test_no_grants_for_acting_only_for_what_cannot_be_undone(tmp_path, profile, act, commit):
    scope = SessionScope(kind="CHAT", root=None, cwd=tmp_path, profile=profile)
    policy = PolicyEngine()
    assert policy.decide("desktop.act", scope, target="click «Lienzo» (pane)").action is act
    decision = policy.decide(
        "desktop.commit", scope, target="send|click «Enviar» (button) — OUTLOOK"
    )
    assert decision.action is commit
    if commit is PolicyAction.ASK:
        assert decision.rule_id == "desktop_commit" and "allow_session" in decision.choices


def test_the_screen_is_outside_content():
    tool = SimpleNamespace(name="desktop.snapshot", manifest={})
    assert _external_source(ClassifiedAction("desktop.read", "screen"), tool) == (
        "desktop screen",
        "desktop:screen",
    )
    assert _external_source(ClassifiedAction("desktop.read", "clipboard"), tool) is None


def test_they_are_always_on_demand_even_in_presencia():
    host = DesktopHost(FakeHands(), loaded=True)
    tools = {tool.name: tool for tool in desktop_tools(host)}
    level_three = [
        name for name in tools if name not in ("desktop.open", "desktop.media", "desktop.windows")
    ]
    assert len(level_three) == 7
    assert not any(tools[name].always_loaded for name in level_three)
    assert all(
        tools[name].always_loaded for name in ("desktop.open", "desktop.media", "desktop.windows")
    )
