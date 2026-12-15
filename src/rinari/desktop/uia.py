"""Windows UI Automation: read a window's controls and act through them.

Level 3 of the hands (idea-orbe.md §4.3, CU-1). UI Automation is how Windows
describes every control of every app (its name, its role, where it is, what
it can do), the tree a screen reader reads. Acting through it (Invoke,
Toggle, Select, Expand, a new value) moves no mouse and takes no focus, so
Rinari can do it while the owner works.

The native client (UIAutomationCore, through comtypes) and not the one in
.NET: the .NET client sees most Win32 and WinForms controls as nameless
panes. Every call runs on one thread of its own, in the multithreaded COM
apartment UI Automation asks clients for, aware of each monitor's scale so
every rectangle is in physical pixels. The elements a look found stay alive
there: acting on one is acting on that very control, not on a guess.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

from rinari.desktop.backend import DesktopError

# UI Automation's control type ids (UIA_*ControlTypeId), by the names Rinari says.
CONTROL_TYPES = {
    50000: "button", 50001: "calendar", 50002: "checkbox", 50003: "combobox", 50004: "edit",
    50005: "hyperlink", 50006: "image", 50007: "listitem", 50008: "list", 50009: "menu",
    50010: "menubar", 50011: "menuitem", 50012: "progressbar", 50013: "radio", 50014: "scrollbar",
    50015: "slider", 50016: "spinner", 50017: "statusbar", 50018: "tab", 50019: "tabitem",
    50020: "text", 50021: "toolbar", 50022: "tooltip", 50023: "tree", 50024: "treeitem",
    50025: "custom", 50026: "group", 50027: "thumb", 50028: "datagrid", 50029: "dataitem",
    50030: "document", 50031: "splitbutton", 50032: "window", 50033: "pane", 50034: "header",
    50035: "headeritem", 50036: "table", 50037: "titlebar", 50038: "separator",
    50039: "semanticzoom", 50040: "appbar",
}  # fmt: skip
# Roles that only lay others out: listed only with a name or something to do.
_LAYOUT = frozenset(
    {"pane", "group", "custom", "image", "list", "menubar", "toolbar", "text", "titlebar",
     "statusbar", "tab", "tree", "table", "datagrid", "header", "window", "menu"}
)  # fmt: skip
# Never worth a line: parts of other controls.
_SKIP = frozenset({"scrollbar", "thumb", "separator", "tooltip", "semanticzoom"})

# Property ids (UIA_*PropertyId).
P_RUNTIME_ID = 30000
P_BOUNDS = 30001
P_CONTROL_TYPE = 30003
P_NAME = 30005
P_FOCUSED = 30008
P_ENABLED = 30010
P_PASSWORD = 30019
P_OFFSCREEN = 30022
# Pattern availability ids (UIA_Is*PatternAvailablePropertyId), by Rinari's action names.
_AVAILABLE = {
    "invoke": 30031,
    "toggle": 30041,
    "select": 30036,
    "expand": 30028,
    "set_value": 30043,
    "scroll": 30034,
}
_VALUE_VALUE = 30045
_VALUE_IS_READONLY = 30046
_TOGGLE_STATE = 30086
_EXPAND_STATE = 30070
_IS_SELECTED = 30079
# Pattern ids (UIA_*PatternId).
PAT_INVOKE = 10000
PAT_SELECTION_ITEM = 10010
PAT_VALUE = 10002
PAT_SCROLL = 10004
PAT_EXPAND = 10005
PAT_TOGGLE = 10015
TREE_SCOPE_DESCENDANTS = 4
UIA_E_ELEMENTNOTAVAILABLE = -2147220991
UIA_E_ELEMENTNOTENABLED = -2147220992
UIA_E_NOTSUPPORTED = -2147220990
_TOGGLE_NAMES = {0: "off", 1: "on", 2: "mixed"}
_EXPAND_NAMES = {0: "collapsed", 1: "expanded", 2: "partly expanded", 3: "leaf"}

_CACHED = (
    P_RUNTIME_ID, P_BOUNDS, P_CONTROL_TYPE, P_NAME, P_FOCUSED, P_ENABLED, P_PASSWORD, P_OFFSCREEN,
    *_AVAILABLE.values(), _VALUE_VALUE, _VALUE_IS_READONLY, _TOGGLE_STATE, _EXPAND_STATE,
    _IS_SELECTED,
)  # fmt: skip


@dataclass(slots=True)
class Found:
    """One control of a look: what UI Automation said of it and its live element."""

    role: str
    name: str
    rect: tuple[int, int, int, int]
    actions: tuple[str, ...]
    value: str
    enabled: bool
    focused: bool
    password: bool
    toggled: str | None
    expanded: str | None
    selected: bool
    element: Any = None


class _Worker:
    """One thread for every UI Automation call, so its COM objects stay valid."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="rinari-uia", initializer=self._init
        )
        self._client: Any = None
        self._module: Any = None
        self._error: str | None = None

    def _init(self) -> None:
        with _suppress():
            ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            if "comtypes" not in sys.modules:
                # comtypes initializes COM on import; UI Automation clients go
                # in the multithreaded apartment.
                sys.coinit_flags = 0  # type: ignore[attr-defined]
            import comtypes
            import comtypes.client

            with _suppress():
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            module = comtypes.client.GetModule("UIAutomationCore.dll")
            client = comtypes.client.CreateObject(
                module.CUIAutomation, interface=module.IUIAutomation
            )
            # An app that stopped answering must not hold every later call.
            with _suppress():
                client2 = client.QueryInterface(module.IUIAutomation2)
                client2.ConnectionTimeout = 2000
                client2.TransactionTimeout = 8000
            self._client, self._module = client, module
        except Exception as exc:  # no comtypes, no UI Automation: said once, on use
            self._error = str(exc) or exc.__class__.__name__

    def run(self, fn, timeout: float) -> Any:
        future: Future = self._pool.submit(self._call, fn)
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            raise DesktopError(
                "failed",
                "The app did not answer UI Automation in time (it may be busy or showing a "
                "dialog). Look again in a moment.",
            ) from None

    def _call(self, fn) -> Any:
        if self._client is None:
            raise DesktopError(
                "unsupported", f"UI Automation is not available here ({self._error or 'unknown'})."
            )
        return fn(self._client, self._module)


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc) -> bool:
        return True


_worker: _Worker | None = None
_worker_lock = threading.Lock()


def _the_worker() -> _Worker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _Worker()
        return _worker


def _rect(value: Any) -> tuple[int, int, int, int] | None:
    try:
        x, y, w, h = (float(v) for v in value)
    except Exception:
        return None
    if not (w > 0 and h > 0) or any(v != v or abs(v) == float("inf") for v in (x, y, w, h)):
        return None
    return (round(x), round(y), round(w), round(h))


def _overlaps(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[0] + b[2] and a[0] + a[2] > b[0] and a[1] < b[1] + b[3] and a[1] + a[3] > b[1]


def _cached(element: Any, prop: int) -> Any:
    try:
        return element.GetCachedPropertyValue(prop)
    except Exception:
        return None


def _found(element: Any) -> Found | None:
    role = CONTROL_TYPES.get(int(_cached(element, P_CONTROL_TYPE) or 0), "custom")
    if role in _SKIP:
        return None
    rect = _rect(_cached(element, P_BOUNDS))
    if rect is None:
        return None
    actions = tuple(name for name, prop in _AVAILABLE.items() if _cached(element, prop))
    if "set_value" in actions and _cached(element, _VALUE_IS_READONLY):
        actions = tuple(a for a in actions if a != "set_value")
    name = str(_cached(element, P_NAME) or "").strip()
    password = bool(_cached(element, P_PASSWORD))
    value = ""
    if _cached(element, _AVAILABLE["set_value"]) and not password:
        raw = _cached(element, _VALUE_VALUE)
        value = str(raw or "")
        if value == name:
            value = ""
    toggled = (
        _TOGGLE_NAMES.get(int(_cached(element, _TOGGLE_STATE) or 0))
        if "toggle" in actions
        else None
    )
    expanded = (
        _EXPAND_NAMES.get(int(_cached(element, _EXPAND_STATE) or 0))
        if "expand" in actions
        else None
    )
    return Found(
        role=role,
        name=name,
        rect=rect,
        actions=actions,
        value=value[:200],
        enabled=bool(_cached(element, P_ENABLED)),
        focused=bool(_cached(element, P_FOCUSED)),
        password=password,
        toggled=toggled,
        expanded=expanded,
        selected=bool(_cached(element, _IS_SELECTED)) if "select" in actions else False,
        element=element,
    )


def window_controls(
    hwnd: int, window: tuple[int, int, int, int], on_screen: bool, limit: int
) -> tuple[list[Found], int]:
    """The controls of a window worth naming, in the order they read, and how many more.

    `on_screen`: the window is on a screen, so controls UI Automation marks
    as offscreen (a list's rows scrolled away, a hidden tab) are left out; a
    window beyond every screen (the lab) reports all of its controls that way.
    """

    def look(client, _module):
        try:
            root = client.ElementFromHandle(hwnd)
        except Exception as exc:
            raise DesktopError("not_found", "That window is gone; list the windows again.") from exc
        request = client.CreateCacheRequest()
        for prop in _CACHED:
            with _suppress():
                request.AddProperty(prop)
        elements = root.FindAllBuildCache(
            TREE_SCOPE_DESCENDANTS, client.CreateTrueCondition(), request
        )
        rows: list[Found] = []
        more = 0
        for index in range(elements.Length):
            element = elements.GetElement(index)
            if on_screen and _cached(element, P_OFFSCREEN):
                continue
            row = _found(element)
            if row is None or not _overlaps(row.rect, window):
                continue
            if row.role in _LAYOUT and not row.name and not row.actions:
                continue
            if len(rows) >= limit:
                more += 1
                continue
            rows.append(row)
        return rows, more

    return _the_worker().run(look, 25)


def act(
    found: Found, action: str, value: str = "", direction: str = "", amount: int = 1
) -> dict[str, Any]:
    """Do `action` through the control's own pattern; what it reports right after."""

    def do(_client, module):
        element = found.element
        try:
            if action == "invoke":
                _pattern(element, module, PAT_INVOKE, module.IUIAutomationInvokePattern).Invoke()
            elif action == "toggle":
                _pattern(element, module, PAT_TOGGLE, module.IUIAutomationTogglePattern).Toggle()
            elif action == "select":
                _pattern(
                    element, module, PAT_SELECTION_ITEM, module.IUIAutomationSelectionItemPattern
                ).Select()
            elif action == "expand":
                _pattern(
                    element, module, PAT_EXPAND, module.IUIAutomationExpandCollapsePattern
                ).Expand()
            elif action == "collapse":
                _pattern(
                    element, module, PAT_EXPAND, module.IUIAutomationExpandCollapsePattern
                ).Collapse()
            elif action == "set_value":
                if found.password:
                    raise DesktopError("password", _PASSWORD)
                _pattern(element, module, PAT_VALUE, module.IUIAutomationValuePattern).SetValue(
                    value
                )
            elif action == "focus":
                element.SetFocus()
            elif action == "scroll":
                scroll = _pattern(element, module, PAT_SCROLL, module.IUIAutomationScrollPattern)
                # ScrollAmount: 1 small decrement, 4 small increment, 2 none.
                horizontal = direction in ("left", "right")
                step = 1 if direction in ("up", "left") else 4
                for _ in range(max(1, amount)):
                    if horizontal:
                        scroll.Scroll(step, 2)
                    else:
                        scroll.Scroll(2, step)
            else:
                raise DesktopError("invalid", f"Unknown control action {action}.")
        except DesktopError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc
        return _state(element)

    return _the_worker().run(do, 20)


def _pattern(element: Any, module: Any, pattern_id: int, interface: Any) -> Any:
    raw = element.GetCurrentPattern(pattern_id)
    if not raw:
        raise DesktopError("unsupported", "That control does not offer this action.")
    return raw.QueryInterface(interface)


def _state(element: Any) -> dict[str, Any]:
    state: dict[str, Any] = {}
    with _suppress():
        state["name"] = str(element.CurrentName or "")
    with _suppress():
        if not element.CurrentIsPassword and element.GetCurrentPropertyValue(
            _AVAILABLE["set_value"]
        ):
            state["value"] = str(element.GetCurrentPropertyValue(_VALUE_VALUE) or "")[:200]
    with _suppress():
        if element.GetCurrentPropertyValue(_AVAILABLE["toggle"]):
            state["toggled"] = _TOGGLE_NAMES.get(
                int(element.GetCurrentPropertyValue(_TOGGLE_STATE) or 0)
            )
    with _suppress():
        if element.GetCurrentPropertyValue(_AVAILABLE["expand"]):
            state["expanded"] = _EXPAND_NAMES.get(
                int(element.GetCurrentPropertyValue(_EXPAND_STATE) or 0)
            )
    with _suppress():
        if element.GetCurrentPropertyValue(_AVAILABLE["select"]):
            state["selected"] = bool(element.GetCurrentPropertyValue(_IS_SELECTED))
    return state


def _translate(exc: Exception) -> DesktopError:
    code = getattr(exc, "hresult", None)
    if code is None and getattr(exc, "args", None):
        first = exc.args[0]
        code = first if isinstance(first, int) else None
    if code == UIA_E_ELEMENTNOTAVAILABLE:
        return DesktopError(
            "gone", "That control is no longer there: look again (desktop.snapshot)."
        )
    if code == UIA_E_ELEMENTNOTENABLED:
        return DesktopError("disabled", "That control is disabled right now.")
    if code == UIA_E_NOTSUPPORTED:
        return DesktopError("unsupported", "That control does not offer this action.")
    return DesktopError("failed", f"The control did not take it ({exc}).")


_PASSWORD = (
    "That is a password field: Rinari never types passwords. Ask the owner to type it "
    "and go on after."
)


# An app busy dispatching input refuses UI Automation for a moment
# (RPC_E_CANTCALLOUT_ININPUTSYNCCALL): ask again a few times before giving up.
_FOCUS_TRIES = 5
_FOCUS_WAIT_S = 0.1


def focused_info(client) -> dict[str, Any]:
    """What has the keyboard focus, read through a UI Automation client.

    {role, name, password} when it could tell; {} when nothing has the focus;
    {"unknown": True} when the app would not say whether it is a password field,
    so a caller about to type can refuse instead of guessing.
    """
    for attempt in range(_FOCUS_TRIES):
        if attempt:
            time.sleep(_FOCUS_WAIT_S)
        try:
            element = client.GetFocusedElement()
            if not element:
                return {}
            info: dict[str, Any] = {"password": bool(element.CurrentIsPassword)}
        except Exception:
            continue
        with _suppress():
            info["name"] = str(element.CurrentName or "")
        with _suppress():
            info["role"] = CONTROL_TYPES.get(int(element.CurrentControlType), "custom")
        return info
    return {"unknown": True}


def focused_control() -> dict[str, Any]:
    """The control with the keyboard focus now (see focused_info)."""
    return _the_worker().run(lambda client, _module: focused_info(client), 10)


__all__ = ["CONTROL_TYPES", "Found", "act", "focused_control", "focused_info", "window_controls"]
