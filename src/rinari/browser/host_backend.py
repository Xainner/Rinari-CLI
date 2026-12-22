"""Backend que ejecuta las operaciones en el host Electron (documento 03 §4, §5).

Las herramientas siguen llamando a `BrowserManager` igual que siempre. Lo que
cambia debajo es quién ejecuta: en vez de una conexión CDP a un Chromium que
Rinari lanzó, las operaciones viajan por el broker de stdio hasta la
`WebContentsView` que el usuario tiene delante.

**Este módulo es la frontera semántica.** `manager.py` habla en métodos CDP
porque es su lenguaje interno; aquí cada uno se traduce a una operación con
nombre de una allowlist, y lo que no esté en ella se rechaza. No se reenvía el
método que pidan.

Que eso importe no es teórico. La sonda de viabilidad
(`docs/architecture/browser-native.md` en Rinari-Agent) midió que desde una
sesión page-level responden `Target.getTargets`, `Browser.getVersion` y
`Browser.setDownloadBehavior`, y que la enumeración cruza particiones. Un
passthrough le daría a una herramienta ámbito mayor que su propio target.
"""

from __future__ import annotations

import contextlib
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from rinari.browser.backend import UNSUPPORTED
from rinari.engine_protocol.browser_host import (
    BrowserHostBridge,
    HostOperationError,
    HostUnavailable,
)

#: Métodos CDP que `manager.py` emite → operación que el host sabe ejecutar.
#:
#: La clave es lo que pide el manager; el valor es lo que viaja por el broker.
#: El host tiene su propia tabla: una operación desconocida allí también se
#: rechaza, de modo que la lista se cumple en los dos extremos.
_OPERATIONS: dict[str, str] = {
    "Page.navigate": "page.navigate",
    "Page.captureScreenshot": "page.screenshot",
    "Runtime.evaluate": "page.evaluate",
    # Una función sobre un nodo de la captura, que viaja por su `backendNodeId`:
    # el host lo resuelve y suelta el `objectId`, que nunca sale de allí.
    "Runtime.callFunctionOn": "page.evaluateOnNode",
    "Accessibility.getFullAXTree": "page.a11y",
    "DOM.getBoxModel": "page.boxModel",
    "Input.dispatchMouseEvent": "page.mouse",
    "Input.dispatchKeyEvent": "page.key",
    # Semánticas, no un reenvío del comando CDP homónimo. `DOM.setFileInputFiles`
    # entrega al contenido de la página un fichero del disco, y
    # `Browser.setDownloadBehavior` es del dominio `Browser`, que la sonda midió
    # alcanzable desde una sesión page-level y **cruzando particiones**: ninguno
    # de los dos puede viajar tal cual. El nombre CDP es sólo el vocabulario del
    # manager; lo que ejecuta el host es una operación con nombre propio.
    "DOM.setFileInputFiles": "page.setFileInput",
    "Browser.setDownloadBehavior": "context.beginDownload",
}

#: Métodos que el manager emite pero que esta etapa **no** implementa.
#:
#: Vacío ahora mismo: subir archivos y descargar ya están portados. Se conserva
#: el mecanismo porque el §6.3 obliga a que una herramienta que antes
#: funcionaba no desaparezca en silencio del escritorio, y este es el sitio
#: donde se dice con su nombre en vez de caer en «operación no permitida».
_NOT_YET: dict[str, str] = {}

#: `DOM.enable` y compañía son preparación de sesión CDP. El host mantiene sus
#: propios dominios habilitados, así que aquí no significan nada y se aceptan
#: sin viajar: convertirlos en error rompería `manager` sin motivo.
_NO_OP = {"DOM.enable", "Page.enable", "Runtime.enable", "Network.enable", "Accessibility.enable"}

#: Operaciones que **cambian** la página. Mientras el usuario tiene el control,
#: el agente no las ejecuta (§7).
#:
#: `page.evaluate` está aquí a propósito. El §4.2 avisa: «no afirmar que
#: `Runtime.evaluate` sea una operación de lectura por su nombre: puede
#: producir efectos». Clasificarla como observación por parecer una lectura
#: sería la forma cómoda de saltarse el arbitraje.
_MUTATING = {
    "page.navigate",
    "page.mouse",
    "page.key",
    "page.evaluate",
    "page.evaluateOnNode",
    "context.newPage",
    "context.closePage",
    # Cambiar de pestaña no muta el DOM, pero sí cambia **qué página** recibe
    # la siguiente operación. Con el usuario al mando eso es intervenir.
    "context.selectTarget",
    # Escribir una cookie cambia el estado del sitio para la sesión.
    "context.setCookie",
    # Poner un fichero en un input es una edición del formulario, y además
    # entrega ese fichero a la página: con el usuario al mando, no.
    "page.setFileInput",
    # Empezar a aceptar descargas cambia lo que la página puede provocar en el
    # disco. No muta el DOM, pero no es observación.
    "context.beginDownload",
    # Cambiar el ancho de la página la vuelve a maquetar (plan 0.4.0 #44b).
    "context.setViewport",
}


class _SettlementHold:
    """Carrera segura entre abandono del caller y settlement del host."""

    def __init__(self, lease: _MutationLease) -> None:
        self._lease = lease
        self._settled = False
        self._retained = False

    def abandon(self) -> None:
        self._lease._abandon(self)

    def settled(self) -> None:
        self._lease._settle_request(self)


class _MutationLease:
    """Retiene un lease hasta cerrar el scope y liquidar sus requests inciertos.

    La reply corre en el loop de stdio y el scope en el worker de la herramienta,
    por lo que cualquiera puede ganar la carrera. Este objeto comparte el estado
    entre ambos hilos y garantiza una sola liberación.
    """

    def __init__(self, backend: HostBackend, lease: str) -> None:
        self._backend = backend
        self._lease = lease
        self._lock = threading.Lock()
        self._closed = False
        self._released = False
        self._unsettled = 0

    def hold(self) -> _SettlementHold:
        return _SettlementHold(self)

    def close(self) -> None:
        release = False
        with self._lock:
            self._closed = True
            release = self._release_if_ready()
        if release:
            self._backend._release(self._lease)

    def _abandon(self, hold: _SettlementHold) -> None:
        with self._lock:
            if hold._settled or hold._retained:
                return
            hold._retained = True
            self._unsettled += 1

    def _settle_request(self, hold: _SettlementHold) -> None:
        release = False
        with self._lock:
            if hold._settled:
                return
            hold._settled = True
            if hold._retained:
                self._unsettled -= 1
            release = self._release_if_ready()
        if release:
            self._backend._release(self._lease)

    def _release_if_ready(self) -> bool:
        if self._closed and self._unsettled == 0 and not self._released:
            self._released = True
            return True
        return False


#: Lo que anuncia el host que sabe correr una función sobre un nodo concreto
#: (app 0.4.6). A una app anterior no se le pide: allí se busca por su caja.
NODE_CAPABILITY = "browser_element_ids_v1"

#: Cuánto tiene que llevar el dueño sin tocar el navegador para que el agente
#: lo retome (decisión del dueño, plan 0.4.0 #46).
OWNER_IDLE_S = 3.0
#: Cuánto espera el agente como mucho a que el dueño suelte el navegador
#: antes de devolver el turno a quien llamó.
OWNER_WAIT_S = 120.0
_WAIT_STEP_S = 0.2


class HostBackend:
    """Operaciones page-level ejecutadas por el host sobre la vista visible."""

    kind = "electron-native"

    def __init__(
        self,
        bridge: BrowserHostBridge,
        *,
        session_id: str,
        context_id: str,
    ) -> None:
        self._bridge = bridge
        self._session_id = session_id
        self._context_id = context_id
        self._closed = False
        #: Quién manda y en qué revisión (§7). El agente arranca con el control;
        #: la revisión sube en cada transición para que una operación admitida
        #: bajo el control anterior no se cuele después.
        self._control = "agent"
        self._control_revision = 1
        #: Profundidad del `mutation_scope` abierto **en este hilo**. Cada
        #: herramienta corre en su worker, así que el ámbito es del hilo y no
        #: del backend: dos herramientas a la vez no se prestan el lease.
        self._scope = threading.local()
        #: Estado de la transición, distinto del propietario. `agent` y `user`
        #: son estables; `taking-user-control` es el hueco entre pedirlo y
        #: confirmarlo, y `uncertain` es no haber podido garantizar exclusión.
        self._control_state = "agent"
        #: El control del usuario lo dio la interfaz sola (la vista en vivo
        #: entre turnos), no una decisión suya. Así no bloquea al agente: su
        #: primera mutación lo recupera. Antes lo devolvía el panel del
        #: navegador al empezar el turno, y si el panel no estaba montado
        #: (otra sesión, panel cerrado) el agente recibía BROWSER_INTERVENED
        #: sin que nadie hubiera tomado el control.
        self._automatic_user = False
        #: Mutaciones admitidas y todavía sin terminar. Tomar el control espera
        #: a que se vacíe: un booleano no impide que una operación que ya pasó
        #: el guard se aplique después de confirmar al usuario.
        self._leases: dict[str, str] = {}
        self._control_lock = threading.RLock()
        self._drained = threading.Condition(self._control_lock)
        self._settled = threading.Event()
        self._settled.set()
        self._on_control_change: Callable[[str], None] | None = None
        #: Control sin botones (plan 0.4.0 #46): el dueño toma el navegador
        #: con solo usarlo y el host avisa de cada uso. El agente lo retoma
        #: cuando el dueño lleva `OWNER_IDLE_S` sin tocarlo, y nunca con el
        #: foco en una contraseña o un campo que el dueño está rellenando
        #: (`_owner_hold`).
        self._owner_active_at = float("-inf")
        self._owner_hold = False
        #: El agente espera a que el dueño suelte el navegador; la interfaz lo
        #: enseña («Rinari espera a que termines»).
        self._agent_waiting = False
        self._on_waiting_change: Callable[[bool], None] | None = None
        #: Ancho de página que pidió el agente (plan 0.4.0 #44b); `None` es
        #: «ajustar al panel».
        self._viewport_width: int | None = None

    # -- estado ------------------------------------------------------------

    @property
    def closed(self) -> bool:
        """Dispuesto: no vuelve. Distinto de que el host esté caído."""
        return self._closed

    @property
    def connected(self) -> bool:
        return not self._closed and self._bridge.available

    @property
    def runs_on_nodes(self) -> bool:
        """¿La app de delante sabe señalar un elemento por su nodo?"""
        return NODE_CAPABILITY in self._bridge.capabilities()

    def status(self) -> dict[str, Any]:
        """Metadata segura: ni endpoints, ni cookies, ni ids internos del host."""
        return {
            "backend": self.kind,
            "state": "connected" if self.connected else "disconnected",
            "context_id": self._context_id,
            "session_id": self._session_id,
            "control": self._control,
            "control_state": self._control_state,
            "control_revision": self._control_revision,
            "control_automatic": self._automatic_user
            and self._control_state in ("user", "taking-user-control"),
            "agent_waiting": self._agent_waiting,
            "viewport_width": self._viewport_width,
        }

    @property
    def control(self) -> str:
        return self._control

    @property
    def control_revision(self) -> int:
        return self._control_revision

    def on_control_change(self, listener: Callable[[str], None]) -> None:
        """Avisa de cada transición ya resuelta. Main monta la barrera aquí."""
        self._on_control_change = listener

    def on_waiting_change(self, listener: Callable[[bool], None]) -> None:
        """Avisa cuando el agente empieza o deja de esperar al dueño (#46)."""
        self._on_waiting_change = listener

    def note_owner_activity(self, hold: bool = False, active: bool = True) -> None:
        """El dueño usó el navegador ahora (#46). `hold`: el foco está en una
        contraseña o en un campo a medio rellenar, y ahí el agente no entra
        hasta que el dueño lo suelte. `active=False`: solo cambió el foco (la
        página lo perdió), y eso no cuenta como uso."""
        with self._control_lock:
            if active:
                self._owner_active_at = time.monotonic()
            self._owner_hold = bool(hold)

    def _owner_idle(self) -> bool:
        return not self._owner_hold and time.monotonic() - self._owner_active_at >= OWNER_IDLE_S

    def _set_waiting(self, waiting: bool) -> None:
        with self._control_lock:
            if self._agent_waiting == waiting:
                return
            self._agent_waiting = waiting
            listener = self._on_waiting_change
        if listener is not None:
            listener(waiting)

    def wait_for_control(self, timeout: float = 10.0) -> str:
        """Espera a que la transición en curso se resuelva. **No** para el loop.

        La usan los tests y los workers; `browser.control.set` no la llama,
        porque se despacha en el loop de stdio y ahí no se puede esperar nada
        (§5.4).
        """
        self._settled.wait(timeout)
        return self._control_state

    def set_control(
        self,
        owner: str,
        *,
        expected_revision: int | None = None,
        drain_timeout_s: float = 10.0,
        automatic: bool = False,
    ) -> dict[str, Any]:
        """Pide una transición de control (§7). **Vuelve enseguida.**

        Tomar el control cierra la admisión de mutaciones de inmediato y
        después espera —en un worker— a que termine lo que ya se había
        admitido. Sólo entonces se confirma `user`. Esa espera no puede ocurrir
        aquí: `browser.control.set` se despacha en el loop de stdio del Engine
        y ahí una espera es un bloqueo permanente (§5.4).

        Si lo admitido no termina a tiempo, el estado queda `uncertain` y el
        control **no** cambia: el §7 prohíbe conceder dos controladores sobre
        la misma página.
        """
        if owner not in {"agent", "user"}:
            raise _invalid(f"unknown control owner: {owner}")
        # `True` es `int` en Python y colaba como revisión 1.
        if expected_revision is not None:
            if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
                raise _invalid("expected_revision must be an integer")
            if expected_revision < 0:
                raise _invalid("expected_revision must not be negative")

        with self._control_lock:
            if expected_revision is not None and expected_revision != self._control_revision:
                raise _conflict(
                    f"the browser control moved on: expected revision {expected_revision}, "
                    f"current is {self._control_revision}"
                )
            if owner == "user" and not automatic:
                # Tomarlo es usarlo: el agente cuenta los segundos desde aquí.
                self._owner_active_at = time.monotonic()
            if owner == self._control and self._control_state == owner:
                if owner == "user" and not automatic:
                    # Tomarlo a mano cuando ya estaba en vivo lo hace tuyo.
                    self._automatic_user = False
                return self.status()

            # Pedirlo otra vez mientras ya se está tomando **no** arranca otra
            # transición. Sin esto, `owner` seguía siendo `agent` durante
            # `taking-user-control`, así que un segundo click en «tomar
            # control» —o un reintento de la UI— caía abajo y lanzaba un
            # segundo worker de drain sobre el mismo estado: dos hilos
            # decidiendo la misma transición, y la revisión moviéndose por algo
            # que el usuario ya había pedido.
            if owner == "user" and self._control_state == "taking-user-control":
                if not automatic:
                    self._automatic_user = False
                return {**self.status(), "outstanding_mutations": len(self._leases)}

            if owner == "agent":
                self._automatic_user = False
                # Devolver el control es inmediato: mientras mandaba el usuario
                # no se admitió ninguna mutación del agente, así que no hay
                # nada que drenar.
                self._settle("agent", "agent")
                return self.status()

            # Tomar el control: la admisión se cierra **ya**, no al confirmar.
            # El hueco entre pedirlo y concederlo es justo donde se colaba otra
            # mutación.
            self._control_state = "taking-user-control"
            self._automatic_user = automatic
            self._settled.clear()
            outstanding = len(self._leases)

        threading.Thread(
            target=self._drain_then_grant,
            args=(drain_timeout_s,),
            name="browser-control-handoff",
            daemon=True,
        ).start()
        return {**self.status(), "outstanding_mutations": outstanding}

    def _drain_then_grant(self, timeout_s: float) -> None:
        """Espera a las mutaciones admitidas y confirma —o no— la transición."""
        deadline = time.monotonic() + timeout_s
        with self._drained:
            while self._leases:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._drained.wait(remaining)
            if self._control_state != "taking-user-control":
                # Alguien resolvió la transición mientras tanto.
                self._settled.set()
                return
            if self._leases:
                # No se puede garantizar exclusión. Se informa y el control se
                # queda donde estaba; conceder aquí serían dos controladores.
                self._control_state = "uncertain"
                listener, state = self._on_control_change, "uncertain"
            else:
                self._settle("user", "user")
                listener, state = self._on_control_change, "user"
            self._settled.set()
        if listener is not None:
            listener(state)

    def _settle(self, owner: str, state: str) -> None:
        """Fija propietario y estado, subiendo la revisión si cambió el dueño."""
        changed = owner != self._control
        self._control = owner
        self._control_state = state
        if changed:
            self._control_revision += 1
        self._settled.set()
        if changed and self._on_control_change is not None:
            self._on_control_change(state)

    @contextlib.contextmanager
    def mutation_scope(
        self, operation: str, cancelled: Callable[[], bool] | None = None
    ) -> Iterator[None]:
        """Cubre una mutación **semántica** entera con un solo lease (§7).

        Una herramienta que el usuario entiende como una acción —un click— no
        es una operación de bajo nivel: son un `Runtime.evaluate` para las
        coordenadas y tres `Input.dispatchMouseEvent`. Con un lease por
        `send()`, entre `mousePressed` y `mouseReleased` había **cero** leases,
        así que el traspaso veía el hueco, concedía el control, y el
        `mouseReleased` se encontraba con `BROWSER_INTERVENED`: la página
        quedaba con el botón lógicamente pulsado y nadie al mando de soltarlo.

        El scope se admite una vez y se suelta al terminar la herramienta. Los
        `send()` de dentro no vuelven a pedir permiso: ya lo tienen, y volver a
        pedirlo es justo lo que abría el hueco.

        Anidar es válido y no toma un segundo lease: manda el de fuera.
        """
        depth = getattr(self._scope, "depth", 0)
        if depth:
            self._scope.depth = depth + 1
            try:
                yield
            finally:
                self._scope.depth -= 1
            return

        state = _MutationLease(self, self._take_lease(operation, cancelled))
        self._scope.depth = 1
        self._scope.lease_state = state
        try:
            yield
        finally:
            self._scope.depth = 0
            self._scope.lease_state = None
            state.close()

    def _admit(self, operation: str) -> str | None:
        """Admite una mutación y devuelve su lease, o la rechaza.

        Observar no toma lease: el §7 deja al agente leer mientras el usuario
        controla, y una lectura larga no debe retrasar el traspaso.
        """
        if operation not in _MUTATING:
            return None
        return self._take_lease(operation)

    def _take_lease(self, what: str, cancelled: Callable[[], bool] | None = None) -> str:
        """Comprueba el control y acuña un lease, esperando al dueño si hace falta.

        Aparte de `_admit` porque un `mutation_scope` **es** una mutación por
        definición y su nombre es el de la herramienta —`browser.click`—, no
        el de una operación del host. Filtrarlo por `_MUTATING` hacía que el
        scope no tomara lease ninguno, que es justo lo contrario de su razón
        de existir.

        Con el dueño al mando el agente ya no recibe un error: espera a que
        lleve `OWNER_IDLE_S` sin tocar el navegador (y a que suelte una
        contraseña o un campo a medio rellenar) y lo retoma (plan 0.4.0 #46).
        Corre en el hilo de la herramienta, nunca en el loop de stdio, así
        que esperar aquí no bloquea al Engine.
        """
        from rinari.browser.manager import BrowserError

        deadline: float | None = None
        try:
            while True:
                with self._control_lock:
                    if self._control_state in ("user", "taking-user-control") and (
                        self._automatic_user or self._owner_idle()
                    ):
                        # La vista en vivo que dio la interfaz, o un dueño que
                        # ya la soltó: el agente la recupera.
                        self._automatic_user = False
                        self._settle("agent", "agent")
                    if self._control_state == "agent":
                        lease = secrets.token_hex(8)
                        self._leases[lease] = what
                        return lease
                    uncertain = self._control_state == "uncertain"
                if uncertain:
                    raise BrowserError(
                        "BROWSER_INTERVENED",
                        f"the browser control is uncertain; {what} is not available "
                        "until the owner hands it back",
                    )
                now = time.monotonic()
                if deadline is None:
                    deadline = now + OWNER_WAIT_S
                    self._set_waiting(True)
                if cancelled is not None and cancelled():
                    raise BrowserError("CANCELLED", "browser operation cancelled")
                if now >= deadline:
                    raise BrowserError(
                        "BROWSER_INTERVENED",
                        f"the owner is still using this browser; {what} waited "
                        f"{int(OWNER_WAIT_S)} s. Wait for them to finish, or ask them, "
                        "and try again",
                    )
                time.sleep(_WAIT_STEP_S)
        finally:
            if deadline is not None:
                self._set_waiting(False)

    def _release(self, lease: str | None) -> None:
        if lease is None:
            return
        with self._drained:
            self._leases.pop(lease, None)
            self._drained.notify_all()

    # -- targets -----------------------------------------------------------

    def targets(self) -> list[dict[str, Any]]:
        """Sólo las páginas registradas en este contexto (§5.3)."""
        result = self._request("context.targets", {})
        pages = result.get("targets")
        return list(pages) if isinstance(pages, list) else []

    def new_page(self, url: str = "about:blank") -> dict[str, Any]:
        return self._mutating_request("context.newPage", {"url": url})

    def select_target(self, target_id: str) -> dict[str, Any]:
        """Elige la pestaña visible del contexto.

        Una operación sin `target_id` va a la activa, así que esto decide sobre
        qué página se opera después.
        """
        return self._mutating_request("context.selectTarget", {"target_id": target_id})

    def observed_events(
        self,
        target_id: str | None,
        kind: str,
        *,
        limit: int = 100,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Consola o red observadas por el host.

        Es observación, no mutación: no toma lease y sigue disponible mientras
        el usuario tiene el control (§7). El host devuelve los eventos crudos
        ya filtrados por su allowlist; darles forma es del manager, para que
        las dos rutas produzcan lo mismo.
        """
        operation = "page.consoleEvents" if kind == "console" else "page.networkEvents"
        result = self._request(
            operation,
            {"limit": int(limit)},
            target_id=target_id,
            cancelled=cancelled,
        )
        events = result.get("events")
        return (
            [event for event in events if isinstance(event, dict)]
            if isinstance(events, list)
            else []
        )

    def cookies(
        self,
        target_id: str | None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Cookies de la partición de este contexto (§6.3).

        El host **no devuelve los valores**: el contrato de la herramienta ya
        los redacta, y pasearlos por el broker sería mover una credencial sin
        que nadie la necesite. La forma es la de `Network.getCookies` para que
        el manager no distinga de dónde vino.
        """
        del target_id  # Las cookies son del contexto, no de una página.
        return self._request("context.cookies", {}, cancelled=cancelled)

    def set_cookie(
        self,
        target_id: str | None,
        name: str,
        value: str,
        url: str | None = None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        del target_id
        params: dict[str, Any] = {"name": name, "value": value}
        if url:
            params["url"] = url
        return self._mutating_request("context.setCookie", params, cancelled=cancelled)

    def close_page(self, target_id: str) -> dict[str, Any]:
        return self._mutating_request("context.closePage", {}, target_id=target_id)

    def set_viewport(
        self, width: int | None, *, cancelled: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """El ancho de la página, aparte del ancho del panel (#44b).

        La página se maqueta a ese ancho y el panel la recorre en horizontal;
        clics y capturas siguen en coordenadas de la página.
        """
        result = self._mutating_request(
            "context.setViewport", {"width": width}, cancelled=cancelled
        )
        self._viewport_width = width
        return dict(result)

    # -- operaciones -------------------------------------------------------

    def send(
        self,
        target_id: str | None,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        domain: str | None = None,
        timeout_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if method in _NO_OP:
            return {}
        if method in _NOT_YET:
            raise _unsupported(
                f"{_NOT_YET[method]} todavía no está implementado en el browser del escritorio; "
                "usa el backend externo para esta operación"
            )
        operation = _OPERATIONS.get(method)
        if operation is None:
            # Fail-closed: un método nuevo en `manager.py` no llega al host por
            # el hecho de existir. Aparece aquí o no viaja.
            raise _unsupported(f"{method} is not an allowed desktop browser operation")
        del domain  # El host mantiene sus propios dominios habilitados.
        if operation in _MUTATING:
            return self._mutating_request(
                operation,
                dict(params or {}),
                target_id=target_id,
                timeout_s=timeout_s,
                cancelled=cancelled,
            )
        return self._request(
            operation,
            dict(params or {}),
            target_id=target_id,
            timeout_s=timeout_s,
            cancelled=cancelled,
        )

    def close(self) -> dict[str, Any]:
        """Suelta el contexto en el host. Idempotente y sin levantar errores.

        Cerrar una sesión no debe fallar porque el host ya no esté: si se fue,
        el contexto se fue con él.
        """
        if self._closed:
            return {"closed": True}
        self._closed = True

        # Se avisa al host en segundo plano y se vuelve enseguida. Cerrar una
        # sesión se despacha en el loop de stdio, y ahí una espera al host no
        # se resuelve nunca: su respuesta necesita ese mismo loop (§5.4).
        #
        # Que sea sin esperar no pierde nada: si el host está, dispone el
        # contexto; si no está, no hay nada que disponer.
        def notify_host() -> None:
            with contextlib.suppress(Exception):
                self._request("context.close", {}, timeout_s=5.0)

        threading.Thread(target=notify_host, name="browser-context-close", daemon=True).start()
        return {"closed": True}

    # -- internos ----------------------------------------------------------

    def _mutating_request(
        self,
        operation: str,
        params: dict[str, Any],
        *,
        target_id: str | None = None,
        timeout_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Ejecuta una mutación y conserva su lease si la entrega es incierta."""
        from rinari.browser.manager import BrowserError

        state = getattr(self._scope, "lease_state", None)
        owns_state = state is None
        if owns_state:
            state = _MutationLease(self, self._take_lease(operation, cancelled))
        hold = state.hold()
        try:
            return self._request(
                operation,
                params,
                target_id=target_id,
                timeout_s=timeout_s,
                cancelled=cancelled,
                on_settled=hold.settled,
            )
        except BrowserError as exc:
            if exc.uncertain:
                hold.abandon()
            raise
        finally:
            if owns_state:
                state.close()

    def _request(
        self,
        operation: str,
        params: dict[str, Any],
        *,
        target_id: str | None = None,
        timeout_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        on_settled: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from rinari.browser.manager import BrowserError

        # Un contexto dispuesto no revive por recibir una petición atrasada.
        # La comprobación va antes de emitir para que tampoco lo recree el host
        # al resolver la sesión (§5.3).
        if self._closed and operation != "context.close":
            raise BrowserError(
                "BROWSER_DISCONNECTED",
                "this browser context was already disposed; reopening is an explicit action",
            )

        try:
            return self._bridge.request(
                operation,
                params,
                session_id=self._session_id,
                context_id=self._context_id,
                target_id=target_id,
                timeout_s=timeout_s,
                cancelled=cancelled,
                on_settled=on_settled,
            )
        except HostUnavailable as exc:
            # Nunca se emitió: repetirla es seguro.
            raise BrowserError("BROWSER_DISCONNECTED", str(exc)) from exc
        except HostOperationError as exc:
            # La incertidumbre sólo importa si la operación cambia la página.
            # Una lectura que expiró se puede repetir sin consecuencias; un
            # click, no: pudo haberse aplicado (§5.4).
            uncertain = exc.outcome == "outcome_unknown" and operation in _MUTATING
            raise BrowserError(
                exc.code,
                f"{exc.message} — no se sabe si la operación llegó a aplicarse; "
                "vuelve a observar la página antes de actuar"
                if uncertain
                else exc.message,
                retryable=exc.retryable and not uncertain,
                uncertain=uncertain,
            ) from exc


def _unsupported(message: str) -> Exception:
    from rinari.browser.manager import BrowserError

    return BrowserError(UNSUPPORTED, message)


def _invalid(message: str) -> Exception:
    from rinari.browser.manager import BrowserError

    return BrowserError("INVALID_ARGUMENT", message)


def _conflict(message: str) -> Exception:
    from rinari.browser.manager import BrowserError

    return BrowserError("BROWSER_CONTROL_CONFLICT", message)
