"""BrowserManager (phase 5): the session-scoped owner of the CDP connection.

Responsibilities:

- endpoint discovery/config: explicit endpoint (test/wiring seam) >
  ``RINARI_BROWSER_CDP`` env > launch a managed Chromium-family browser.
- browser lifecycle: connect to an existing CDP endpoint or launch a managed
  headless subprocess with an isolated per-session profile
  (``<home>/browser/profiles/<session_id>``) and ownership of it (only a
  process Rinari started is ever killed).
- bounded page operations over flattened target sessions (evaluate, snapshot,
  a11y, screenshot, input, cookies, console, network, uploads, downloads).

Security model (AGENTS.md 11, Browser policy in TODO.md):

- network effect of *navigations* is gated by the network policy in the tool
  layer (tools classify open/navigate as network.outbound on the URL);
- uploads must resolve through the session sandbox (tool layer) and their
  provenance (path, size, sha256) is returned;
- downloads only ever land in the session artifact directory, with the
  suggested name and integrity data returned as provenance;
- cookie values never leave this layer unredacted (they are credentials).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.browser import profiles
from rinari.browser.cdp import CdpError, CdpSession
from rinari.browser.discovery import CANDIDATES, find_browser
from rinari.browser.keys import enter, key_events
from rinari.browser.page_input import input_expression, input_function
from rinari.shared.programs import own_program

ENV_ENDPOINT = "RINARI_BROWSER_CDP"
ENV_COMMAND = "RINARI_BROWSER_COMMAND"
DEFAULT_COMMAND_CANDIDATES = CANDIDATES

MAX_SNAPSHOT_CHARS = 256 * 1024
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024


def _verify_upload_identity(path: Path, expected: dict[str, Any] | None) -> None:
    if expected is None:
        return
    try:
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        after = path.stat()
    except (OSError, ValueError) as exc:
        raise BrowserError("UPLOAD_CHANGED", "the upload is no longer the validated file") from exc
    stable = before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
    matches = (
        str(path) == str(expected.get("path"))
        and after.st_size == expected.get("bytes")
        and digest.hexdigest() == expected.get("sha256")
    )
    if not stable or not matches:
        raise BrowserError("UPLOAD_CHANGED", "the upload changed after sandbox validation")


MAX_A11Y_NODES = 500
MAX_TYPED_CHARS = 200

_CDP_TO_BROWSER = {
    "CDP_ERROR": "BROWSER_PROTOCOL",
    "CDP_TIMEOUT": "BROWSER_TIMEOUT",
    "CDP_DISCONNECTED": "BROWSER_DISCONNECTED",
    "CDP_CLOSED": "BROWSER_DISCONNECTED",
}


class BrowserError(Exception):
    """Structured browser failure (maps to tool error codes)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        uncertain: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        #: Facts for the result's data (how many characters were typed).
        self.details = details
        # ¿Pudo la operación haberse aplicado pese al error? Un timeout o una
        # desconexión **después** de emitir una mutación dejan ese estado: la
        # acción quizá ocurrió. El §5.4 obliga entonces a reobservar antes de
        # actuar, no a repetir, así que esto vence a la categoría del código.
        self.uncertain = uncertain
        # BROWSER_DISCONNECTED | BROWSER_DEPENDENCY | BROWSER_LAUNCH_FAILED |
        # BROWSER_TIMEOUT | BROWSER_PROTOCOL | JS_ERROR | TARGET_NOT_FOUND |
        # RESOURCE_EXHAUSTED | CANCELLED | BROWSER_UNSUPPORTED
        self.code = code
        self.message = message
        self.retryable = retryable


#: CDP calls that are not safe to repeat blindly, and the ends that leave them
#: unknown.
_ACTS_ON_THE_PAGE = frozenset(
    {
        "Input.dispatchMouseEvent",
        "Input.dispatchKeyEvent",
        "Input.insertText",
        "Page.navigate",
        "DOM.setFileInputFiles",
        "Target.createTarget",
        "Target.closeTarget",
        "Network.setCookie",
        "Emulation.setDeviceMetricsOverride",
        "Emulation.clearDeviceMetricsOverride",
        "Browser.setDownloadBehavior",
    }
)
#: `page_input` operations that change the page through the code they run.
_ACTING_INPUTS = frozenset({"fill", "select", "check"})
_ANSWER_LOST = frozenset({"CDP_TIMEOUT", "CDP_DISCONNECTED"})


def _cdp_to_browser(exc: CdpError, method: str = "", *, acts: bool = False) -> BrowserError:
    """`acts` is for a call whose method reads or writes depending on what it runs."""
    failure = BrowserError(_CDP_TO_BROWSER[exc.code], exc.message, retryable=exc.retryable)
    # The request left and its answer did not come back: it may be done.
    failure.uncertain = (acts or method in _ACTS_ON_THE_PAGE) and exc.code in _ANSWER_LOST
    return failure


@dataclass(frozen=True, slots=True)
class DownloadRef:
    path: str
    bytes: int
    suggested_name: str


# -- input (what the page does with it is `page_input`) ----------------------

#: Characters typed between two checks that the field still has the focus.
TYPE_CHUNK = 10
#: An element_id whose node is no longer in the page.
GONE = "the element is no longer on the page: take a fresh snapshot"
_JS_VIEWPORT = "[window.innerWidth, window.innerHeight]"


class BrowserManager:
    def __init__(
        self,
        *,
        session_id: str,
        home_root: Path,
        endpoint: str | None = None,
        command: str | None = None,
        headless: bool = True,
        timeout_s: float = 15.0,
        backend: Any | None = None,
        reopen: Callable[[BrowserManager], Any] | None = None,
    ) -> None:
        # Backend inyectado (documento 03 §4.1): cuando lo hay, las operaciones
        # page-level no se ejecutan sobre una CdpSession propia sino donde diga
        # el backend —hoy, la WebContentsView que el usuario está viendo—. Los
        # límites, los errores públicos y la interfaz que usan tools y policy
        # no cambian, que es justo lo que pide el documento.
        self._backend = backend
        #: A new desktop context for this session when its own was closed
        #: (the registry gives it; `None` outside the desktop).
        self._reopen = reopen
        self.session_id = session_id
        self._home_root = Path(home_root)
        self._endpoint_cfg = endpoint
        self._command_cfg = command
        self._headless = headless
        self._timeout_s = timeout_s
        self._session: CdpSession | None = None
        self._process: subprocess.Popen | None = None
        self._endpoint: str | None = None
        self._attached: dict[str, str] = {}
        self._domains: set[tuple[str, str]] = set()
        self._download_dir: Path | None = None
        self._download_base: set[str] = set()
        self._executable: str | None = None
        self._last_error: str | None = None
        self._last_exit_code: int | None = None
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._stderr_reader: threading.Thread | None = None
        self._generation = 0
        self._elements: dict[str, tuple[str | None, int]] = {}
        # A desktop turn builds a new runtime. Never share Chromium's singleton
        # profile with a previous runtime (or another engine process).
        self._profile_instance = uuid.uuid4().hex
        #: Held while its throwaway profile is this manager's.
        self._lease: Any | None = None
        #: A real Chrome/Edge window the owner asked for (plan 0.4.0 #45): the
        #: desktop backend waits here while the session works over there, and
        #: comes back when that window is closed.
        self._native_backend: Any | None = None
        self._external_profile: Path | None = None

    # -- state ----------------------------------------------------------------

    @property
    def is_disposed(self) -> bool:
        """¿Se cerró este browser? Sólo aplica al backend inyectado.

        Distinto de `connected`: un contexto vivo cuyo host se cayó está
        desconectado pero no dispuesto, y puede recuperarse. Uno dispuesto no
        vuelve, y entregarlo otra vez daría una sesión con browser aparente
        donde cada operación falla.
        """
        backend = self._backend
        return bool(backend is not None and getattr(backend, "closed", False))

    @property
    def connected(self) -> bool:
        if self._backend is not None:
            return bool(self._backend.connected)
        session = self._session
        return session is not None and not session.closed and session.fatal is None

    @property
    def home_root(self) -> Path:
        return self._home_root

    @property
    def profile_dir(self) -> Path:
        if self._external_profile is not None:
            return self._external_profile
        return self._home_root / "browser" / "profiles" / self.session_id / self._profile_instance

    @property
    def external(self) -> bool:
        """The session works in a real Chrome/Edge window (#45)."""
        self._settle_external()
        return self._native_backend is not None

    def use_external(self, url: str, profile_dir: Path) -> dict[str, Any]:
        """Open `url` in a real, visible Chrome/Edge with Rinari's profile (#45).

        For a site that rejects Rinari's own browser with a human
        verification. The owner passes the check there; the agent keeps
        working in that same window, and the profile (one per project, never
        the owner's personal one) keeps the signed-in session for next time.
        Closing that window brings the session back to the desktop browser.
        """
        self._revive()
        self._settle_external()
        if self._native_backend is None:
            self._native_backend = self._backend
            self._backend = None
        self._external_profile = Path(profile_dir)
        self._headless = False
        try:
            self.launch()
            pages = self.targets()
            if pages:
                self.navigate(pages[0]["target_id"], url)
                return {"target_id": pages[0]["target_id"], "url": url}
            return self.new_page(url)
        except BrowserError:
            self._leave_external()
            raise

    def _leave_external(self) -> None:
        """Back to the desktop browser; the external window, if any, closes."""
        if self._session is not None or self._process is not None:
            with contextlib.suppress(Exception):
                self._disconnect()
            if self._process is not None:
                with contextlib.suppress(Exception):
                    self._kill_process()
        self._endpoint = None
        if self._native_backend is not None:
            self._backend = self._native_backend
            self._native_backend = None
        self._external_profile = None
        self._headless = True

    def adopt(self, backend: Any) -> None:
        """Work on a new desktop context from now on (the old one was closed)."""
        self._disconnect()
        self._backend = backend

    def _revive(self) -> None:
        """A desktop context closed by browser.close opens again on next use.

        Closing it was for good, and the session keeps this same manager: every
        later operation, browser.launch included, said the desktop host was not
        available while the owner went on using the browser panel (SOIN, 23-oct).
        """
        backend = self._backend
        if backend is None or not getattr(backend, "closed", False) or self._reopen is None:
            return
        fresh = self._reopen(self)
        if fresh is not None:
            self.adopt(fresh)

    def _settle_external(self) -> None:
        """The owner closed the external window: the desktop browser is back."""
        if self._native_backend is None:
            return
        session = self._session
        if session is None or session.closed or session.fatal is not None:
            self._leave_external()

    def status(self) -> dict[str, Any]:
        self._settle_external()
        if self._backend is not None:
            # El estado del backend nativo no tiene endpoint ni proceso que
            # enseñar, y fingir uno sería mentir sobre lo que hay detrás
            # (§6.3: «no fingir un proceso Chromium externo cuando no existe»).
            #
            # No se enumeran targets aquí: contarlos sería una ida y vuelta al
            # host, y `status()` se llama desde handlers que corren en el loop
            # de stdio. Quien necesite la lista llama a `targets()` desde un
            # worker (§5.4).
            return dict(self._backend.status())
        state = (
            "connected"
            if self.connected
            else ("disconnected" if self._session is None or not self._session.fatal else "fatal")
        )
        return {
            "state": state,
            "endpoint": self._endpoint,
            "managed": self._process is not None,
            "headless": self._headless,
            "external": self._native_backend is not None,
            "targets": len(self.targets()) if self.connected else 0,
            "diagnostics": self.diagnostics(),
        }

    def diagnostics(self) -> dict[str, Any]:
        with self._stderr_lock:
            stderr = self._stderr.decode("utf-8", "replace")
        return {
            "executable": self._executable,
            "last_error": self._last_error,
            "profile_dir": str(self.profile_dir),
            "headless": self._headless,
            "stderr": stderr,
            "stderr_limit_bytes": 16384,
            "process_exit_code": self._process.poll() if self._process else self._last_exit_code,
        }

    def _drain_stderr(self, process: subprocess.Popen) -> None:
        assert process.stderr is not None
        try:
            while chunk := process.stderr.read1(1024):
                with self._stderr_lock:
                    self._stderr.extend(chunk)
                    del self._stderr[:-16384]
        finally:
            process.stderr.close()

    def _disconnect(self) -> None:
        if self._session is not None:
            self._session.close()
        self._session = None
        self._attached.clear()
        self._domains.clear()
        self._download_dir = None
        self._download_base.clear()
        self._generation += 1
        self._elements.clear()

    def _raise_if_cancelled(self, cancelled: Callable[[], bool] | None) -> None:
        fn = cancelled if cancelled is not None else None
        if fn is not None and fn():
            raise BrowserError("CANCELLED", "browser operation cancelled")

    # -- lifecycle ------------------------------------------------------------

    def connect(self, endpoint: str | None = None) -> str:
        if self._backend is not None:
            # Una sesión nativa no sale hacia un endpoint ajeno. El §4.1 no
            # deja que un argumento de herramienta elija backend, y el §1 que
            # un contexto lo cambie: serían dos autoridades sobre páginas
            # distintas, con el usuario mirando la que ya no manda.
            raise BrowserError(
                "BROWSER_UNSUPPORTED",
                "this session uses the desktop browser; connecting to an external CDP "
                "endpoint would leave the visible page without an owner",
            )
        target = endpoint or self._endpoint_cfg or os.environ.get(ENV_ENDPOINT) or self._endpoint
        if not target:
            raise BrowserError(
                "BROWSER_DEPENDENCY",
                "No CDP endpoint available; pass a ws:// endpoint or use browser.launch",
            )
        if self._endpoint and target != self._endpoint:
            self.close()
        else:
            self._disconnect()
        if not self._ensure_session(target):
            raise BrowserError(
                "BROWSER_DEPENDENCY",
                f"Could not reach the CDP endpoint {target}: {self._last_error}",
                retryable=True,
            )
        return self._endpoint or target

    def launch(self, command: str | None = None, port: int | None = None) -> str:
        self._revive()
        self._settle_external()
        if self._backend is not None:
            # El contexto nativo ya existe o no existe; no hay proceso que
            # lanzar. La comprobación va **antes** que `self.connected`: con el
            # host caído esa condición es falsa y el flujo seguía hasta
            # `find_browser`/`Popen`, abriendo un Chromium externo para una
            # sesión nativa (§6.3: «no fingir un proceso Chromium externo»).
            if not self.connected:
                raise BrowserError(
                    "BROWSER_DISCONNECTED",
                    "the desktop browser host is not available; its context cannot be "
                    "relaunched from here",
                )
            return self._backend.kind
        if self.connected:
            return self._endpoint or ""
        external = self._endpoint_cfg or os.environ.get(ENV_ENDPOINT)
        if external and command is None:
            return self.connect(external)
        self._stop()
        configured = command or self._command_cfg or os.environ.get(ENV_COMMAND)
        cmd = find_browser(configured)
        if not cmd:
            raise BrowserError(
                "BROWSER_DEPENDENCY",
                f"Browser executable unavailable ({configured or 'automatic discovery'}); "
                "install Edge/Chromium/Chrome or set "
                f"{ENV_COMMAND} (searched: {', '.join(DEFAULT_COMMAND_CANDIDATES)})",
            )
        port = port or _pick_free_port()
        profile = self.profile_dir
        if self._external_profile is None and self._lease is None:
            self._lease = profiles.lease(profile)
            # Years of launches may have left hundreds: this one does not wait.
            profiles.sweep_in_background(self._home_root)
        profile.mkdir(parents=True, exist_ok=True)
        argv = [
            cmd,
            *(["--headless=new"] if self._headless else []),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "about:blank",
        ]
        try:
            self._executable = cmd
            self._last_error = None
            self._last_exit_code = None
            with self._stderr_lock:
                self._stderr.clear()
            self._process = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self._stderr_reader = threading.Thread(
                target=self._drain_stderr,
                args=(self._process,),
                daemon=True,
                name="rinari-browser-stderr",
            )
            self._stderr_reader.start()
        except OSError as exc:
            self._drop_profile()
            raise BrowserError(
                "BROWSER_LAUNCH_FAILED", f"Could not start the browser: {exc}"
            ) from exc
        endpoint = f"ws://127.0.0.1:{port}"
        if not self._ensure_session(endpoint, deadline_s=25.0):
            self._kill_process()
            self._drop_profile()
            raise BrowserError(
                "BROWSER_LAUNCH_FAILED",
                f"Browser did not open the CDP endpoint {endpoint}: {self._last_error}",
            )
        return endpoint

    def close(self) -> dict[str, Any]:
        """Stop the browser for good: its throwaway profile goes with it."""
        stopped = self._stop()
        self._drop_profile()
        return stopped

    def _stop(self) -> dict[str, Any]:
        closed: list[str] = []
        if self._native_backend is not None:
            # Closing the session also closes the desktop context waiting
            # behind the external window.
            self._native_backend.close()
            self._native_backend = None
            self._external_profile = None
            closed.append("host-context")
        if self._backend is not None:
            self._backend.close()
            closed.append("host-context")
        if self._session is not None:
            try:
                self._session.close()
            finally:
                self._session = None
                self._attached.clear()
                self._domains.clear()
                closed.append("cdp-session")
        if self._process is not None:
            self._kill_process()
            closed.append("browser-process")
        self._endpoint = None
        self._download_dir = None
        self._download_base.clear()
        self._generation += 1
        self._elements.clear()
        return {"closed": closed}

    def _drop_profile(self) -> None:
        held, self._lease = self._lease, None
        if held is not None:
            profiles.release(held)

    def _kill_process(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        # Edge may hand off to another process and exit its original launcher.
        # CDP Browser.close shuts down the owned browser and releases its profile
        # even when the original Popen PID has already exited.
        if self._endpoint:
            control = None
            try:
                control = CdpSession(self._browser_ws_url(self._endpoint), timeout_s=2)
                control.start()
                control.send("Browser.close")
                end = time.monotonic() + 3
                while time.monotonic() < end:
                    try:
                        self._browser_ws_url(self._endpoint)
                    except Exception:
                        break
                    time.sleep(0.05)
            except Exception:
                pass  # Fall back to terminating the owned process tree.
            finally:
                if control is not None:
                    control.close()
        if process.poll() is None and os.name == "nt":
            # Chromium is a process tree. Killing only its parent can leave a
            # profile lock behind and make the next launch immediately exit.
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    [own_program("taskkill"), "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            process.wait(timeout=5)
        if self._stderr_reader is not None:
            self._stderr_reader.join(timeout=2)
            self._stderr_reader = None
        self._last_exit_code = process.poll()

    def _ensure_session(self, endpoint: str, deadline_s: float = 5.0) -> bool:
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            session = None
            try:
                ws_url = self._browser_ws_url(endpoint)
                session = CdpSession(ws_url, timeout_s=min(self._timeout_s, deadline_s))
                session.start()
                session.send("Target.getTargets")
                self._session = session
                self._endpoint = endpoint
                self._last_error = None
                return True
            except Exception as exc:
                self._last_error = str(exc)[:2048]
                if session is not None:
                    session.close()
                if self._process is not None and self._process.poll() not in (None, 0):
                    return False
                time.sleep(0.25)
        return False

    @staticmethod
    def _browser_ws_url(endpoint: str) -> str:
        if "/devtools/" in endpoint:
            return endpoint
        http = endpoint.strip().replace("ws://", "http://").replace("wss://", "https://")
        if http.endswith("/"):
            http = http.rstrip("/")
        with urllib.request.urlopen(f"{http}/json/version", timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        url = payload.get("webSocketDebuggerUrl")
        if not url:
            raise BrowserError("BROWSER_PROTOCOL", "CDP endpoint has no webSocketDebuggerUrl")
        return url

    # -- targets ---------------------------------------------------------------

    @contextlib.contextmanager
    def _mutation(
        self, operation: str, cancelled: Callable[[], bool] | None = None
    ) -> Iterator[None]:
        """Una mutación semántica es indivisible frente al traspaso (§7).

        Un click no es una operación: son unas coordenadas y tres eventos de
        ratón. Sin esto, el traspaso de control podía colarse entre
        `mousePressed` y `mouseReleased` y dejar la página con el botón
        pulsado y el agente sin permiso para soltarlo.

        Con el backend externo no hay arbitraje que sostener —no hay usuario
        compartiendo esa página—, así que no hace nada.
        """
        self._revive()
        backend = self._backend
        scope = getattr(backend, "mutation_scope", None) if backend is not None else None
        if scope is None:
            yield
            return
        with scope(operation, cancelled):
            yield

    def _require_session(self) -> CdpSession:
        if self._backend is not None:
            # Con backend inyectado no hay CdpSession propia. Las operaciones
            # que aún dependen de una (cookies, consola, red, descargas) tienen
            # que decirlo con claridad: el §6.3 prohíbe que una herramienta
            # desaparezca en silencio del escritorio.
            raise BrowserError(
                "BROWSER_UNSUPPORTED",
                "this operation still requires the external browser backend; "
                "it is not implemented for the desktop browser yet",
            )
        session = self._session
        if session is None:
            raise BrowserError(
                "BROWSER_DISCONNECTED", "Not connected to a browser; use browser.launch"
            )
        fatal = session.fatal
        if fatal is not None:
            raise BrowserError("BROWSER_DISCONNECTED", f"CDP session is dead: {fatal.message}")
        return session

    def _session_for(
        self, target_id: str | None, domain: str | None = None
    ) -> tuple[CdpSession, str]:
        session = self._require_session()
        if target_id is None:
            infos = [
                info
                for info in session.send("Target.getTargets").get("targetInfos", [])
                if info.get("type") == "page"
            ]
            if not infos:
                raise BrowserError("TARGET_NOT_FOUND", "no page target; open one first")
            target_id = infos[0]["targetId"]
        if target_id not in self._attached:
            result = session.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            self._attached[target_id] = result["sessionId"]
        if domain is not None and (target_id, domain) not in self._domains:
            session.send(f"{domain}.enable", {}, session_id=self._attached[target_id])
            self._domains.add((target_id, domain))
        return session, self._attached[target_id]

    def targets(self) -> list[dict[str, Any]]:
        self._revive()
        self._settle_external()
        if self._backend is not None:
            return list(self._backend.targets())
        session = self._require_session()
        result = session.send("Target.getTargets")
        out: list[dict[str, Any]] = []
        for info in result.get("targetInfos", []):
            if info.get("type") == "page":
                out.append(
                    {
                        "target_id": info.get("targetId"),
                        "title": info.get("title") or "",
                        "url": info.get("url") or "",
                    }
                )
        return out

    def new_page(self, url: str = "about:blank") -> dict[str, Any]:
        self._revive()
        self._settle_external()
        if self._backend is not None:
            return dict(self._backend.new_page(url))
        session = self._require_session()
        try:
            result = session.send("Target.createTarget", {"url": url})
        except CdpError as exc:
            raise _cdp_to_browser(exc, "Target.createTarget") from exc
        return {"target_id": result["targetId"], "url": url}

    def set_viewport(
        self,
        width: int | None,
        *,
        target_id: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Fija el ancho de la página (plan 0.4.0 #44b); `None` vuelve a
        ajustarla al panel. Para probar un diseño en varios anchos."""
        with self._mutation("browser.viewport", cancelled):
            self._revive()
            self._settle_external()
            if self._backend is not None:
                result = self._backend.set_viewport(width, cancelled=cancelled)
                return {"width": width, **{k: v for k, v in result.items() if k != "width"}}
            if width is None:
                self.call(
                    target_id, "Emulation.clearDeviceMetricsOverride", {}, cancelled=cancelled
                )
            else:
                self.call(
                    target_id,
                    "Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": 800, "deviceScaleFactor": 0, "mobile": width < 600},
                    cancelled=cancelled,
                )
            return {"width": width}

    def close_page(self, target_id: str) -> dict[str, Any]:
        with self._mutation("browser.tabs_close"):
            if self._backend is not None:
                result = dict(self._backend.close_page(target_id))
                self._attached.pop(target_id, None)
                return result
            session = self._require_session()
            try:
                session.send("Target.closeTarget", {"targetId": target_id})
            except CdpError as exc:
                raise _cdp_to_browser(exc, "Target.closeTarget") from exc
            self._attached.pop(target_id, None)
            return {"closed": target_id}

    # -- page operations ---------------------------------------------------------

    def call(
        self,
        target_id: str | None,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        domain: str | None = None,
        timeout_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        acts: bool = False,
    ) -> dict[str, Any]:
        self._raise_if_cancelled(cancelled)
        self._revive()
        self._settle_external()
        if self._backend is not None:
            return self._backend.send(
                target_id,
                method,
                params,
                domain=domain,
                timeout_s=timeout_s,
                cancelled=cancelled,
            )
        session, session_id = self._session_for(target_id, domain)
        try:
            return session.send(method, params, session_id=session_id, timeout_s=timeout_s)
        except CdpError as exc:
            raise _cdp_to_browser(exc, method, acts=acts) from exc

    def evaluate(
        self,
        target_id: str | None,
        expression: str,
        *,
        await_promise: bool = False,
        max_chars: int = 8000,
        cancelled: Callable[[], bool] | None = None,
        acts: bool = False,
    ) -> dict[str, Any]:
        with self._mutation("browser.evaluate", cancelled):
            self._raise_if_cancelled(cancelled)
            # Por `call` para que el backend inyectado también reciba esta ruta:
            # `snapshot`, `click` y `fill` se apoyan en `evaluate`, así que dejarla
            # atada a la CdpSession habría dejado fuera media interfaz.
            result = self.call(
                target_id,
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
                domain="Runtime",
                timeout_s=10.0,
                cancelled=cancelled,
                acts=acts,
            )
            value = _returned(result)
            out: dict[str, Any] = {"value": value}
            text = (
                value
                if isinstance(value, str)
                else ("" if value is None else json.dumps(value, ensure_ascii=False, default=str))
            )
            if isinstance(text, str) and len(text) > max_chars:
                out["truncated"] = True
            return out

    def navigate(
        self,
        target_id: str | None,
        url: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.navigate", cancelled):
            self._raise_if_cancelled(cancelled)
            result = self.call(
                target_id,
                "Page.navigate",
                {"url": url},
                domain="Page",
                timeout_s=30.0,
                cancelled=cancelled,
            )
            if result.get("errorText"):
                raise BrowserError("BROWSER_PROTOCOL", f"Navigation failed: {result['errorText']}")
            return {
                "frame_id": result.get("frameId"),
                "loader_id": result.get("loaderId"),
                "url": url,
            }

    def snapshot(
        self,
        target_id: str | None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        out = self.evaluate(
            target_id,
            'document.documentElement ? document.documentElement.outerHTML : ""',
            max_chars=MAX_SNAPSHOT_CHARS + 1,
            cancelled=cancelled,
        )
        html = out.get("value") or ""
        if not isinstance(html, str):
            html = json.dumps(html, ensure_ascii=False, default=str)
        return {
            "html": html[:MAX_SNAPSHOT_CHARS],
            "bytes": len(html.encode("utf-8")),
            "truncated": len(html) > MAX_SNAPSHOT_CHARS,
        }

    def a11y_tree(
        self,
        target_id: str | None,
        *,
        max_nodes: int = MAX_A11Y_NODES,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        result = self.call(
            target_id,
            "Accessibility.getFullAXTree",
            {},
            domain="Accessibility",
            cancelled=cancelled,
        )
        nodes = result.get("nodes", [])
        kept: list[dict[str, Any]] = []
        self._elements = {
            key: value for key, value in self._elements.items() if value[0] != target_id
        }
        for node in nodes[:max_nodes]:
            backend_id = node.get("backendDOMNodeId")
            element_id = f"node:{self._generation}:{backend_id}" if backend_id else None
            if element_id:
                self._elements[element_id] = (target_id, int(backend_id))
            kept.append(
                {
                    "node_id": node.get("nodeId"),
                    "element_id": element_id,
                    "role": (node.get("role") or {}).get("value"),
                    "name": _short_name((node.get("name") or {}).get("value")),
                    "value": _short_name(node.get("value")),
                    "ignored": bool(node.get("ignored")),
                    "child_ids": node.get("childIds") or [],
                }
            )
        return {"nodes": kept, "total": len(nodes), "truncated": len(nodes) > max_nodes}

    def screenshot(
        self,
        target_id: str | None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> bytes:
        result = self.call(
            target_id,
            "Page.captureScreenshot",
            {"format": "png"},
            domain="Page",
            cancelled=cancelled,
        )
        data = base64.b64decode(result.get("data", ""))
        # Había tope por arriba y ninguno por abajo, así que una captura de cero
        # bytes se devolvía como éxito. Quien la recibe cree entonces que tiene
        # la página y la describe sin haberla visto. Un PNG vacío es un fallo,
        # y se dice aquí para que valga en los dos backends.
        if not data:
            raise BrowserError(
                "CAPTURE_EMPTY",
                "The screenshot came back empty; the page was never rendered on screen",
            )
        if len(data) > MAX_SCREENSHOT_BYTES:
            raise BrowserError(
                "RESOURCE_EXHAUSTED", f"Screenshot exceeds budget: {len(data)} bytes"
            )
        return data

    # -- input -------------------------------------------------------------------

    def _node(self, target_id: str | None, element_id: str) -> int:
        """The DOM node of an element_id of the last snapshot of this tab."""
        reference = self._elements.get(element_id)
        if reference is None or reference[0] != target_id:
            raise BrowserError("INVALID_ARGUMENT", "Use an element_id from a fresh snapshot")
        return reference[1]

    def _box(
        self, target_id: str | None, node: int, cancelled: Callable[[], bool] | None
    ) -> list[float]:
        """The border box of a node, measured now, wherever the page is scrolled."""
        box = self.call(
            target_id,
            "DOM.getBoxModel",
            {"backendNodeId": node},
            domain="DOM",
            cancelled=cancelled,
        )
        model = box.get("model") or {}
        quad = model.get("border") or model.get("content") or []
        if len(quad) != 8:
            raise BrowserError("TARGET_NOT_FOUND", "Element has no visible box; refresh snapshot")
        xs, ys = quad[::2], quad[1::2]
        return [min(xs), min(ys), max(xs), max(ys)]

    def _on_node(
        self,
        target_id: str | None,
        node: int,
        op: str,
        arg: Any,
        cancelled: Callable[[], bool] | None,
    ) -> Any:
        """Run one operation on that very node, not on what looks like it."""
        run = {"functionDeclaration": input_function(op, arg), "returnByValue": True}
        rest: dict[str, Any] = {"timeout_s": 10.0, "cancelled": cancelled}
        if self._backend is not None:
            if getattr(self._backend, "runs_on_nodes", False):
                params = {"backendNodeId": node, **run}
                return _returned(self.call(target_id, "Runtime.callFunctionOn", params, **rest))
            # An app from before 0.4.6: the element is told by its box.
            spec = {"box": self._box(target_id, node, cancelled)}
            expression = input_expression(op, spec, arg)
            return self.evaluate(target_id, expression, cancelled=cancelled).get("value")
        try:
            found = self.call(
                target_id, "DOM.resolveNode", {"backendNodeId": node}, domain="DOM", **rest
            )
        except BrowserError as exc:
            if exc.code != "BROWSER_PROTOCOL":
                raise
            raise BrowserError("TARGET_NOT_FOUND", GONE) from exc
        object_id = (found.get("object") or {}).get("objectId")
        if not object_id:
            raise BrowserError("TARGET_NOT_FOUND", GONE)
        try:
            return _returned(
                self.call(
                    target_id,
                    "Runtime.callFunctionOn",
                    {"objectId": object_id, **run},
                    acts=op in _ACTING_INPUTS,
                    **rest,
                )
            )
        finally:
            with contextlib.suppress(BrowserError):
                self.call(target_id, "Runtime.releaseObject", {"objectId": object_id})

    def _input(
        self,
        target_id: str | None,
        op: str,
        selector: str | None = None,
        arg: Any = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """One operation of `page_input` on the element a CSS selector or an
        element_id names (none for `focused`). A refusal is raised."""
        if selector is not None and selector.startswith("node:"):
            value = self._on_node(target_id, self._node(target_id, selector), op, arg, cancelled)
        else:
            if selector == "":
                raise BrowserError("INVALID_ARGUMENT", "Provide a selector")
            spec = None if selector is None else {"selector": selector}
            expression = input_expression(op, spec, arg)
            value = self.evaluate(
                target_id, expression, cancelled=cancelled, acts=op in _ACTING_INPUTS
            ).get("value")
        if not isinstance(value, dict):
            return {"value": value}
        if value.get("refused"):
            code = str(value["refused"])
            raise BrowserError(
                code, str(value.get("reason") or code), uncertain=bool(value.get("uncertain"))
            )
        return value

    def _point(
        self,
        target_id: str | None,
        selector: str | None,
        x: float | None,
        y: float | None,
        cancelled: Callable[[], bool] | None,
    ) -> tuple[float, float, str | None]:
        """Where to press, and what gets the click there when it is not the
        element named but the one laid over it (a card's link over its title)."""
        if x is None and y is None:
            if not selector:
                raise BrowserError("INVALID_ARGUMENT", "Provide a selector or x/y coordinates")
            # An element below the visible area is scrolled in before it is
            # measured, and nothing is pressed when another element covers it.
            point = self._input(target_id, "point", selector, cancelled=cancelled)
            return float(point["x"]), float(point["y"]), point.get("on")
        if x is None or y is None:
            raise BrowserError("INVALID_ARGUMENT", "x and y must be given together")
        return float(x), float(y), None

    def click(
        self,
        target_id: str | None,
        *,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.click", cancelled):
            px, py, on = self._point(target_id, selector, x, y, cancelled)
            for event in (
                {"type": "mouseMoved", "x": px, "y": py, "button": "none"},
                {"type": "mousePressed", "x": px, "y": py, "button": "left", "clickCount": 1},
                {"type": "mouseReleased", "x": px, "y": py, "button": "left", "clickCount": 1},
            ):
                self.call(target_id, "Input.dispatchMouseEvent", event, cancelled=cancelled)
            return {"clicked": {"x": px, "y": py}, **({"on": on} if on else {})}

    def fill(
        self,
        target_id: str | None,
        selector: str,
        value: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.fill", cancelled):
            out = self._input(target_id, "fill", selector, value, cancelled=cancelled)
            # What the field shows when it is not what was given (a page that
            # formats it, a range that stops at its end).
            shows = {"shows": out["shows"]} if "shows" in out else {}
            return {"filled": selector, "chars": len(value), **shows}

    def _still_focused(
        self,
        target_id: str | None,
        text: str,
        sent: int,
        cancelled: Callable[[], bool] | None,
    ) -> None:
        state = self._input(target_id, "focused", arg=text[:sent], cancelled=cancelled)
        if state.get("focused"):
            return
        now = state.get("now") or "another element"
        done = (
            f"Typed all {sent} characters, but Enter was not pressed: the focus moved to {now}."
            if sent == len(text)
            else f"Stopped after {sent} of {len(text)} characters: the focus moved to {now}."
        )
        raise BrowserError(
            "FOCUS_MOVED",
            f"{done} Look at the page (browser.snapshot) before going on.",
            uncertain=sent > 0,
            details={"typed": sent, "total": len(text)},
        )

    def type_text(
        self,
        target_id: str | None,
        selector: str,
        text: str,
        *,
        press_enter: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.type", cancelled):
            if len(text) > MAX_TYPED_CHARS:
                raise BrowserError(
                    "INVALID_ARGUMENT", f"text is limited to {MAX_TYPED_CHARS} characters"
                )
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self._input(target_id, "type", selector, "\n" in text, cancelled=cancelled)
            sent = 0
            try:
                for start in range(0, len(text), TYPE_CHUNK):
                    if start:
                        self._still_focused(target_id, text, sent, cancelled)
                    for char in text[start : start + TYPE_CHUNK]:
                        for event in key_events(char):
                            self.call(
                                target_id, "Input.dispatchKeyEvent", event, cancelled=cancelled
                            )
                        sent += 1
                if press_enter:
                    # Enter where the focus went could send another form.
                    self._still_focused(target_id, text, sent, cancelled)
                    for event in enter():
                        self.call(target_id, "Input.dispatchKeyEvent", event, cancelled=cancelled)
            except BrowserError as exc:
                if not sent or exc.details is not None:
                    raise
                # Part of the text is in the field: typing it again doubles it.
                raise BrowserError(
                    exc.code,
                    f"{exc.message} (after {sent} of {len(text)} characters were typed)",
                    uncertain=True,
                    details={"typed": sent, "total": len(text)},
                ) from exc
            return {"typed": len(text), "enter": press_enter}

    def select_option(
        self,
        target_id: str | None,
        selector: str,
        value: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.select", cancelled):
            out = self._input(target_id, "select", selector, value, cancelled=cancelled)
            return {"selected": out.get("selected", value)}

    def set_checked(
        self,
        target_id: str | None,
        selector: str,
        checked: bool,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.check", cancelled):
            out = self._input(target_id, "check", selector, checked, cancelled=cancelled)
            return {"checked": bool(out.get("value"))}

    def scroll(
        self,
        target_id: str | None,
        *,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.scroll", cancelled):
            if x is None or y is None:
                out = self.evaluate(target_id, _JS_VIEWPORT, cancelled=cancelled)
                size = out.get("value") or {}
                if isinstance(size, list):
                    x = x if x is not None else size[0] / 2
                    y = y if y is not None else size[1] / 2
                else:
                    x = x if x is not None else float(size.get("w", 800)) / 2
                    y = y if y is not None else float(size.get("h", 600)) / 2
            self.call(
                target_id,
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseWheel",
                    "x": float(x),
                    "y": float(y),
                    "deltaX": float(dx),
                    "deltaY": float(dy),
                },
                cancelled=cancelled,
            )
            return {"scrolled": {"dx": float(dx), "dy": float(dy)}}

    def drag(
        self,
        target_id: str | None,
        *,
        from_selector: str | None = None,
        from_x: float | None = None,
        from_y: float | None = None,
        to_x: float,
        to_y: float,
        steps: int = 5,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.drag", cancelled):
            if steps < 1:
                raise BrowserError("INVALID_ARGUMENT", "steps must be >= 1")
            sx, sy, _ = self._point(target_id, from_selector, from_x, from_y, cancelled)
            self.call(
                target_id,
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": sx, "y": sy, "button": "left", "clickCount": 1},
                cancelled=cancelled,
            )
            for i in range(1, steps + 1):
                t = i / steps
                self.call(
                    target_id,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseMoved",
                        "x": sx + (to_x - sx) * t,
                        "y": sy + (to_y - sy) * t,
                        "button": "left",
                    },
                    cancelled=cancelled,
                )
            self.call(
                target_id,
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": to_x, "y": to_y, "button": "left", "clickCount": 1},
                cancelled=cancelled,
            )
            return {"from": {"x": sx, "y": sy}, "to": {"x": to_x, "y": to_y}}

    # -- upload / download ---------------------------------------------------------

    def set_file_input(
        self,
        target_id: str | None,
        selector: str,
        file_path: Path,
        *,
        provenance: dict[str, Any] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if selector.startswith("node:"):
            raise BrowserError(
                "INVALID_ARGUMENT",
                "Nothing uploaded: name the file input with a CSS selector, for example "
                "input[type=file] (it is often hidden behind the button a snapshot shows)",
            )
        with self._mutation("browser.upload", cancelled):
            self._raise_if_cancelled(cancelled)
            resolved = Path(file_path).resolve()
            if self._backend is not None:
                # El host resuelve el elemento y pone el fichero en una sola
                # operación. No se le manda un `objectId`: el §4.2 pide interfaz
                # semántica, y aquí además lo que viaja es una ruta del disco que
                # la página va a poder leer.
                self._backend.send(
                    target_id,
                    "DOM.setFileInputFiles",
                    {
                        "selector": selector,
                        "files": [str(resolved)],
                        **({"provenance": dict(provenance)} if provenance is not None else {}),
                    },
                    cancelled=cancelled,
                )
                return {"selector": selector, "file": str(file_path)}
            _verify_upload_identity(resolved, provenance)
            session, session_id = self._session_for(target_id, "Runtime")
            try:
                result = session.send(
                    "Runtime.evaluate",
                    {"expression": f"document.querySelector({json.dumps(selector)})"},
                    session_id=session_id,
                    timeout_s=10.0,
                )
            except CdpError as exc:
                raise _cdp_to_browser(exc) from exc
            if result.get("exceptionDetails"):
                raise BrowserError("JS_ERROR", "JavaScript error picking the input element")
            object_id = (result.get("result") or {}).get("objectId")
            if not object_id:
                raise BrowserError("TARGET_NOT_FOUND", "file input not found for the selector")
            try:
                session.send("DOM.enable", {}, session_id=session_id)
            except CdpError as exc:
                raise _cdp_to_browser(exc) from exc
            try:
                session.send(
                    "DOM.setFileInputFiles",
                    {"files": [str(Path(file_path).resolve())], "objectId": object_id},
                    session_id=session_id,
                )
            except CdpError as exc:
                raise _cdp_to_browser(exc, "DOM.setFileInputFiles") from exc
            return {"selector": selector, "file": str(file_path)}

    def begin_download(self, download_dir: Path) -> Path:
        with self._mutation("browser.download"):
            target = Path(download_dir)
            target.mkdir(parents=True, exist_ok=True)
            if self._backend is not None:
                # El host no reenvía `Browser.setDownloadBehavior`: ese dominio
                # cruza particiones. Lo traduce a una operación de **su** contexto,
                # que engancha las descargas de esa partición y sólo de esa.
                self._backend.send(
                    None, "Browser.setDownloadBehavior", {"downloadPath": str(target)}
                )
            else:
                session = self._require_session()
                try:
                    session.send(
                        "Browser.setDownloadBehavior",
                        {"behavior": "allow", "downloadPath": str(target), "eventsEnabled": True},
                    )
                except CdpError as exc:
                    raise _cdp_to_browser(exc, "Browser.setDownloadBehavior") from exc
            # La línea base se toma **una sola vez** por directorio. Volver a
            # tomarla en cada llamada rompía justo el reintento que esta misma
            # herramienta recomienda: se habilita, se pulsa el enlace, y la segunda
            # llamada encontraba el fichero ya en la base y lo daba por
            # preexistente, así que la descarga no aparecía nunca.
            if self._download_dir != target:
                self._download_base = {p.name for p in target.iterdir() if p.is_file()}
            self._download_dir = target
            return target

    def poll_download(
        self,
        *,
        timeout_s: float = 15.0,
        cancelled: Callable[[], bool] | None = None,
    ) -> DownloadRef | None:
        directory = self._download_dir
        if directory is None:
            raise BrowserError("BROWSER_PROTOCOL", "downloads are not enabled yet")
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            self._raise_if_cancelled(cancelled)
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                entries = []
            for path in entries:
                if path.name in self._download_base or not path.is_file():
                    continue
                # `.part` lo escribe el host del escritorio, que renombra al
                # terminar: sin esto se recogería un fichero a medio bajar y su
                # sha256 describiría bytes incompletos.
                if path.name.endswith((".crdownload", ".tmp", ".part")):
                    self._raise_if_cancelled(cancelled)
                    time.sleep(0.25)
                    break
                # Se apunta como vista: la siguiente consulta busca la
                # **siguiente** descarga, no vuelve a contar esta.
                self._download_base.add(path.name)
                return DownloadRef(
                    path=str(path), bytes=path.stat().st_size, suggested_name=path.name
                )
            time.sleep(0.25)
        return None

    # -- observation -----------------------------------------------------------------

    def console_events(
        self,
        target_id: str | None,
        *,
        limit: int = 100,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        self._raise_if_cancelled(cancelled)
        if self._backend is not None:
            # El host bufferiza la observación: aquí no hay `CdpSession` de la
            # que drenar. La forma la da el mismo código de abajo, para que la
            # herramienta no note de qué backend vino.
            events = self._backend.observed_events(
                target_id, "console", limit=limit, cancelled=cancelled
            )
        else:
            session, session_id = self._session_for(target_id, "Runtime")
            events = session.events(
                session_id=session_id,
                methods={"Runtime.consoleAPICalled", "Runtime.exceptionThrown"},
                limit=limit,
                wait_s=0.5,
            )
        out: list[dict[str, Any]] = []
        for event in events:
            params = event.get("params", {})
            if event.get("method") == "Runtime.exceptionThrown":
                out.append(
                    {
                        "type": "error",
                        "text": _exception_text(
                            params.get("exceptionDetails", {}),
                        ),
                    }
                )
                continue
            text = " ".join(_arg_text(arg) for arg in params.get("args", []))
            out.append({"type": params.get("type", "log"), "text": text[:500]})
        return out[:limit]

    def network_events(
        self,
        target_id: str | None,
        *,
        limit: int = 100,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        self._raise_if_cancelled(cancelled)
        if self._backend is not None:
            events = self._backend.observed_events(
                target_id, "network", limit=limit * 3, cancelled=cancelled
            )
        else:
            session, session_id = self._session_for(target_id, "Network")
            events = session.events(
                session_id=session_id,
                methods={
                    "Network.requestWillBeSent",
                    "Network.responseReceived",
                    "Network.loadingFailed",
                },
                limit=limit * 3,
                wait_s=0.5,
            )
        requests: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for event in events:
            params = event.get("params", {})
            request_id = params.get("requestId")
            method = event.get("method")
            if method == "Network.requestWillBeSent":
                request = params.get("request", {})
                requests[request_id] = {
                    "url": request.get("url"),
                    "method": request.get("method"),
                    "type": params.get("type"),
                }
                order.append(request_id)
            elif method == "Network.responseReceived" and request_id in requests:
                response = params.get("response", {})
                requests[request_id]["status"] = response.get("status")
                requests[request_id]["mimeType"] = response.get("mimeType")
            elif method == "Network.loadingFailed" and request_id in requests:
                requests[request_id]["error"] = params.get("errorText")
        return [req for rid, req in ((rid, requests[rid]) for rid in order) if req.get("url")][
            :limit
        ]

    def cookies(
        self,
        target_id: str | None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        self._raise_if_cancelled(cancelled)
        if self._backend is not None:
            # Las cookies son de la partición del contexto, no de una página.
            result = self._backend.cookies(target_id, cancelled=cancelled)
        else:
            session, session_id = self._session_for(target_id, "Network")
            try:
                result = session.send("Network.getCookies", {}, session_id=session_id)
            except CdpError as exc:
                raise _cdp_to_browser(exc) from exc
        out: list[dict[str, Any]] = []
        for cookie in result.get("cookies", []):
            out.append(
                {
                    "name": cookie.get("name"),
                    "domain": cookie.get("domain"),
                    "path": cookie.get("path"),
                    "http_only": bool(cookie.get("httpOnly")),
                    "secure": bool(cookie.get("secure")),
                    "value": "***",  # cookie values are credentials: redacted
                }
            )
        return out

    def set_cookie(
        self,
        target_id: str | None,
        name: str,
        value: str,
        url: str | None = None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._mutation("browser.set_cookie", cancelled):
            self._raise_if_cancelled(cancelled)
            if self._backend is not None:
                self._backend.set_cookie(target_id, name, value, url, cancelled=cancelled)
                return {"set": name}
            session, session_id = self._session_for(target_id, "Network")
            params: dict[str, Any] = {"name": name, "value": value}
            if url:
                params["url"] = url
            try:
                session.send("Network.setCookie", params, session_id=session_id)
            except CdpError as exc:
                raise _cdp_to_browser(exc, "Network.setCookie") from exc
            return {"set": name}  # the value never comes back out


# -- helpers --------------------------------------------------------------------


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _returned(result: dict[str, Any]) -> Any:
    """What the page's code returned (it must be JSON); what it threw is raised."""
    if result.get("exceptionDetails"):
        raise BrowserError(
            "JS_ERROR", f"JavaScript error: {_exception_text(result['exceptionDetails'])}"
        )
    return (result.get("result") or {}).get("value")


def _exception_text(details: dict[str, Any]) -> str:
    exception = details.get("exception") or {}
    description = exception.get("description") if isinstance(exception, dict) else None
    if description:
        return str(description)[:500]
    return str(details.get("text", ""))[:500]


def _short_name(value: Any) -> str | None:
    return str(value)[:200] if value else None


def _arg_text(arg: dict[str, Any]) -> str:
    arg_type = arg.get("type")
    if arg_type == "string":
        return str(arg.get("value", ""))
    if arg_type == "object":
        return "Object"
    return str(arg.get("value", arg.get("description", arg_type or "")))


__all__ = [
    "DEFAULT_COMMAND_CANDIDATES",
    "ENV_COMMAND",
    "ENV_ENDPOINT",
    "BrowserError",
    "BrowserManager",
    "DownloadRef",
]
