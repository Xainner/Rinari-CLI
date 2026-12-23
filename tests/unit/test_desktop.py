"""The owner's desktop, level 1 of Rinari's hands (plan 0.4.6 §8, idea-orbe.md §4.1).

Open an app, a page or a file; media keys; windows. A fake backend stands for
the system: what matters here is what Rinari asks of it, the owner's switch,
the policy and who gets the tools.
"""

from __future__ import annotations

import ctypes
import itertools
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.desktop import AppEntry, DesktopBackend, DesktopError, MediaSession, WindowInfo
from rinari.desktop.backend import ScreenRect, match_apps, normalize, refuse_interpreter
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope
from rinari.tools.definition import ToolErrorCode
from rinari.tools.native.desktop import DesktopHost, desktop_tools


class FakeDesktop(DesktopBackend):
    platform = "windows"
    # One look at the windows after opening: nothing here takes time to show.
    settle_s = 0.0

    def __init__(self, apps=(), windows=(), focus_ok=True, sessions=()) -> None:
        self._apps = list(apps)
        self._windows = list(windows)
        self.focus_ok = focus_ok
        self.calls: list[tuple] = []
        self.known_names: set[str] = set()
        self.sessions = list(sessions)
        # What opening makes appear: a window, or a new title on one.
        self.shows: WindowInfo | None = None
        self.programs: dict[str, str] = {}

    def _opened(self):
        if self.shows is not None:
            self._windows = [row for row in self._windows if row.id != self.shows.id]
            self._windows.append(self.shows)

    def open_with(self, app, name, target):
        program = self.programs.get(normalize(app.name if app else name))
        if program is None:
            raise DesktopError("not_found", f"Could not find the program behind «{name}».")
        refuse_interpreter(program)
        self.calls.append(("with", app.name if app else name, target))
        self._opened()
        return app.name if app else name

    def media_sessions(self):
        return list(self.sessions)

    def media_control(self, session, action):
        self.calls.append(("control", session.app_id, action))
        status = "playing" if action == "play" else "paused"
        self.sessions = [
            MediaSession(r.app_id, r.app, r.title, r.artist, status, r.current)
            if r.app_id == session.app_id
            else r
            for r in self.sessions
        ]
        return list(self.sessions)

    def apps(self):
        return list(self._apps)

    def launch_app(self, app):
        self.calls.append(("app", app.name))
        self._opened()

    def launch_name(self, name):
        if name.lower() in self.known_names:
            self.calls.append(("name", name))
            return True
        return False

    def open_uri(self, uri):
        self.calls.append(("uri", uri))
        self._opened()

    def open_path(self, path):
        self.calls.append(("path", path))

    def media_key(self, action, times=1):
        self.calls.append(("media", action, times))

    def windows(self):
        return list(self._windows)

    def window_action(self, window_id, action):
        self.calls.append(("window", window_id, action))
        return self.focus_ok if action == "focus" else True

    filled: ScreenRect | None = None

    def fullscreen(self):
        if isinstance(self.filled, Exception):
            raise self.filled
        return self.filled


APPS = [
    AppEntry("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"),
    AppEntry("Calculadora", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
    AppEntry("Bloc de notas", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"),
    AppEntry("Microsoft Edge", "MSEdge"),
    AppEntry("Microsoft Teams", "MSTeams"),
    AppEntry("Visual Studio Code", "Microsoft.VisualStudioCode"),
]
WINDOWS = [
    WindowInfo(101, "Correo nuevo - Outlook", "OUTLOOK", focused=True),
    WindowInfo(102, "Firestarter - YouTube - Google Chrome", "chrome"),
    WindowInfo(103, "Rinari Agent", "Rinari", minimized=True),
    WindowInfo(104, "Informe - Outlook", "OUTLOOK"),
]


def _tools(backend, loaded=False):
    return {tool.name: tool for tool in desktop_tools(DesktopHost(backend, loaded=loaded))}


def _run(tool, args, cwd: Path | None = None):
    return tool.handler(args, SimpleNamespace(cwd=cwd or Path.cwd()))


# -- finding the app the owner meant -----------------------------------------


def test_a_name_is_matched_without_case_or_accents():
    assert normalize("  Cálculadora!! ") == "calculadora"
    assert [a.name for a in match_apps("calculadora", APPS)] == ["Calculadora"]
    assert [a.name for a in match_apps("SPOTIFY", APPS)] == ["Spotify"]
    assert [a.name for a in match_apps("bloc", APPS)] == ["Bloc de notas"]
    assert [a.name for a in match_apps("code", APPS)] == ["Visual Studio Code"]
    assert match_apps("photoshop", APPS) == []


def test_a_name_that_fits_several_apps_returns_them():
    found = [a.name for a in match_apps("microsoft", APPS)]
    assert found == ["Microsoft Edge", "Microsoft Teams"]
    backend = FakeDesktop(apps=APPS)
    result = _run(_tools(backend)["desktop.open"], {"target": "microsoft"})
    assert not result.ok and result.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert result.error.details == {"choices": ["Microsoft Edge", "Microsoft Teams"]}
    assert backend.calls == []


# -- desktop.open ---------------------------------------------------------------


def test_it_opens_an_app_by_name():
    backend = FakeDesktop(apps=APPS)
    result = _run(_tools(backend)["desktop.open"], {"target": "spotify"})
    assert result.ok and result.data["opened"] == "Spotify" and result.data["kind"] == "app"
    assert backend.calls == [("app", "Spotify")]


def test_an_app_the_start_menu_does_not_list_is_left_to_the_system():
    backend = FakeDesktop(apps=APPS)
    backend.known_names = {"notepad"}
    assert _run(_tools(backend)["desktop.open"], {"target": "notepad"}).ok
    assert backend.calls == [("name", "notepad")]
    missing = _run(_tools(backend)["desktop.open"], {"target": "Photoshop"})
    assert not missing.ok and missing.error.code is ToolErrorCode.NOT_FOUND
    assert "kind: url" in missing.error.message


def test_a_page_opens_in_the_default_browser():
    backend = FakeDesktop()
    tools = _tools(backend)
    url = "https://www.youtube.com/watch?v=abc"
    opened = _run(tools["desktop.open"], {"target": url}).data
    assert (opened["opened"], opened["kind"]) == (url, "url")
    # A bare address with kind url becomes https.
    assert _run(tools["desktop.open"], {"target": "example.com/x", "kind": "url"}).ok
    # Other apps' links go to their app.
    assert _run(tools["desktop.open"], {"target": "spotify:track:123"}).ok
    assert backend.calls == [
        ("uri", url),
        ("uri", "https://example.com/x"),
        ("uri", "spotify:track:123"),
    ]


def test_script_links_are_never_opened():
    backend = FakeDesktop()
    result = _run(_tools(backend)["desktop.open"], {"target": "javascript:alert(1)"})
    assert not result.ok and result.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert backend.calls == []


def test_a_file_or_folder_opens_with_its_app(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "plan.md").write_text("x", encoding="utf-8")
    backend = FakeDesktop()
    tools = _tools(backend)
    file = _run(tools["desktop.open"], {"target": "docs/plan.md"}, cwd=tmp_path)
    folder = _run(tools["desktop.open"], {"target": str(tmp_path / "docs")})
    uri = _run(tools["desktop.open"], {"target": (tmp_path / "docs").as_uri()})
    assert (file.data["opened"], file.data["kind"]) == (str(tmp_path / "docs" / "plan.md"), "file")
    assert folder.data["kind"] == "folder" and uri.data["kind"] == "folder"
    missing = _run(tools["desktop.open"], {"target": "docs/nada.md"}, cwd=tmp_path)
    assert not missing.ok and missing.error.code is ToolErrorCode.NOT_FOUND


def test_what_opening_touches_is_what_policy_judges():
    tools = _tools(FakeDesktop())
    classify = tools["desktop.open"].classify_actions
    page = classify({"target": "https://example.com"})
    assert [a.capability for a in page] == ["network.outbound", "desktop.act"]
    program = classify({"target": r"C:\Users\x\Downloads\setup.exe"})
    assert [a.capability for a in program] == ["shell.exec", "desktop.act"]
    assert "setup.exe" in program[0].target
    assert [a.capability for a in classify({"target": "Spotify"})] == ["desktop.act"]
    assert [a.capability for a in classify({"target": "C:/docs/plan.pdf"})] == ["desktop.act"]


def test_it_says_which_window_appeared_or_that_none_did_yet():
    """The Firestarter chat (2026-12-14) said «Listo» from having asked: now the result
    says what the system shows."""
    backend = FakeDesktop(windows=WINDOWS)
    tools = _tools(backend)
    url = "https://www.youtube.com/watch?v=Mmw-PpWhKFg"
    # The page opens in Chrome's window: its title changes to the video's.
    backend.shows = WindowInfo(102, "K/DA - FIRESTARTER - YouTube - Google Chrome", "chrome")
    result = _run(tools["desktop.open"], {"target": url})
    assert result.data["window"] == {
        "title": "K/DA - FIRESTARTER - YouTube - Google Chrome",
        "app": "chrome",
    }
    assert "note" not in result.data
    # Nothing showed: it says so and how to look, instead of «opened».
    backend.shows = None
    quiet = _run(tools["desktop.open"], {"target": "https://example.com"})
    assert quiet.ok and quiet.data["window"] is None
    assert "desktop.windows" in quiet.data["note"]


def test_a_new_window_counts_and_the_focused_one_wins():
    backend = FakeDesktop(apps=APPS, windows=WINDOWS)
    backend.shows = WindowInfo(205, "Spotify Premium", "Spotify", focused=True)
    result = _run(_tools(backend)["desktop.open"], {"target": "spotify"})
    assert result.data["window"] == {"title": "Spotify Premium", "app": "Spotify"}


def test_a_system_that_cannot_list_windows_still_opens():
    class Blind(FakeDesktop):
        def windows(self):
            raise DesktopError("unsupported", "Listing windows is not available here.")

    result = _run(_tools(Blind())["desktop.open"], {"target": "https://example.com"})
    assert result.ok and "window" not in result.data


def test_it_opens_a_page_or_a_file_with_the_app_the_owner_names(tmp_path):
    apps = [*APPS, AppEntry("Google Chrome", "Chrome"), AppEntry("VLC media player", "VLC")]
    backend = FakeDesktop(apps=apps, windows=WINDOWS)
    backend.programs = {
        "google chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "vlc media player": r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    }
    tools = _tools(backend)
    url = "https://www.youtube.com/watch?v=Mmw-PpWhKFg"
    page = _run(tools["desktop.open"], {"target": url, "app": "chrome"})
    assert page.ok and page.data["app"] == "Google Chrome" and page.data["kind"] == "url"
    (tmp_path / "clip.mp4").write_bytes(b"x")
    clip = _run(tools["desktop.open"], {"target": "clip.mp4", "app": "VLC"}, cwd=tmp_path)
    assert clip.ok and clip.data["opened"] == str(tmp_path / "clip.mp4")
    assert backend.calls == [
        ("with", "Google Chrome", url),
        ("with", "VLC media player", str(tmp_path / "clip.mp4")),
    ]


def test_opening_with_an_app_says_what_it_cannot_do(tmp_path):
    apps = [*APPS, AppEntry("Terminal", "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App")]
    backend = FakeDesktop(apps=apps)
    backend.programs = {"terminal": r"C:\Program Files\WindowsApps\wt.exe"}
    tools = _tools(backend)
    (tmp_path / "notas.txt").write_text("x", encoding="utf-8")
    # A program that runs what it is handed is a command, not «open with».
    runs = _run(tools["desktop.open"], {"target": str(tmp_path / "notas.txt"), "app": "terminal"})
    assert not runs.ok and "shell.exec" in runs.error.message
    # An app with no program to hand it to (a Store app) says so.
    store = _run(tools["desktop.open"], {"target": "https://example.com", "app": "Spotify"})
    assert not store.ok and store.error.code is ToolErrorCode.NOT_FOUND
    # app is for a page, a file or a folder; an app's name goes in target.
    wrong = _run(tools["desktop.open"], {"target": "Spotify", "kind": "app", "app": "Spotify"})
    assert not wrong.ok and "target" in wrong.error.message
    # The link and the path are checked as without app.
    script = _run(tools["desktop.open"], {"target": "javascript:alert(1)", "app": "Spotify"})
    assert not script.ok and script.error.code is ToolErrorCode.INVALID_ARGUMENT
    gone = _run(tools["desktop.open"], {"target": str(tmp_path / "nada.txt"), "app": "Spotify"})
    assert not gone.ok and gone.error.code is ToolErrorCode.NOT_FOUND
    assert backend.calls == []
    # Several apps fit: it asks which, as for opening an app.
    vague = _run(tools["desktop.open"], {"target": "https://example.com", "app": "microsoft"})
    assert vague.error.details == {"choices": ["Microsoft Edge", "Microsoft Teams"]}


def test_programs_that_run_what_they_are_handed_are_refused():
    for program in (r"C:\Windows\System32\cmd.exe", "powershell", "/usr/bin/python3.12", "wt"):
        with pytest.raises(DesktopError):
            refuse_interpreter(program)
    refuse_interpreter(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    refuse_interpreter("vlc")


# -- desktop.media ----------------------------------------------------------------

CHROME = MediaSession(
    "Chrome", "Google Chrome", "K/DA - FIRESTARTER", "League of Legends", "paused", True
)
SPOTIFY = MediaSession("Spotify.exe", "Spotify", "MORE", "K/DA", "playing")


def test_status_says_what_plays_and_whether_it_plays():
    backend = FakeDesktop(sessions=[CHROME, SPOTIFY])
    result = _run(_tools(backend)["desktop.media"], {"action": "status"})
    assert result.data["sessions"][0] == {
        "app": "Google Chrome",
        "title": "K/DA - FIRESTARTER",
        "status": "paused",
        "artist": "League of Legends",
        "current": True,
    }
    assert result.data["playing"]["app"] == "Spotify"
    empty = _run(_tools(FakeDesktop())["desktop.media"], {"action": "status"})
    assert empty.data["sessions"] == [] and "play_pause" in empty.data["note"]
    assert backend.calls == []


def test_play_and_pause_act_on_the_right_app_and_never_flip_blindly():
    backend = FakeDesktop(sessions=[CHROME, SPOTIFY])
    tool = _tools(backend)["desktop.media"]
    # play: the current one (Chrome, paused) starts.
    played = _run(tool, {"action": "play"})
    assert played.data == {"action": "play", "session": {**CHROME.as_dict(), "status": "playing"}}
    # Already playing: nothing is pressed.
    again = _run(tool, {"action": "play", "app": "chrome"})
    assert again.data["already"] is True
    # pause without app: the one playing.
    backend.sessions = [CHROME, SPOTIFY]
    paused = _run(tool, {"action": "pause"})
    assert paused.data["session"]["app"] == "Spotify"
    assert backend.calls == [("control", "Chrome", "play"), ("control", "Spotify.exe", "pause")]


def test_play_says_when_nothing_plays_or_the_app_does_not_fit():
    tool = _tools(FakeDesktop())["desktop.media"]
    nothing = _run(tool, {"action": "play"})
    assert not nothing.ok and nothing.error.code is ToolErrorCode.NOT_FOUND
    other = _run(
        _tools(FakeDesktop(sessions=[CHROME]))["desktop.media"], {"action": "play", "app": "vlc"}
    )
    assert not other.ok and "Google Chrome" in other.error.message


def test_an_app_that_takes_play_but_stays_paused_is_said():
    class Stubborn(FakeDesktop):
        def media_control(self, session, action):
            self.calls.append(("control", session.app_id, action))
            return list(self.sessions)

    result = _run(_tools(Stubborn(sessions=[CHROME]))["desktop.media"], {"action": "play"})
    assert result.ok and "still reports paused" in result.data["note"]


def test_a_program_handed_to_an_app_is_still_judged_as_running_it():
    classify = _tools(FakeDesktop())["desktop.open"].classify_actions
    program = classify({"target": "setup.exe", "app": "VLC"})
    assert [a.capability for a in program] == ["shell.exec", "desktop.act"]
    page = classify({"target": "https://example.com", "app": "Chrome"})
    assert [a.capability for a in page] == ["network.outbound", "desktop.act"]


def test_status_is_a_read_and_play_is_an_act():
    classify = _tools(FakeDesktop())["desktop.media"].classify_actions
    assert [a.capability for a in classify({"action": "status"})] == ["desktop.read"]
    assert [a.capability for a in classify({"action": "play"})] == ["desktop.act"]
    assert [a.capability for a in classify({"action": "volume_up"})] == ["desktop.act"]


def test_media_keys_and_volume_steps():
    backend = FakeDesktop()
    tool = _tools(backend)["desktop.media"]
    assert _run(tool, {"action": "play_pause", "steps": 5}).data == {
        "action": "play_pause",
        "steps": 1,
    }
    assert _run(tool, {"action": "volume_down", "steps": 5}).data["steps"] == 5
    assert backend.calls == [("media", "play_pause", 1), ("media", "volume_down", 5)]


def test_a_system_that_cannot_says_so():
    class NoMedia(FakeDesktop):
        def media_key(self, action, times=1):
            raise DesktopError("unsupported", "This system lacks playerctl, which this needs.")

    result = _run(_tools(NoMedia())["desktop.media"], {"action": "next"})
    assert not result.ok and result.error.code is ToolErrorCode.UNSUPPORTED
    assert "playerctl" in result.error.message


# -- desktop.windows ----------------------------------------------------------------


def test_it_lists_the_windows():
    result = _run(_tools(FakeDesktop(windows=WINDOWS))["desktop.windows"], {"action": "list"})
    assert result.data["count"] == 4
    assert result.data["windows"][0] == {
        "id": 101,
        "title": "Correo nuevo - Outlook",
        "app": "OUTLOOK",
        "state": "normal",
        "focused": True,
    }
    assert result.data["windows"][2]["state"] == "minimized"


def test_it_acts_on_a_window_by_id_or_by_a_title_only_it_has():
    backend = FakeDesktop(windows=WINDOWS)
    tool = _tools(backend)["desktop.windows"]
    assert _run(tool, {"action": "minimize", "window": "102"}).data["done"]
    assert _run(tool, {"action": "restore", "window": "rinari"}).data["window"]["id"] == 103
    both = _run(tool, {"action": "close", "window": "outlook"})
    assert not both.ok and both.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert len(both.error.details["choices"]) == 2
    gone = _run(tool, {"action": "focus", "window": "999"})
    assert not gone.ok and gone.error.code is ToolErrorCode.NOT_FOUND
    assert backend.calls == [("window", 102, "minimize"), ("window", 103, "restore")]


def test_a_refused_focus_is_said_not_hidden():
    backend = FakeDesktop(windows=WINDOWS, focus_ok=False)
    result = _run(_tools(backend)["desktop.windows"], {"action": "focus", "window": "102"})
    assert result.ok and result.data["done"] is False
    assert "taskbar" in result.data["note"]


# -- policy --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "act", "close"),
    [
        (PermissionProfile.READ_ONLY, PolicyAction.DENY, PolicyAction.DENY),
        (PermissionProfile.WORKSPACE, PolicyAction.ALLOW, PolicyAction.ASK),
        (PermissionProfile.FULL_ACCESS, PolicyAction.ALLOW, PolicyAction.ALLOW),
    ],
)
def test_read_only_has_no_hands_and_closing_asks_in_proyecto(tmp_path, profile, act, close):
    scope = SessionScope(kind="PROJECT", root=tmp_path, cwd=tmp_path, profile=profile)
    policy = PolicyEngine()
    assert policy.decide("desktop.read", scope).action is (
        PolicyAction.DENY if profile is PermissionProfile.READ_ONLY else PolicyAction.ALLOW
    )
    assert policy.decide("desktop.act", scope, target="Spotify").action is act
    assert policy.decide("desktop.close", scope, target="102").action is close


# -- who gets the tools ----------------------------------------------------------------


def test_they_are_on_demand_except_in_presencia():
    chat = _tools(FakeDesktop())
    mine = _tools(FakeDesktop(), loaded=True)
    level_one = ("desktop.open", "desktop.media", "desktop.windows")
    assert not any(tool.always_loaded for tool in chat.values())
    assert all(mine[name].always_loaded for name in level_one)
    assert {tool.namespace for tool in chat.values()} == {"desktop"}


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = itertools.count(1)


def _call(server, method, params=None):
    response = server.handle_line(
        json.dumps({"id": f"d{next(_ids)}", "method": method, "params": params or {}})
    )
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


def test_the_owners_switch_is_on_by_default_and_turns_off(server):
    state = _ok(_call(server, "desktop.get"))["desktop"]
    assert state["allowed"] is True
    assert state["platform"] in ("windows", "macos", "linux")
    assert isinstance(state["available"], bool)
    off = _ok(_call(server, "desktop.set", {"allowed": False}))["desktop"]
    assert off["allowed"] is False
    assert _ok(_call(server, "desktop.get"))["desktop"]["allowed"] is False
    bad = _call(server, "desktop.set", {"allowed": "no"})
    assert not bad["ok"] and bad["error"]["code"] == "INVALID_PARAMS"


def test_what_cannot_be_undone_asks_by_default_and_the_owner_can_turn_it_off(server):
    assert _ok(_call(server, "desktop.get"))["desktop"]["confirm_irreversible"] is True
    off = _ok(_call(server, "desktop.set", {"confirm_irreversible": False}))["desktop"]
    assert off["confirm_irreversible"] is False and off["allowed"] is True
    turns = server._turns
    turn = SimpleNamespace(remote_target=None, channel=None)
    record = SimpleNamespace(lineage_kind=None)
    turns.desktop_backend_now = lambda: FakeDesktop()
    assert turns._desktop_host(turn, record).confirm is False
    empty = _call(server, "desktop.set", {})
    assert not empty["ok"] and empty["error"]["code"] == "INVALID_PARAMS"


def test_only_a_local_turn_gets_the_desktop_and_only_with_the_switch_on(server):
    turns = server._turns
    backend = FakeDesktop()
    turns.desktop_backend = backend
    local = SimpleNamespace(remote_target=None, channel=None)
    chat = SimpleNamespace(lineage_kind=None)
    her = SimpleNamespace(lineage_kind="presence")
    host = turns._desktop_host(local, chat)
    assert host is not None and host.backend is backend and host.loaded is False
    assert turns._desktop_host(local, her).loaded is True
    remote = SimpleNamespace(remote_target={"id": "env"}, channel=None)
    channel = SimpleNamespace(remote_target=None, channel={"capabilities": []})
    assert turns._desktop_host(remote, her) is None
    assert turns._desktop_host(channel, her) is None
    _ok(_call(server, "desktop.set", {"allowed": False}))
    assert turns._desktop_host(local, her) is None
    turns.desktop_backend = None  # a server with no display
    _ok(_call(server, "desktop.set", {"allowed": True}))
    assert turns._desktop_host(local, her) is None


def _until_done(server, session_id, timeout=30.0):
    seen = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        seen.extend(server.drain_events())
        if any(
            e.get("event") in ("turn.completed", "turn.failed", "turn.cancelled")
            and e.get("payload", {}).get("session_id") == session_id
            for e in seen
        ):
            return seen
        time.sleep(0.02)
    raise AssertionError("the turn never ended")


def test_presencia_opens_a_song_page_in_one_step(server, services, monkeypatch):
    backend = FakeDesktop(apps=APPS)
    server._turns.desktop_backend = backend
    me = _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]
    url = "https://www.youtube.com/watch?v=firestarter"
    lines = [
        ModelResponse(
            content="",
            tool_calls=(ToolCall("c1", "desktop.open", {"target": url}),),
            stop_reason=StopReason.TOOL_CALLS,
        ),
        ModelResponse(content="Te lo puse.", stop_reason=StopReason.END_TURN),
    ]
    requests: list[ModelRequest] = []

    class _Caller:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            requests.append(request)
            return lines.pop(0)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda _s, _r: _Caller())
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "ponme Firestarter"}))
    _until_done(server, me)
    assert backend.calls == [("uri", url)]
    # Loaded in her list from the first request (CU-5), with the line that says so.
    names = {tool.name for tool in requests[0].tools}
    assert {"desktop.open", "desktop.media", "desktop.windows"} <= names
    system = str(requests[0].messages[0].content)
    assert "desktop.open" in system
    # «My Chrome» is the owner's app, and «it plays» is said from what shows.
    assert "«My Chrome»" in system and "desktop.media status" in system


def test_a_chat_finds_them_on_demand(server, services, monkeypatch, tmp_path):
    server._turns.desktop_backend = FakeDesktop(apps=APPS)
    session = _ok(_call(server, "session.create", {"kind": "CHAT", "cwd": str(tmp_path)}))
    session_id = session["session"]["id"]
    lines = [
        ModelResponse(
            content="",
            tool_calls=(ToolCall("c1", "capability.search", {"query": "open an app"}),),
            stop_reason=StopReason.TOOL_CALLS,
        ),
        ModelResponse(content="Listo.", stop_reason=StopReason.END_TURN),
    ]
    requests: list[ModelRequest] = []

    class _Caller:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            requests.append(request)
            return lines.pop(0)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda _s, _r: _Caller())
    _ok(_call(server, "session.turn.start", {"session_id": session_id, "message": "abre algo"}))
    _until_done(server, session_id)
    assert not any(tool.name.startswith("desktop.") for tool in requests[0].tools)
    found = [m for m in requests[1].messages if m.role == "tool"]
    assert "desktop.open" in str(found[-1].content)
    # The list of tools on demand says when to reach for them: «my Chrome» is the
    # owner's, not Rinari's own browser (the Firestarter chat of 2026-12-14).
    system = str(requests[0].messages[0].content)
    line = next(row for row in system.splitlines() if row.startswith("- desktop: "))
    assert {"desktop.open", "desktop.media", "desktop.windows", "desktop.snapshot"} <= set(
        line.removeprefix("- desktop: ").split(", ")
    )
    assert "«my Chrome»" in system and "not your browser.*" in system
    # The same line says how to use the owner's apps (level 3), once.
    assert system.count("The skill computer-use has the method.") == 1


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows backend")
def test_the_windows_backend_builds_its_input_the_size_windows_expects():
    from rinari.desktop.windows import INPUT, WindowsDesktop

    assert ctypes.sizeof(INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    rows = WindowsDesktop().windows()
    assert all(isinstance(row.id, int) and row.title for row in rows)


def test_the_desktop_app_asks_which_monitor_an_app_fills(server):
    """The orb hides where a game or a video fills the screen (idea-orbe.md §3)."""
    backend = FakeDesktop()
    server._turns.desktop_backend = backend
    assert _ok(_call(server, "desktop.screen"))["screen"] == {"fullscreen": None}
    backend.filled = ScreenRect(1920, 0, 2560, 1440)
    assert _ok(_call(server, "desktop.screen"))["screen"]["fullscreen"] == {
        "x": 1920,
        "y": 0,
        "width": 2560,
        "height": 1440,
    }
    # The switch is for the model's hands, not for the host asking.
    _ok(_call(server, "desktop.set", {"allowed": False}))
    assert _ok(_call(server, "desktop.screen"))["screen"]["fullscreen"]["width"] == 2560
    # A system call that fails only means «cannot tell».
    backend.filled = OSError("access denied")
    assert _ok(_call(server, "desktop.screen"))["screen"] == {"fullscreen": None}
    server._turns.desktop_backend = None
    assert _ok(_call(server, "desktop.screen"))["screen"] == {"fullscreen": None}


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows backend")
def test_the_windows_backend_reads_the_media_controls():
    """The real PowerShell/WinRT read runs: a runner with nothing playing has no sessions."""
    from rinari.desktop.windows import WindowsDesktop

    rows = WindowsDesktop().media_sessions()
    assert all(row.app_id and row.status for row in rows)
    assert sum(row.current for row in rows) <= 1


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows backend")
def test_the_windows_backend_finds_the_program_behind_an_app_name():
    from rinari.desktop.windows import _program_for

    # Every Windows has Edge registered in App Paths.
    found = _program_for(None, "msedge")
    assert found is None or found.lower().endswith("msedge.exe")
    assert _program_for(None, "no-such-app-rinari") is None


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows backend")
def test_the_windows_backend_reads_the_foreground_without_failing():
    from rinari.desktop.windows import WindowsDesktop

    filled = WindowsDesktop().fullscreen()
    assert filled is None or (filled.width > 0 and filled.height > 0)


def test_without_a_desktop_the_search_does_not_say_activate_its_skill(
    server, services, monkeypatch, tmp_path
):
    """The skill was suggested by its description alone, in conversations that lack
    the tools it requires."""
    server._turns.desktop_backend = None
    session = _ok(_call(server, "session.create", {"kind": "CHAT", "cwd": str(tmp_path)}))
    session_id = session["session"]["id"]
    query = {"query": "click a button in an app on my pc"}
    lines = [
        ModelResponse(
            content="",
            tool_calls=(ToolCall("c1", "capability.search", query),),
            stop_reason=StopReason.TOOL_CALLS,
        ),
        ModelResponse(content="Listo.", stop_reason=StopReason.END_TURN),
    ]
    requests: list[ModelRequest] = []

    class _Caller:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            requests.append(request)
            return lines.pop(0)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda _s, _r: _Caller())
    _ok(_call(server, "session.turn.start", {"session_id": session_id, "message": "haz clic"}))
    _until_done(server, session_id)
    found = str([m for m in requests[1].messages if m.role == "tool"][-1].content)
    assert "computer-use" in found and "It needs desktop.snapshot" in found
    assert "activate 'computer-use'" not in found
