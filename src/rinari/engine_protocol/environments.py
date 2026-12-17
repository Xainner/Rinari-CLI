"""Where an Engine lives and who hosts it (plan «Entornos», E1).

An *environment* is an Engine with its data folder: this computer, a server,
another PC. Its identity travels in the hello:

- ``id``: the random identifier of ``<home>/home-id`` (unlike ``home_id``,
  the digest of the folder's path, which two servers with ``/root/.rinari``
  share);
- ``name``: what the owner calls it, the machine's name until renamed;
- ``public_key``: the environment's X25519 key. The private half lives in the
  credential store and never leaves the Engine; another environment uses the
  public one to send it a secret only it can open.

The *host* is the program that started the Engine (the desktop app, the
Gateway, a terminal). It declares what it has at hand (``host.declare``) and
updates it live; the Engine uses that to say concretely what it cannot do
here and where it can, instead of failing blind.

Every message can carry ``via``: the window it came from (the desktop app, the
phone, the web, Telegram, WhatsApp, Discord) and the device. The host sets
it; the Engine stores it with the message and shows it in the turn's events.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.shared.paths import home_identifier, previous_home_identifiers, renew_home_identifier

#: Non-secret file with the environment's name and public key.
ENVIRONMENT_FILE = "environment.json"
#: Credential slot of the environment's private key (base64, raw X25519).
PRIVATE_KEY_SECRET = "environment/private-key"
KEY_ALGORITHM = "x25519"
MAX_NAME = 64

HOST_KINDS = ("desktop", "gateway", "cli")
#: Where a message can come from. A phone is always a window, never a host.
WINDOWS = ("desktop", "mobile", "web", "telegram", "whatsapp", "discord")
#: The chats a host can deliver to.
CHANNELS = ("telegram", "whatsapp", "discord")
MAX_LABEL = 128
#: Other environments a host can reach for an errand (plan «Entornos», E6a).
MAX_ENVIRONMENTS = 32


def _clean_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())[:MAX_NAME]
    return name or None


def _machine_name() -> str:
    with contextlib.suppress(OSError):
        name = _clean_name(socket.gethostname())
        if name:
            return name
    return "Rinari"


class EnvironmentIdentity:
    """The environment's id, name and key pair, created on first use."""

    def __init__(self, home: Path, credentials: Any) -> None:
        self._home = Path(home)
        self._credentials = credentials
        self._lock = threading.Lock()

    @property
    def _file(self) -> Path:
        return self._home / ENVIRONMENT_FILE

    def _read(self) -> dict[str, Any]:
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        return {}

    def _write(self, data: dict[str, Any]) -> None:
        self._home.mkdir(parents=True, exist_ok=True)
        temporary = self._file.with_name(f"{ENVIRONMENT_FILE}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, self._file)

    def _new_key_pair(self) -> tuple[str, str]:
        """Create the pair, keep the private half as a secret; return (public key, secret ref)."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        key = X25519PrivateKey.generate()
        private = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        public = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        ref = self._credentials.store_secret(
            PRIVATE_KEY_SECRET, base64.b64encode(private).decode("ascii")
        )
        encoded = base64.urlsafe_b64encode(public).decode("ascii").rstrip("=")
        return f"{KEY_ALGORITHM}:{encoded}", ref

    def _has_private_half(self, data: dict[str, Any]) -> bool:
        """Whether this machine holds the private half of the stored public key.

        A data folder copied to another machine brings environment.json but
        not the OS credential store: it would present the same id and public
        key without being able to open anything. Then the pair is created
        again (the id stays), and a Gateway sees a different key for that id.
        """
        ref = data.get("key_ref")
        if not isinstance(ref, str) or not ref:
            return False
        try:
            return bool(self._credentials.exists(ref))
        except Exception:  # the backend that held it is not available here
            return False

    def describe(self) -> dict[str, Any]:
        """``{id, name, name_set, public_key, direct}``; the pair is created the first time.

        ``direct``: the owner lets Presencia, living on a server, use this
        computer directly (idea-presencia §7.2, RC-17). Off until turned on.
        """
        with self._lock:
            data = self._read()
            public_key = data.get("public_key")
            stored = isinstance(public_key, str) and public_key.startswith(f"{KEY_ALGORITHM}:")
            if not stored or not self._has_private_half(data):
                try:
                    public_key, ref = self._new_key_pair()
                except Exception:  # a home without a usable credential store
                    public_key = None
                else:
                    data["public_key"] = public_key
                    data["key_ref"] = ref
                    with contextlib.suppress(OSError):
                        self._write(data)
            return {
                "id": home_identifier(self._home),
                "name": _clean_name(data.get("name")) or _machine_name(),
                "name_set": _clean_name(data.get("name")) is not None,
                "public_key": public_key,
                "direct": data.get("direct") is True,
            }

    def private_key(self) -> bytes | None:
        """The raw private half of this environment's key, to open a secret sealed
        for it (E7c). Never sent anywhere; ``None`` without a usable store."""
        self.describe()  # creates or recreates the pair if it is missing
        with self._lock:
            ref = self._read().get("key_ref")
            if not isinstance(ref, str) or not ref:
                return None
            try:
                raw = base64.b64decode(self._credentials.resolve(ref))
            except Exception:
                return None
        return raw if len(raw) == 32 else None

    def renew(self) -> dict[str, Any]:
        """A new id and key pair for this environment; the name and secrets stay.

        A Gateway asks for it when the same id reaches it from two machines (a
        copied data folder, plan «Entornos» D1). The old id is put on record
        before the new one is published, so the OS credential store keeps
        resolving what was saved under it.
        """
        with self._lock:
            renew_home_identifier(self._home)
            rescope = getattr(self._credentials, "rescope", None)
            if callable(rescope):
                rescope(home_identifier(self._home), previous_home_identifiers(self._home))
            data = self._read()
            data.pop("public_key", None)
            data.pop("key_ref", None)
            self._write(data)
        return self.describe()

    def rename(self, name: Any) -> dict[str, Any]:
        """A new name, or ``None`` to go back to the machine's name."""
        if name is not None and _clean_name(name) is None:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Param 'name' must be a non-empty string of at most {MAX_NAME}."
            )
        with self._lock:
            data = self._read()
            if name is None:
                data.pop("name", None)
            else:
                data["name"] = _clean_name(name)
            try:
                self._write(data)
            except OSError as exc:
                raise EngineProtocolError(
                    INVALID_PARAMS, f"Could not save the environment's name: {exc}"
                ) from exc
        return self.describe()

    def set_direct(self, value: Any) -> dict[str, Any]:
        """Whether Presencia, living on a server, may use this computer directly."""
        if not isinstance(value, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'direct' must be a boolean.")
        with self._lock:
            data = self._read()
            if value:
                data["direct"] = True
            else:
                data.pop("direct", None)
            try:
                self._write(data)
            except OSError as exc:
                raise EngineProtocolError(
                    INVALID_PARAMS, f"Could not save the environment's settings: {exc}"
                ) from exc
        return self.describe()


# -- the host ----------------------------------------------------------------------


def _channel_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(item not in CHANNELS for item in value):
        raise EngineProtocolError(
            INVALID_PARAMS, f"Param {field!r} must be a list of {', '.join(CHANNELS)}."
        )
    return sorted(set(value))


def parse_host(params: dict[str, Any]) -> dict[str, Any]:
    """Validate ``host.declare``: what the host is and has at hand.

    ``server`` is the Rinari server this host is linked to (a desktop
    linked to its Gateway), with whether it is reachable now and the chats
    it has. A Gateway declares its own ``channels`` and no server.
    """
    kind = params.get("kind")
    if kind not in HOST_KINDS:
        raise EngineProtocolError(
            INVALID_PARAMS, f"Param 'kind' must be one of {', '.join(HOST_KINDS)}."
        )
    name = params.get("name")
    if name is not None and _clean_name(name) is None:
        raise EngineProtocolError(INVALID_PARAMS, "Param 'name' must be a non-empty string.")
    server = params.get("server")
    if server is not None:
        if not isinstance(server, dict) or _clean_name(server.get("name")) is None:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'server' must be {name, online, channels?} or null."
            )
        if not isinstance(server.get("online"), bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'server.online' must be a boolean.")
        server = {
            "name": _clean_name(server["name"]),
            "online": server["online"],
            "channels": _channel_list(server.get("channels"), "server.channels"),
        }
    browser = params.get("browser", False)
    if not isinstance(browser, bool):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'browser' must be a boolean.")
    return {
        "kind": kind,
        "name": _clean_name(name),
        "channels": _channel_list(params.get("channels"), "channels"),
        "server": server,
        "browser": browser,
        "environments": _environment_list(params.get("environments")),
    }


def _environment_list(value: Any) -> list[dict[str, Any]]:
    """The other environments the host reaches: ``[{id, name, online, direct?}]``.

    ``id`` is the environment's own id (its ``environment.id``); the host
    routes an errand by it. ``direct``: that environment lets Presencia use
    it directly from here (environment.use). This Engine is never in the list.
    """
    if value is None:
        return []
    shape = "Param 'environments' must be a list of {id, name, online, direct?}."
    if not isinstance(value, list) or len(value) > MAX_ENVIRONMENTS:
        raise EngineProtocolError(INVALID_PARAMS, shape)
    seen: set[str] = set()
    environments: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {"id", "name", "online", "direct"}:
            raise EngineProtocolError(INVALID_PARAMS, shape)
        env_id, name = item.get("id"), _clean_name(item.get("name"))
        if not isinstance(env_id, str) or not 1 <= len(env_id) <= MAX_LABEL or name is None:
            raise EngineProtocolError(INVALID_PARAMS, shape)
        if not isinstance(item.get("online"), bool) or env_id in seen:
            raise EngineProtocolError(INVALID_PARAMS, shape)
        if not isinstance(item.get("direct", False), bool):
            raise EngineProtocolError(INVALID_PARAMS, shape)
        seen.add(env_id)
        entry = {"id": env_id, "name": name, "online": item["online"]}
        if item.get("direct") is True:
            entry["direct"] = True
        environments.append(entry)
    return environments


class HostState:
    """What the host declared last; an undeclared host has nothing at hand."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._host: dict[str, Any] | None = None

    def declare(self, params: dict[str, Any]) -> dict[str, Any]:
        host = parse_host(params)
        with self._lock:
            self._host = host
        return dict(host)

    def get(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._host) if self._host is not None else None

    @property
    def kind(self) -> str | None:
        host = self.get()
        return host["kind"] if host else None

    def environments(self) -> list[dict[str, Any]]:
        """The other environments the host reaches for an errand, as declared."""
        host = self.get()
        return [dict(item) for item in (host or {}).get("environments") or []]

    def environment(self, ref: str) -> dict[str, Any] | None:
        """One of them by id or by name (names compare without case)."""
        wanted = " ".join(str(ref or "").split()).casefold()
        if not wanted:
            return None
        for item in self.environments():
            if item["id"].casefold() == wanted or item["name"].casefold() == wanted:
                return item
        return None

    def delivery(self) -> dict[str, Any]:
        """Whether a conversation can reach the owner's chats, and which.

        ``{available, channels, reason?, server?}``: ``reason`` is
        ``no_server`` (no server linked), ``server_offline`` or
        ``no_channels`` (the server has none set up).
        """
        host = self.get()
        if host is None:
            return {"available": False, "channels": [], "reason": "no_server"}
        if host["kind"] == "gateway":
            channels = host["channels"]
            if not channels:
                return {"available": False, "channels": [], "reason": "no_channels"}
            return {"available": True, "channels": channels}
        server = host["server"]
        if server is None:
            return {"available": False, "channels": [], "reason": "no_server"}
        if not server["online"]:
            return {
                "available": False,
                "channels": server["channels"],
                "reason": "server_offline",
                "server": server["name"],
            }
        if not server["channels"]:
            return {
                "available": False,
                "channels": [],
                "reason": "no_channels",
                "server": server["name"],
            }
        return {"available": True, "channels": server["channels"], "server": server["name"]}


# -- where a message came from -----------------------------------------------------


def parse_via(value: Any) -> dict[str, Any] | None:
    """``{window, device?, label?}`` set by the host, or ``None``."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("window") not in WINDOWS:
        raise EngineProtocolError(
            INVALID_PARAMS,
            f"Param 'via' must be {{window, device?, label?}} with window one of "
            f"{', '.join(WINDOWS)}.",
        )
    unknown = set(value) - {"window", "device", "label"}
    if unknown:
        raise EngineProtocolError(
            INVALID_PARAMS, f"Param 'via' has unknown fields: {', '.join(sorted(unknown))}."
        )
    via: dict[str, Any] = {"window": value["window"]}
    for key in ("device", "label"):
        item = value.get(key)
        if item is None:
            continue
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_LABEL:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Param 'via.{key}' must be a string of at most {MAX_LABEL}."
            )
        via[key] = item.strip()
    return via


def with_via(origin: dict[str, Any] | None, via: dict[str, Any] | None) -> dict[str, Any] | None:
    """A message's origin with the window it came from (unchanged without one)."""
    if via is None:
        return origin
    return {**(origin or {"kind": "user"}), "via": dict(via)}


# -- what belongs to a place, said where it is asked for ---------------------------


def place_hint(host: Any, feature: str) -> str:
    """Where `feature` can be had, given who hosts this Engine (one sentence).

    The Engine says what is missing and where it exists instead of sending the
    owner to a screen that is not there (a server has no Settings → Dictation).
    """
    kind = getattr(host, "kind", None) if host is not None else None
    if feature == "speech":
        if kind == "gateway":
            return (
                "This conversation lives on a Rinari server: whoever runs the server installs "
                "the speech model and ffmpeg there (not in the app's Settings); tell the owner."
            )
        if kind == "cli":
            return "Install them on the computer this Engine runs on; tell the owner."
        return "The owner can install it in Settings → Dictation; tell them."
    if feature == "browser":
        if kind == "gateway":
            return (
                " The integrated browser only exists on a computer with the Rinari app open; "
                "this conversation lives on a Rinari server."
            )
        if kind == "cli":
            return " The integrated browser only exists in the Rinari app."
        return ""
    return ""
