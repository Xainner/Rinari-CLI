"""Windows: captures, the real mouse and keyboard, the clipboard (level 3 of the hands).

User-mode calls only: no hooks, no injection into other processes, no
drivers. From the September lab (`feat/computer-use`, idea-orbe.md §4.3):

- input (SendInput) goes to the window in front, not to one in particular:
  before every character the window in front is checked, and typing stops
  if it changed;
- coordinates are the screen's physical pixels, on every monitor, and the
  mouse is placed over the whole virtual desktop, not the main screen alone;
- text is typed as Unicode characters, so it does not depend on the
  keyboard's layout or language.
"""

from __future__ import annotations

import ctypes
import io
import time
from ctypes import wintypes

from rinari.desktop.backend import DesktopError, ScreenRect

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
WHEEL_DELTA = 120
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
GA_ROOT = 2
PW_RENDERFULLCONTENT = 0x00000002
DWMWA_EXTENDED_FRAME_BOUNDS = 9
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
BUTTONS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}
VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "enter": 0x0D, "tab": 0x09,
    "esc": 0x1B, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "space": 0x20, "menu": 0x5D, "printscreen": 0x2C,
    **{f"f{n}": 0x6F + n for n in range(1, 25)},
}  # fmt: skip
# Navigation keys are «extended»: without the flag they read as the numeric pad.
EXTENDED = frozenset(
    {"delete", "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
     "win", "menu", "printscreen"}
)  # fmt: skip


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]  # noqa: RUF012


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = (wintypes.POINT,)
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetLastInputInfo.argtypes = (ctypes.POINTER(LASTINPUTINFO),)
user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
kernel32.GetTickCount.restype = wintypes.DWORD
user32.GetWindowDC.argtypes = (wintypes.HWND,)
user32.GetWindowDC.restype = wintypes.HDC
user32.GetDC.argtypes = (wintypes.HWND,)
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
user32.PrintWindow.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
user32.PrintWindow.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.IsWindow.argtypes = (wintypes.HWND,)
gdi32.CreateCompatibleDC.argtypes = (wintypes.HDC,)
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
gdi32.DeleteDC.argtypes = (wintypes.HDC,)
gdi32.GetDIBits.argtypes = (
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.UINT,
)
user32.OpenClipboard.argtypes = (wintypes.HWND,)
user32.OpenClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = (wintypes.UINT,)
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
user32.SetClipboardData.restype = wintypes.HANDLE
kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
dwmapi.DwmGetWindowAttribute.argtypes = (
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
)


def _send(*events: INPUT) -> None:
    batch = (INPUT * len(events))(*events)
    sent = user32.SendInput(len(events), batch, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise DesktopError(
            "failed",
            "Windows did not take the input (an app running as administrator, the lock "
            "screen or a security prompt blocks it).",
        )


def _mouse(flags: int, x: int = 0, y: int = 0, data: int = 0) -> INPUT:
    return INPUT(
        type=INPUT_MOUSE,
        u=_INPUT_UNION(
            mi=MOUSEINPUT(
                dx=x, dy=y, mouseData=ctypes.c_ulong(data & 0xFFFFFFFF).value, dwFlags=flags
            )
        ),
    )


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    return INPUT(
        type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))
    )


def root(hwnd) -> int:
    if not hwnd:
        return 0
    return int(user32.GetAncestor(hwnd, GA_ROOT) or hwnd)


def foreground() -> int:
    return root(user32.GetForegroundWindow())


GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
GW_HWNDNEXT = 2
DWMWA_CLOAKED = 14
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = (wintypes.HWND,)


def _click_through(hwnd: int) -> bool:
    """A window the mouse passes through (an overlay: Rinari's own frame while
    she uses the PC): it never covers a point."""
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    both = WS_EX_TRANSPARENT | WS_EX_LAYERED
    return style & both == both


def _cloaked(hwnd: int) -> bool:
    value = wintypes.DWORD()
    result = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
    )
    return result == 0 and value.value != 0


def window_at(x: int, y: int) -> int:
    """The top-level window a click at x,y would reach."""
    hwnd = root(user32.WindowFromPoint(wintypes.POINT(x, y)))
    # Windows already lets clicks through such overlays; this only makes sure
    # one never counts as covering the point.
    while hwnd and _click_through(hwnd):
        below = user32.GetWindow(hwnd, GW_HWNDNEXT)
        hwnd = 0
        while below:
            rect = wintypes.RECT()
            if (
                user32.IsWindowVisible(below)
                and not _cloaked(below)
                and user32.GetWindowRect(below, ctypes.byref(rect))
                and rect.left <= x < rect.right
                and rect.top <= y < rect.bottom
            ):
                hwnd = int(below)
                break
            below = user32.GetWindow(below, GW_HWNDNEXT)
    return hwnd


def owner_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def window_rect(hwnd: int) -> ScreenRect:
    """The visible frame (DWM's extended bounds), without the invisible resize borders."""
    if not user32.IsWindow(hwnd):
        raise DesktopError("not_found", "That window is gone; list the windows again.")
    rect = wintypes.RECT()
    if (
        dwmapi.DwmGetWindowAttribute(
            hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
        )
        != 0
    ):
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return ScreenRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def _outer_rect(hwnd: int) -> ScreenRect:
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return ScreenRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def virtual_screen() -> ScreenRect:
    return ScreenRect(
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def _to_absolute(x: int, y: int) -> tuple[int, int]:
    screen = virtual_screen()
    ax = round((x - screen.x) * 65535 / max(1, screen.width - 1))
    ay = round((y - screen.y) * 65535 / max(1, screen.height - 1))
    return ax, ay


def move(x: int, y: int) -> None:
    ax, ay = _to_absolute(x, y)
    _send(_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay))


def click(x: int, y: int, button: str = "left", count: int = 1) -> None:
    down, up = BUTTONS[button]
    move(x, y)
    time.sleep(0.03)
    for index in range(max(1, count)):
        _send(_mouse(down))
        try:
            _send(_mouse(up))
        except DesktopError:
            # A press is never left held: one more try at the release.
            _send(_mouse(up))
            raise
        if index + 1 < count:
            time.sleep(0.05)


def wheel(x: int, y: int, direction: str, amount: int) -> None:
    move(x, y)
    time.sleep(0.03)
    horizontal = direction in ("left", "right")
    sign = 1 if direction in ("up", "right") else -1
    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    for _ in range(max(1, amount)):
        _send(_mouse(flag, data=sign * WHEEL_DELTA))
        time.sleep(0.02)


def drag(start: tuple[int, int], end: tuple[int, int], steps: int = 12) -> None:
    move(*start)
    time.sleep(0.05)
    _send(_mouse(MOUSEEVENTF_LEFTDOWN))
    try:
        for step in range(1, steps + 1):
            x = round(start[0] + (end[0] - start[0]) * step / steps)
            y = round(start[1] + (end[1] - start[1]) * step / steps)
            move(x, y)
            time.sleep(0.02)
    finally:
        _send(_mouse(MOUSEEVENTF_LEFTUP))


def _press_vk(vk: int, extended: bool, up: bool) -> INPUT:
    flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | (KEYEVENTF_KEYUP if up else 0)
    return _key(vk=vk, flags=flags)


def _vk_for(name: str) -> tuple[int, bool]:
    if name in VK:
        return VK[name], name in EXTENDED
    if len(name) == 1:
        if name.isalpha() and name.isascii():
            return ord(name.upper()), False
        if name.isdigit():
            return ord(name), False
        scan = user32.VkKeyScanW(ord(name))
        if scan != -1 and scan & 0xFF != 0xFF:
            return scan & 0xFF, False
    raise DesktopError("invalid", f"Windows has no key for «{name}» on this keyboard.")


def press(keys: list[str], times: int = 1) -> None:
    """Modifiers down, the key, then everything up in reverse order."""
    codes = [_vk_for(name) for name in keys]
    for _ in range(max(1, times)):
        events = [_press_vk(vk, ext, False) for vk, ext in codes]
        events += [_press_vk(vk, ext, True) for vk, ext in reversed(codes)]
        _send(*events)
        time.sleep(0.03)


def type_text(text: str, still_ok=None) -> int:
    """Unicode characters, one by one; new lines and tabs as their keys."""
    typed = 0
    for char in text:
        if still_ok is not None and not still_ok():
            return typed
        if char == "\r":
            typed += 1
            continue
        if char == "\n":
            _send(_press_vk(VK["enter"], False, False), _press_vk(VK["enter"], False, True))
        elif char == "\t":
            _send(_press_vk(VK["tab"], False, False), _press_vk(VK["tab"], False, True))
        else:
            data = char.encode("utf-16-le")
            units = [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]
            events = [_key(scan=u, flags=KEYEVENTF_UNICODE) for u in units]
            events += [_key(scan=u, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP) for u in units]
            _send(*events)
        typed += 1
        time.sleep(0.004)
    return typed


def last_input() -> int | None:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    return int(info.dwTime)


def idle_ms() -> int | None:
    """How long no one has touched the mouse or the keyboard."""
    mark = last_input()
    if mark is None:
        return None
    return (int(kernel32.GetTickCount()) - mark) & 0xFFFFFFFF


def cursor() -> tuple[int, int] | None:
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        return None
    return (int(point.x), int(point.y))


def _bitmap_png(hdc, bitmap, width: int, height: int) -> bytes:
    from PIL import Image

    header = BITMAPINFOHEADER()
    header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    header.biWidth = width
    header.biHeight = -height  # top-down rows
    header.biPlanes = 1
    header.biBitCount = 32
    buffer = ctypes.create_string_buffer(width * height * 4)
    # BITMAPINFO is the header followed by a color table nobody needs at 32 bits.
    info = ctypes.create_string_buffer(ctypes.sizeof(BITMAPINFOHEADER) + 16)
    ctypes.memmove(info, ctypes.byref(header), ctypes.sizeof(BITMAPINFOHEADER))
    if not gdi32.GetDIBits(hdc, bitmap, 0, height, buffer, info, 0):
        raise DesktopError("failed", "Windows did not hand over the capture.")
    image = Image.frombuffer("RGB", (width, height), buffer, "raw", "BGRX", 0, 1)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _uniform(png: bytes) -> bool:
    from PIL import Image

    with Image.open(io.BytesIO(png)) as image:
        extrema = image.convert("L").getextrema()
    return extrema[0] == extrema[1]


def capture_window(hwnd: int) -> bytes:
    """The window alone, as it draws itself, even behind other windows or off screen."""
    outer = _outer_rect(hwnd)
    visible = window_rect(hwnd)
    if outer.width <= 0 or outer.height <= 0:
        raise DesktopError("failed", "That window has no area to capture (minimized?).")
    screen_dc = user32.GetDC(None)
    memory = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, outer.width, outer.height)
    previous = gdi32.SelectObject(memory, bitmap)
    try:
        if not user32.PrintWindow(hwnd, memory, PW_RENDERFULLCONTENT):
            raise DesktopError("failed", "Windows could not capture that window.")
        png = _bitmap_png(memory, bitmap, outer.width, outer.height)
    finally:
        gdi32.SelectObject(memory, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen_dc)
    left = visible.x - outer.x
    top = visible.y - outer.y
    if (left, top, visible.width, visible.height) == (0, 0, outer.width, outer.height):
        return png
    from PIL import Image

    with Image.open(io.BytesIO(png)) as image:
        cropped = image.crop((left, top, left + visible.width, top + visible.height))
        out = io.BytesIO()
        cropped.save(out, format="PNG")
    return out.getvalue()


def capture_area(area: ScreenRect) -> bytes:
    """What the screens show in that area, as the owner sees it."""
    from PIL import ImageGrab

    image = ImageGrab.grab(
        bbox=(area.x, area.y, area.x + area.width, area.y + area.height), all_screens=True
    )
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def capture(area: ScreenRect, window_id: int | None, on_screen: bool) -> bytes:
    """A window by itself when it draws for PrintWindow; the screen area otherwise.

    Apps drawn by the graphics card can come back black from PrintWindow:
    then, if the window is on screen, its area is taken as the owner sees it.
    """
    if window_id is not None:
        try:
            png = capture_window(window_id)
            if not _uniform(png) or not on_screen:
                return png
        except DesktopError:
            if not on_screen:
                raise
    return capture_area(area)


def clipboard_read() -> str:
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise DesktopError("failed", "Another app is holding the clipboard; try again.")
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        locked = kernel32.GlobalLock(handle)
        if not locked:
            return ""
        try:
            return str(ctypes.wstring_at(locked))
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


HWND_MESSAGE = -3
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
)  # fmt: skip
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = (wintypes.HWND,)


def clipboard_write(text: str) -> None:
    """Text on the clipboard. Opened with an owner of its own (a message-only
    window): with none, Windows empties the clipboard and then refuses the data."""
    data = text.encode("utf-16-le") + b"\x00\x00"
    owner = user32.CreateWindowExW(
        0,
        "STATIC",
        "rinari-clipboard",
        0,
        0,
        0,
        0,
        0,
        wintypes.HWND(HWND_MESSAGE),
        None,
        None,
        None,
    )
    try:
        _clipboard_write(owner, data)
    finally:
        if owner:
            user32.DestroyWindow(owner)


def _clipboard_write(owner, data: bytes) -> None:
    for _ in range(10):
        if user32.OpenClipboard(owner):
            break
        time.sleep(0.05)
    else:
        raise DesktopError("failed", "Another app is holding the clipboard; try again.")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise DesktopError("failed", "Windows did not give memory for the clipboard.")
        locked = kernel32.GlobalLock(handle)
        try:
            ctypes.memmove(locked, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise DesktopError("failed", "Windows did not take the text on the clipboard.")
    finally:
        user32.CloseClipboard()


__all__ = [
    "capture",
    "click",
    "clipboard_read",
    "clipboard_write",
    "cursor",
    "drag",
    "foreground",
    "idle_ms",
    "last_input",
    "owner_pid",
    "press",
    "type_text",
    "virtual_screen",
    "wheel",
    "window_at",
    "window_rect",
]
