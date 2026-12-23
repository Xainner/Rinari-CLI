"""Windows desktop: Start menu apps, the shell's default handlers, media keys and windows.

User-mode calls only: no elevation, hooks or injection into other processes.

Lessons from the September lab (ADR 0001 on `feat/computer-use`) that apply:
Windows 11 does not hand the foreground to a background process. `focus`
asks the documented way first; if that is refused it presses Alt the way the
documentation allows («the system enables SetForegroundWindow if the user
presses the ALT key»), with an unassigned key in between so no menu opens,
and says honestly when the window still did not come to the front.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import os
import subprocess
import threading
import time
import winreg
from ctypes import wintypes
from pathlib import Path

from rinari.desktop.backend import (
    AppEntry,
    DesktopBackend,
    DesktopError,
    MediaSession,
    ScreenRect,
    WindowInfo,
    refuse_interpreter,
)
from rinari.shared.programs import find_program, own_program

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
VK_MENU = 0x12
VK_UNASSIGNED = 0x07
MEDIA_VK = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "previous": 0xB1,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
    "mute": 0xAD,
}
GWL_EXSTYLE = -20
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
MONITOR_DEFAULTTONEAREST = 2
# SHQueryUserNotificationState: a Direct3D game in exclusive full screen, a slideshow.
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
# The desktop and the taskbar are the foreground when the owner clicks them: they fill nothing.
SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GW_OWNER = 4
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WM_CLOSE = 0x0010
SHOW = {"minimize": 6, "maximize": 3, "restore": 9}
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
APPS_TTL_S = 300.0
# Windows' own apps that live in System32 and that the Start menu may list
# under a localized name only («Bloc de notas»): opened by their file name.
SYSTEM_APPS = frozenset({"notepad", "calc", "mspaint", "explorer", "taskmgr", "control", "write"})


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
    # The mouse member makes the union as large as the system expects.
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]  # noqa: RUF012


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.IsZoomed.argtypes = (wintypes.HWND,)
user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PostMessageW.restype = wintypes.BOOL
_get_long = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
_get_long.argtypes = (wintypes.HWND, ctypes.c_int)
_get_long.restype = ctypes.c_ssize_t
dwmapi.DwmGetWindowAttribute.argtypes = (
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
)
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
user32.MonitorFromWindow.restype = wintypes.HMONITOR


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(MONITORINFO))

_apps_lock = threading.Lock()
_apps_cache: tuple[float, list[AppEntry]] | None = None


def _send_keys(events: list[tuple[int, bool, bool]]) -> None:
    """Press keys in order: (virtual key, key up, extended)."""
    batch = (INPUT * len(events))()
    for i, (vk, up, extended) in enumerate(events):
        flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | (KEYEVENTF_KEYUP if up else 0)
        batch[i].type = INPUT_KEYBOARD
        batch[i].u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
    sent = user32.SendInput(len(events), batch, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise DesktopError(
            "failed",
            "Windows did not take the key presses (an app running as administrator, or the "
            "lock screen, blocks them).",
        )


def _start_apps() -> list[AppEntry]:
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    try:
        done = subprocess.run(
            [own_program("powershell"), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        rows = json.loads(done.stdout.decode("utf-8", "replace").strip() or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if isinstance(rows, dict):
        rows = [rows]
    found = []
    for row in rows if isinstance(rows, list) else []:
        name = str((row or {}).get("Name") or "").strip()
        app_id = str((row or {}).get("AppID") or "").strip()
        if name and app_id:
            found.append(AppEntry(name=name, app_id=app_id))
    return found


def _powershell(script: str, env: dict[str, str] | None = None, timeout: float = 30) -> str:
    """Run a Windows PowerShell script with no window; its standard output, or raise."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    done = subprocess.run(
        [own_program("powershell"), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(_error_text(done.stderr.decode("utf-8", "replace"))[:300])
    return done.stdout.decode("utf-8", "replace").strip()


def _error_text(stderr: str) -> str:
    """PowerShell's error, readable: with -EncodedCommand it comes as CLIXML."""
    text = stderr.strip()
    if not text.startswith("#< CLIXML"):
        return text
    import html
    import re

    parts = re.findall(r'<S S="Error">(.*?)</S>', text, flags=re.S)
    joined = "".join(parts).replace("_x000D_", "").replace("_x000A_", " ")
    return " ".join(html.unescape(joined).split())


# The Start menu's shortcut called like the app, and the program it starts.
_SHORTCUT_SCRIPT = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$name=$env:RINARI_APP_NAME;$shell=New-Object -ComObject WScript.Shell;"
    "$roots=@([Environment]::GetFolderPath('CommonPrograms'),[Environment]::GetFolderPath('Programs'));"
    "Get-ChildItem -Path $roots -Filter *.lnk -Recurse -ErrorAction SilentlyContinue|"
    "Where-Object{$_.BaseName -eq $name}|"
    "ForEach-Object{$shell.CreateShortcut($_.FullName).TargetPath}|"
    "Where-Object{$_ -like '*.exe'}|Select-Object -First 1"
)

# Windows' media controls (the panel by the volume flyout): who plays what,
# and play or pause one of them. PowerShell 5.1 reads WinRT; Python alone
# cannot without a package.
_MEDIA_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Wait-Op($op, [Type]$type) {
  $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
  if (-not $task.Wait(5000)) { throw 'The media controls did not answer.' }
  $task.Result
}
# PowerShell names are case-insensitive: the types get names of their own.
$ns = 'Windows.Media.Control.GlobalSystemMediaTransportControlsSession'
$winrt = ', Windows.Media.Control, ContentType=WindowsRuntime'
$managerType = [type]($ns + 'Manager' + $winrt)
$propsType = [type]($ns + 'MediaProperties' + $winrt)
$manager = Wait-Op ($managerType::RequestAsync()) $managerType
function Read-Sessions {
  $current = $manager.GetCurrentSession()
  $currentId = if ($current) { $current.SourceAppUserModelId } else { '' }
  foreach ($session in $manager.GetSessions()) {
    $title = ''; $artist = ''
    try {
      $props = Wait-Op ($session.TryGetMediaPropertiesAsync()) $propsType
      $title = [string]$props.Title; $artist = [string]$props.Artist
    } catch {}
    [pscustomobject]@{
      app_id = [string]$session.SourceAppUserModelId
      title = $title
      artist = $artist
      status = $session.GetPlaybackInfo().PlaybackStatus.ToString().ToLowerInvariant()
      current = ($session.SourceAppUserModelId -eq $currentId)
    }
  }
}
$done = $null
if ($env:RINARI_MEDIA_ACTION -in @('play', 'pause')) {
  $target = $manager.GetSessions() |
    Where-Object { $_.SourceAppUserModelId -eq $env:RINARI_MEDIA_APP } |
    Select-Object -First 1
  if (-not $target) { throw 'That app no longer shows media controls.' }
  $op = if ($env:RINARI_MEDIA_ACTION -eq 'play') { $target.TryPlayAsync() }
    else { $target.TryPauseAsync() }
  $done = [bool](Wait-Op $op ([bool]))
  Start-Sleep -Milliseconds 600
}
ConvertTo-Json -Compress -Depth 4 @{ sessions = @(Read-Sessions); done = $done }
"""


def _friendly(app_id: str, apps: list[AppEntry]) -> str:
    """A media session's app by the Start menu's name, else from its id."""
    for app in apps:
        if app.app_id.lower() == app_id.lower():
            return app.name
    name = app_id.rsplit("!", 1)[-1]
    name = name[:-4] if name.lower().endswith(".exe") else name
    if "." in name and " " not in name:
        name = name.rsplit(".", 1)[-1]
    return name or app_id


def _parse_sessions(text: str, apps: list[AppEntry]) -> tuple[list[MediaSession], bool | None]:
    try:
        payload = json.loads(text or "{}")
    except ValueError as exc:
        raise DesktopError(
            "failed", "Windows' media controls answered something unreadable."
        ) from exc
    rows = payload.get("sessions") if isinstance(payload, dict) else None
    if isinstance(rows, dict):
        rows = [rows]
    found = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("app_id"):
            continue
        app_id = str(row["app_id"])
        found.append(
            MediaSession(
                app_id=app_id,
                app=_friendly(app_id, apps),
                title=str(row.get("title") or ""),
                artist=str(row.get("artist") or ""),
                status=str(row.get("status") or "unknown"),
                current=bool(row.get("current")),
            )
        )
    done = payload.get("done") if isinstance(payload, dict) else None
    return found, done if isinstance(done, bool) else None


def _app_paths(name: str) -> str | None:
    """A program registered in App Paths (chrome.exe, excel.exe...)."""
    exe = name if name.lower().endswith(".exe") else name + ".exe"
    key = r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        with contextlib.suppress(OSError), winreg.OpenKey(hive, key) as handle:
            value, _ = winreg.QueryValueEx(handle, None)
            path = str(value).strip().strip('"')
            if path and Path(path).is_file():
                return path
    return None


def _shortcut_target(name: str) -> str | None:
    try:
        found = _powershell(_SHORTCUT_SCRIPT, {"RINARI_APP_NAME": name}, timeout=20)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None
    path = found.splitlines()[0].strip().strip('"') if found else ""
    return path if path and Path(path).is_file() else None


def _program_for(app: AppEntry | None, name: str) -> str | None:
    """The program file behind an app the owner named: App Paths, then its Start menu
    shortcut, then App Paths by one of its words («Google Chrome» → chrome.exe)."""
    names = list(dict.fromkeys(n.strip() for n in (name, app.name if app else "") if n.strip()))
    for candidate in names:
        if not any(ch in candidate for ch in '\\/:*?"<>|'):
            found = _app_paths(candidate)
            if found:
                return found
    if app is not None:
        found = _shortcut_target(app.name)
        if found:
            return found
        if app.app_id.lower().endswith(".exe") and Path(app.app_id).is_file():
            return app.app_id
    for candidate in names:
        for word in sorted(set(candidate.replace("-", " ").split()), key=len, reverse=True):
            if len(word) >= 3 and word.isalnum():
                found = _app_paths(word)
                if found:
                    return found
    return None


def _process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value).stem
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _app_name(hwnd: int, pid: int) -> str:
    """The app behind a window. Store apps live inside ApplicationFrameHost:
    their own process owns the inner core window."""
    name = _process_name(pid)
    if name.lower() != "applicationframehost":
        return name
    inner: list[str] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def child(found, _param):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(found, ctypes.byref(owner))
        if owner.value and owner.value != pid:
            inner.append(_process_name(owner.value))
            return False
        return True

    user32.EnumChildWindows(hwnd, child, 0)
    return next((value for value in inner if value), name)


def _title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value.strip()


def _cloaked(hwnd: int) -> bool:
    value = ctypes.c_int(0)
    result = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
    )
    return result == 0 and value.value != 0


def _is_app_window(hwnd: int) -> bool:
    if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, GW_OWNER):
        return False
    style = _get_long(hwnd, GWL_EXSTYLE)
    if style & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE):
        return False
    return not _cloaked(hwnd)


@contextlib.contextmanager
def _physical_pixels():
    """Read rectangles in physical pixels on every monitor, then restore the thread.

    Without it a process that never declared DPI awareness gets coordinates
    scaled to 96 DPI, and a monitor at 150 % reports the wrong size.
    """
    setter = getattr(user32, "SetThreadDpiAwarenessContext", None)
    previous = None
    if setter is not None:
        setter.argtypes = (ctypes.c_void_p,)
        setter.restype = ctypes.c_void_p
        previous = setter(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    try:
        yield
    finally:
        if setter is not None and previous:
            setter(ctypes.c_void_p(previous))


def _class_name(hwnd) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _notification_state() -> int:
    try:
        shell32 = ctypes.WinDLL("shell32")
        state = ctypes.c_int(0)
        if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return state.value
    except (OSError, AttributeError):
        pass
    return 0


def _overlap(a: ScreenRect, b: ScreenRect) -> bool:
    return (
        a.x < b.x + b.width
        and a.x + a.width > b.x
        and a.y < b.y + b.height
        and a.y + a.height > b.y
    )


class WindowsDesktop(DesktopBackend):
    platform = "windows"

    def apps(self) -> list[AppEntry]:
        global _apps_cache
        with _apps_lock:
            if _apps_cache is not None and time.monotonic() - _apps_cache[0] < APPS_TTL_S:
                return list(_apps_cache[1])
            found = _start_apps()
            if found:
                _apps_cache = (time.monotonic(), found)
            return list(found)

    def launch_app(self, app: AppEntry) -> None:
        try:
            os.startfile("shell:AppsFolder\\" + app.app_id)  # type: ignore[attr-defined]
        except OSError as exc:
            raise DesktopError(
                "failed", f"Windows could not start {app.name}: {exc.strerror}"
            ) from exc

    def launch_name(self, name: str) -> bool:
        plain = name.strip()
        if not plain or any(ch in plain for ch in '\\/:*?"<>|'):
            return False
        target = _app_paths(plain)
        if target is None and plain.lower().removesuffix(".exe") in SYSTEM_APPS:
            found = find_program(plain.lower().removesuffix(".exe"))
            windir = os.environ.get("SYSTEMROOT", r"C:\Windows").lower()
            if found and found.lower().startswith(windir):
                target = found
        if target is None:
            return False
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except OSError as exc:
            raise DesktopError(
                "failed", f"Windows could not start {plain}: {exc.strerror}"
            ) from exc
        return True

    def open_uri(self, uri: str) -> None:
        try:
            os.startfile(uri)  # type: ignore[attr-defined]
        except OSError as exc:
            raise DesktopError(
                "failed", f"No app on this PC opens that link ({exc.strerror})."
            ) from exc

    def open_path(self, path: str) -> None:
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError as exc:
            raise DesktopError("failed", f"Windows could not open it: {exc.strerror}") from exc

    def open_with(self, app: AppEntry | None, name: str, target: str) -> str:
        label = app.name if app else name
        program = _program_for(app, name)
        if program is None:
            raise DesktopError(
                "not_found",
                f"Could not find the program behind «{label}» to hand it this (a Store app "
                "takes no file or page). Open it without app (its default app) or name another "
                "app.",
            )
        refuse_interpreter(program)
        try:
            subprocess.Popen(
                [program, target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
        except OSError as exc:
            raise DesktopError(
                "failed", f"Windows could not start {label}: {exc.strerror}"
            ) from exc
        return label

    def media_sessions(self) -> list[MediaSession]:
        sessions, _ = self._media({"RINARI_MEDIA_ACTION": "status"})
        return sessions

    def media_control(self, session: MediaSession, action: str) -> list[MediaSession]:
        sessions, done = self._media(
            {"RINARI_MEDIA_ACTION": action, "RINARI_MEDIA_APP": session.app_id}
        )
        if done is False:
            raise DesktopError(
                "failed", f"{session.app} did not take {action} (it may not allow it now)."
            )
        return sessions

    def _media(self, env: dict[str, str]) -> tuple[list[MediaSession], bool | None]:
        try:
            text = _powershell(_MEDIA_SCRIPT, env, timeout=20)
        except subprocess.TimeoutExpired as exc:
            raise DesktopError("failed", "Windows' media controls did not answer in time.") from exc
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            message = str(exc)
            if "no longer shows" in message:
                raise DesktopError("not_found", "That app no longer shows media controls.") from exc
            raise DesktopError(
                "unsupported", f"This Windows did not say what is playing ({message[:160]})."
            ) from exc
        return _parse_sessions(text, self.apps())

    def media_key(self, action: str, times: int = 1) -> None:
        vk = MEDIA_VK[action]
        events: list[tuple[int, bool, bool]] = []
        for _ in range(max(1, times)):
            events += [(vk, False, True), (vk, True, True)]
        _send_keys(events)

    def windows(self) -> list[WindowInfo]:
        found: list[WindowInfo] = []
        foreground = user32.GetForegroundWindow() or 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(hwnd, _param):
            try:
                if _is_app_window(hwnd):
                    title = _title(hwnd)
                    if title:
                        pid = wintypes.DWORD()
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        found.append(
                            WindowInfo(
                                id=int(hwnd),
                                title=title,
                                app=_app_name(hwnd, pid.value),
                                minimized=bool(user32.IsIconic(hwnd)),
                                maximized=bool(user32.IsZoomed(hwnd)),
                                focused=int(hwnd) == int(foreground),
                                extra={"pid": int(pid.value)},
                            )
                        )
            except Exception:
                pass
            return True

        user32.EnumWindows(collect, 0)
        return found

    def window_action(self, window_id: int, action: str) -> bool:
        hwnd = wintypes.HWND(window_id)
        if not user32.IsWindow(hwnd):
            raise DesktopError("not_found", "That window is gone; list the windows again.")
        if action == "close":
            return bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        if action in SHOW:
            user32.ShowWindowAsync(hwnd, SHOW[action])
            return True
        return self._focus(hwnd, window_id)

    def fullscreen(self) -> ScreenRect | None:
        """The monitor of the foreground window when it fills it without a frame.

        A maximized window keeps its title bar and is not full screen, even
        with the taskbar hidden. A game in exclusive full screen or a
        slideshow is caught by the system's own notification state.
        """
        with _physical_pixels():
            hwnd = user32.GetForegroundWindow()
            if not hwnd or _class_name(hwnd) in SHELL_CLASSES:
                return None
            monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return None
            screen = info.rcMonitor
            rect = wintypes.RECT()
            fills = bool(user32.GetWindowRect(hwnd, ctypes.byref(rect))) and (
                rect.left <= screen.left
                and rect.top <= screen.top
                and rect.right >= screen.right
                and rect.bottom >= screen.bottom
            )
            framed = (_get_long(hwnd, GWL_STYLE) & WS_CAPTION) == WS_CAPTION
            borderless = fills and not framed and not user32.IsZoomed(hwnd)
            if borderless or _notification_state() in (
                QUNS_RUNNING_D3D_FULL_SCREEN,
                QUNS_PRESENTATION_MODE,
            ):
                return ScreenRect(
                    screen.left,
                    screen.top,
                    screen.right - screen.left,
                    screen.bottom - screen.top,
                )
        return None

    # -- level 3 (idea-orbe.md §4.3): captures, controls, mouse and keyboard --

    def window_info(self, window_id: int) -> WindowInfo:
        for row in self.windows():
            if row.id == window_id:
                return row
        hwnd = wintypes.HWND(window_id)
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            raise DesktopError("not_found", "No open window has that id; list the windows again.")
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return WindowInfo(
            id=window_id,
            title=_title(hwnd),
            app=_app_name(hwnd, pid.value),
            minimized=bool(user32.IsIconic(hwnd)),
            maximized=bool(user32.IsZoomed(hwnd)),
            focused=int(user32.GetForegroundWindow() or 0) == window_id,
            extra={"pid": int(pid.value)},
        )

    def window_rect(self, window_id: int) -> ScreenRect:
        from rinari.desktop import win_input

        with _physical_pixels():
            return win_input.window_rect(window_id)

    def screens(self) -> list[ScreenRect]:
        found: list[ScreenRect] = []
        monitor_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def collect(monitor, _hdc, _rect, _param):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                r = info.rcMonitor
                found.append(ScreenRect(r.left, r.top, r.right - r.left, r.bottom - r.top))
            return True

        with _physical_pixels():
            user32.EnumDisplayMonitors(None, None, monitor_proc(collect), 0)
        return found

    def capture(self, area: ScreenRect, window_id: int | None = None) -> bytes:
        from rinari.desktop import win_input

        with _physical_pixels():
            on_screen = any(_overlap(area, screen) for screen in self.screens())
            return win_input.capture(area, window_id, on_screen)

    def controls(
        self, window_id: int, area: ScreenRect, on_screen: bool, limit: int
    ) -> tuple[list, int]:
        from rinari.desktop import uia

        return uia.window_controls(
            window_id, (area.x, area.y, area.width, area.height), on_screen, limit
        )

    def control_action(
        self, handle, action: str, value: str = "", direction: str = "", amount: int = 1
    ) -> dict:
        from rinari.desktop import uia

        return uia.act(handle, action, value, direction, amount)

    def focused_control(self) -> dict:
        from rinari.desktop import uia

        try:
            return uia.focused_control()
        except DesktopError:
            return {"unknown": True}

    def foreground(self) -> int | None:
        from rinari.desktop import win_input

        return win_input.foreground() or None

    def window_at(self, x: int, y: int) -> int | None:
        from rinari.desktop import win_input

        with _physical_pixels():
            return win_input.window_at(x, y) or None

    def owner_pid(self, window_id: int) -> int | None:
        from rinari.desktop import win_input

        return win_input.owner_pid(window_id) or None

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> None:
        from rinari.desktop import win_input

        with _physical_pixels():
            win_input.click(x, y, button, count)

    def wheel(self, x: int, y: int, direction: str, amount: int) -> None:
        from rinari.desktop import win_input

        with _physical_pixels():
            win_input.wheel(x, y, direction, amount)

    def drag(self, start: tuple[int, int], end: tuple[int, int]) -> None:
        from rinari.desktop import win_input

        with _physical_pixels():
            win_input.drag(start, end)

    def type_text(self, text: str, still_ok=None) -> int:
        from rinari.desktop import win_input

        return win_input.type_text(text, still_ok)

    def press(self, keys: list[str], times: int = 1) -> None:
        from rinari.desktop import win_input

        win_input.press(keys, times)

    def last_input(self) -> int | None:
        from rinari.desktop import win_input

        return win_input.last_input()

    def idle_ms(self) -> int | None:
        from rinari.desktop import win_input

        return win_input.idle_ms()

    def cursor(self) -> tuple[int, int] | None:
        from rinari.desktop import win_input

        return win_input.cursor()

    def clipboard_read(self) -> str:
        from rinari.desktop import win_input

        return win_input.clipboard_read()

    def clipboard_write(self, text: str) -> None:
        from rinari.desktop import win_input

        win_input.clipboard_write(text)

    def _focus(self, hwnd, window_id: int) -> bool:
        if user32.IsIconic(hwnd):
            user32.ShowWindowAsync(hwnd, SHOW["restore"])
            time.sleep(0.15)
        for attempt in range(2):
            if attempt:
                # Alt down, an unassigned key (so no menu opens), Alt up.
                _send_keys(
                    [
                        (VK_MENU, False, False),
                        (VK_UNASSIGNED, False, False),
                        (VK_UNASSIGNED, True, False),
                        (VK_MENU, True, False),
                    ]
                )
            user32.SetForegroundWindow(hwnd)
            for _ in range(10):
                if int(user32.GetForegroundWindow() or 0) == window_id:
                    return True
                time.sleep(0.03)
        return False


__all__ = ["WindowsDesktop"]
