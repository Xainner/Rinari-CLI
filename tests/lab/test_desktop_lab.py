"""Rinari's hands on a real Windows window: the lab (idea-orbe.md §8).

`desktop_lab.ps1` opens a window with real controls and a canvas without
them. The first group reads and acts through UI Automation while the window
sits beyond every screen: it takes no focus and moves no mouse, so it can run
anywhere (RINARI_DESKTOP_LAB=1). The second group uses the real mouse and
keyboard on a window on screen, so it runs only where nobody is using the PC
(RINARI_DESKTOP_LAB_INPUT=1, as in the Windows CI).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="the Windows desktop"),
    pytest.mark.skipif(os.environ.get("RINARI_DESKTOP_LAB") != "1", reason="RINARI_DESKTOP_LAB=1"),
]

LAB = Path(__file__).with_name("desktop_lab.ps1")
NO_WINDOW = 0x08000000


def _open_lab(tmp_path: Path, on_screen: bool):
    ready = tmp_path / "hwnd.txt"
    args = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(LAB),
        "-Ready",
        str(ready),
    ]
    if on_screen:
        args.append("-OnScreen")
    process = subprocess.Popen(args, creationflags=NO_WINDOW)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if ready.exists() and ready.read_text().strip():
            return process, int(ready.read_text().strip())
        if process.poll() is not None:
            raise RuntimeError("the lab window did not open")
        time.sleep(0.1)
    process.kill()
    raise RuntimeError("the lab window took too long to open")


@pytest.fixture
def lab(tmp_path, request):
    on_screen = bool(getattr(request, "param", False))
    process, hwnd = _open_lab(tmp_path, on_screen)
    try:
        yield hwnd
    finally:
        process.kill()
        process.wait(10)


@pytest.fixture
def hands(tmp_path):
    from rinari.desktop.windows import WindowsDesktop
    from rinari.tools.native.desktop import DesktopHost, desktop_tools

    host = DesktopHost(WindowsDesktop())
    tools = {tool.name: tool for tool in desktop_tools(host)}
    ctx = SimpleNamespace(
        artifact_store=None, artifact_root=tmp_path, session_id="lab", cancellation=None
    )

    def call(name, **args):
        return tools[name].handler(args, ctx)

    return SimpleNamespace(call=call, host=host)


def _ref(look, text):
    for line in look.data["controls"].splitlines():
        if text in line:
            return int(line.split("]")[0].lstrip("["))
    raise AssertionError(f"{text} not in the look:\n{look.data['controls']}")


def _status(hands, hwnd):
    """The lab's status line: «Listo», or what the last action did («Enviado: Juno»)."""
    look = hands.call("desktop.snapshot", window=str(hwnd))
    for line in look.data["controls"].splitlines():
        if "] text «" not in line:
            continue
        name = line.split("«", 1)[1].split("»")[0]
        if name == "Listo" or name.split(":")[0] in (
            "Enviado",
            "Recordar",
            "Fruta",
            "Color",
            "Lienzo",
            "Rueda",
        ):
            return name
    return ""


def test_it_reads_and_acts_through_the_controls_off_screen(lab, hands):
    look = hands.call("desktop.snapshot", window=str(lab))
    assert look.ok, look.error
    assert "beyond every screen" in look.data["note"]
    text = look.data["controls"]
    assert "field «Nombre»" in text and "checkbox «Recordarme» off" in text
    assert "field «Clave» (password: the owner types it)" in text
    # The capture is the window itself, drawn off screen, with its marks.
    from PIL import Image

    with Image.open(look.images[0].path) as image:
        low, high = image.convert("L").getextrema()
    assert high - low > 50

    typed = hands.call("desktop.type", ref=_ref(look, "field «Nombre»"), text="Juno")
    assert typed.ok and typed.data["via"] == "control" and typed.data["state"]["value"] == "Juno"
    refused = hands.call("desktop.type", ref=_ref(look, "field «Clave»"), text="secreto")
    assert not refused.ok and refused.error.details["reason"] == "password"
    sent = hands.call("desktop.click", ref=_ref(look, "button «Enviar»"))
    assert sent.ok and sent.data["via"] == "control"
    assert _status(hands, lab) == "Enviado: Juno"

    look = hands.call("desktop.snapshot", window=str(lab))
    hands.call("desktop.click", ref=_ref(look, "checkbox «Recordarme»"))
    assert _status(hands, lab) == "Recordar: si"
    look = hands.call("desktop.snapshot", window=str(lab))
    picked = hands.call("desktop.click", ref=_ref(look, "list item «Fruta 3»"))
    # Chosen, not opened (an item's «invoke» is a double click). A classic
    # Win32 list is not told of a selection made this way, so the lab's status
    # stays: the skill says to redo it with via: mouse when the app did not react.
    assert (
        picked.ok
        and picked.data["did"] == "select"
        and picked.data["state"].get("selected") is True
    )
    scrolled = hands.call(
        "desktop.scroll", ref=_ref(look, "list «Frutas»"), direction="down", amount=10
    )
    assert scrolled.ok and scrolled.data["via"] == "control"


@pytest.mark.skipif(
    os.environ.get("RINARI_DESKTOP_LAB_INPUT") != "1",
    reason="changes the clipboard: only on a free PC (RINARI_DESKTOP_LAB_INPUT=1)",
)
def test_the_clipboard_round_trip_restores_what_was_there(hands):
    before = hands.call("desktop.clipboard", action="read")
    assert before.ok
    try:
        assert hands.call("desktop.clipboard", action="write", text="Rinari ñandú 🎧").ok
        assert hands.call("desktop.clipboard", action="read").data["text"] == "Rinari ñandú 🎧"
    finally:
        hands.call("desktop.clipboard", action="write", text=before.data["text"])


input_only = pytest.mark.skipif(
    os.environ.get("RINARI_DESKTOP_LAB_INPUT") != "1",
    reason="RINARI_DESKTOP_LAB_INPUT=1: the real mouse and keyboard, only on a free PC",
)


@input_only
@pytest.mark.parametrize("lab", [True], indirect=True)
def test_the_real_mouse_and_keyboard_on_a_window_on_screen(lab, hands):
    from rinari.desktop import win_input

    assert hands.host.backend.window_action(lab, "focus")
    look = hands.call("desktop.snapshot", window=str(lab), grid=True)
    assert look.ok and "beyond every screen" not in look.data["note"]
    canvas = _ref(look, "pane «Lienzo»")
    clicked = hands.call("desktop.click", ref=canvas)
    assert clicked.ok and clicked.data["via"] == "mouse"
    assert _status(hands, lab).startswith("Lienzo: ")

    look = hands.call("desktop.snapshot", window=str(lab))
    typed = hands.call(
        "desktop.type", ref=_ref(look, "field «Nombre»"), text="Rinari ñ", via="keyboard"
    )
    assert typed.ok and typed.data["via"] == "keyboard"
    hands.call("desktop.key", keys="enter", window=str(lab))
    look = hands.call("desktop.snapshot", window=str(lab))
    assert 'field «Nombre» = "Rinari ñ"' in look.data["controls"]

    wheel = hands.call(
        "desktop.scroll", ref=_ref(look, "pane «Lienzo»"), direction="down", amount=1
    )
    assert wheel.ok and wheel.data["via"] == "mouse"
    assert _status(hands, lab) == "Rueda: -120"

    # The owner moves the mouse: the next real move waits until it is still and
    # asks for a new look; after it she goes on.
    win_input.move(5, 5)
    moved = hands.call("desktop.click", ref=_ref(look, "pane «Lienzo»"))
    assert not moved.ok and moved.error.details["reason"] == "moved"
    look = hands.call("desktop.snapshot", window=str(lab))
    again = hands.call("desktop.click", ref=_ref(look, "pane «Lienzo»"))
    assert again.ok and again.data["via"] == "mouse"
    # A key with the pointer where she left it (the owner typing): she stops.
    win_input.press(["shift"])
    paused = hands.call("desktop.click", ref=_ref(look, "pane «Lienzo»"))
    assert not paused.ok and paused.error.details["reason"] == "paused"
    # Through the controls she can go on.
    assert hands.call("desktop.click", ref=_ref(look, "button «Enviar»")).ok
