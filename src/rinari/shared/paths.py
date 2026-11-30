"""Resolution of the Rinari home directory and its standard layout.

$HOME itself is never an implicit workspace; only the dedicated
config dir under it is Rinari state.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from rinari.shared.errors import HomeIdUnavailableError, LockTimeoutError
from rinari.shared.locking import file_lock

ENV_HOME = "RINARI_HOME"

#: Archivo con el identificador estable del home (namespacea las credenciales
#: del sistema para que un home no pueda tocar las de otro).
HOME_ID_FILE = "home-id"

#: Lock que serializa la publicación del identificador entre procesos.
HOME_ID_LOCK_FILE = "home-id.lock"

#: Los identificadores que el home tuvo antes de renovarlo, uno por línea. Las
#: credenciales del sistema guardadas bajo ellos se siguen leyendo (plan
#: «Entornos», D1).
HOME_ID_PREVIOUS_FILE = "home-id.previous"

#: Segundos de espera si otro proceso está publicando el identificador.
HOME_ID_LOCK_TIMEOUT = 5.0


def _read_home_id(path: Path) -> str | None:
    """Lee el identificador publicado, si ya existe y está completo."""
    with contextlib.suppress(OSError):
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    return None


def _fallback_identifier(root: Path) -> str:
    """Identifier determinista cuando el archivo no puede persistirse."""
    return hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()[:16]


def _publish_home_id(root: Path, path: Path, value: str) -> bool:
    """Publica el identificador completo con un reemplazo atómico.

    Nunca se ve el archivo a medio escribir: o no existe, o tiene el id entero.
    Un creador interrumpido deja a lo sumo un temporal, que se limpia.
    """
    temporary = root / f"{HOME_ID_FILE}.{uuid4().hex}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        return False


def home_identifier(root: Path) -> str:
    """Identificador estable del home, publicado una sola vez y completo.

    La creación se serializa con un lock y el contenido se publica con un
    reemplazo atómico, así que ningún proceso puede observar un id distinto
    para el mismo home: quien llega segundo espera y lee el valor ganador.
    Si la espera vence, se propaga un error reintentable en vez de inventar un
    identificador alternativo; sólo si el home no admite escritura se usa un
    hash determinista de la ruta.
    """
    root = Path(root)
    path = root / HOME_ID_FILE
    existing = _read_home_id(path)
    if existing:
        return existing

    with contextlib.suppress(OSError):
        root.mkdir(parents=True, exist_ok=True)

    try:
        with file_lock(root / HOME_ID_LOCK_FILE, timeout=HOME_ID_LOCK_TIMEOUT):
            # Dentro del lock: otro pudo publicarlo mientras esperábamos.
            existing = _read_home_id(path)
            if existing:
                return existing
            candidate = uuid4().hex[:16]
            if not _publish_home_id(root, path, candidate):
                return _fallback_identifier(root)
            return _read_home_id(path) or _fallback_identifier(root)
    except LockTimeoutError:
        raise HomeIdUnavailableError(
            f"Another process is publishing {HOME_ID_FILE} for {root}",
            hint="Retry in a moment; the identifier must be the same for every process.",
        ) from None
    except OSError:
        # Home sin permiso de escritura: identificador determinista y estable.
        return _fallback_identifier(root)


def previous_home_identifiers(root: Path) -> tuple[str, ...]:
    """Los identificadores anteriores del home, del más viejo al más reciente."""
    seen: list[str] = []
    with contextlib.suppress(OSError):
        text = (Path(root) / HOME_ID_PREVIOUS_FILE).read_text(encoding="utf-8")
        for line in text.splitlines():
            value = line.strip()
            if value and value not in seen:
                seen.append(value)
    return tuple(seen)


def renew_home_identifier(root: Path) -> tuple[str, str]:
    """Da al home un identificador nuevo y devuelve ``(anterior, nuevo)``.

    Lo pide un Gateway que ve el mismo entorno desde dos máquinas (una carpeta
    de datos clonada). El anterior queda primero en ``home-id.previous``, para
    que las credenciales del sistema guardadas bajo él se sigan resolviendo; el
    nuevo se publica al final, con el mismo reemplazo atómico de siempre.
    """
    root = Path(root)
    path = root / HOME_ID_FILE
    try:
        with file_lock(root / HOME_ID_LOCK_FILE, timeout=HOME_ID_LOCK_TIMEOUT):
            previous = _read_home_id(path) or _fallback_identifier(root)
            known = list(previous_home_identifiers(root))
            if previous not in known:
                known.append(previous)
                listing = root / f"{HOME_ID_PREVIOUS_FILE}.{uuid4().hex}.tmp"
                try:
                    listing.write_text("".join(f"{value}\n" for value in known), encoding="utf-8")
                    os.replace(listing, root / HOME_ID_PREVIOUS_FILE)
                except OSError:
                    with contextlib.suppress(OSError):
                        listing.unlink()
                    raise
            fresh = uuid4().hex[:16]
            if not _publish_home_id(root, path, fresh):
                raise OSError(f"could not publish {HOME_ID_FILE} in {root}")
            return previous, fresh
    except LockTimeoutError:
        raise HomeIdUnavailableError(
            f"Another process is publishing {HOME_ID_FILE} for {root}",
            hint="Retry in a moment; the identifier must be the same for every process.",
        ) from None


_STANDARD_DIRS = (
    "profiles",
    "policies",
    "skills",
    "agents",
    "plugins",
    "memory",
    "sessions",
    "artifacts",
    "cache",
    "logs",
    "credentials",
)


@dataclass(frozen=True, slots=True)
class HomeLayout:
    root: Path

    @property
    def config_file(self) -> Path:
        return self.root / "config.toml"

    @property
    def soul_file(self) -> Path:
        return self.root / "soul.md"

    @property
    def constitution_file(self) -> Path:
        return self.root / "constitution.md"

    @property
    def state_db(self) -> Path:
        return self.root / "state.db"

    @property
    def credentials_dir(self) -> Path:
        return self.root / "credentials"

    @property
    def credentials_lock(self) -> Path:
        """Lock entre procesos para mutaciones del vault de credenciales."""
        return self.root / "credentials.lock"

    @property
    def artifacts_dir(self) -> Path:
        return self.root / "artifacts"

    def dir(self, name: str) -> Path:
        return self.root / name


def resolve_home(explicit: str | os.PathLike[str] | None = None) -> Path:
    base = explicit if explicit is not None else os.environ.get(ENV_HOME)
    if base:
        return Path(base).expanduser()
    return Path.home() / ".rinari"


def layout_for(root: str | os.PathLike[str]) -> HomeLayout:
    return HomeLayout(root=Path(root).expanduser().resolve())


def ensure_layout(root: Path) -> HomeLayout:
    root.mkdir(parents=True, exist_ok=True)
    for name in _STANDARD_DIRS:
        (root / name).mkdir(parents=True, exist_ok=True)
    return HomeLayout(root=root)
