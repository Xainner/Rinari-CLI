"""McpService: server registry + connection cache + tool normalization.

Application-level facade over the `mcp_servers` table and the McpClient.
Connections live in the process (the Engine's, shared by every session) and
are made in the background, in parallel, without ever making a turn wait
(plan de conectores, C2); `disconnect` drops one. Each server has a state
(`connecting`, `connected`, `reauth_required`, `error` with its hint,
`disabled`, or `idle` before anything was tried) and an event when it
changes. Project-scope servers require project trust before any connection.

A tool call carries the turn's cancellation: cancelling stops its wait (for
the answer, or for the server to connect) at once. A cancelled call is not a
failure of the server: its state, health and connection stay as they were.

Transports: `stdio` (subprocess) and `http` (Streamable HTTP, remote).
Configuration and secret handling live in `config.py`: literal secrets
(bearer tokens, secret headers, stdio env values) go to the CredentialStore
under `mcp/<server id>/<slot>`; the row keeps only references, so no secret
ever lands in the state DB (AGENTS.md 10), a view or a log line.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import threading
import time
import weakref
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.application.context import AppContext
from rinari.application.credentials import CredentialStore
from rinari.shared.clock import now_iso
from rinari.shared.errors import RinariError
from rinari.trust import TrustService

from . import oauth
from . import permissions as tool_permissions
from .adapter import (
    apart,
    left_out,
    left_out_note,
    mcp_tool_definitions,
    server_groups,
    with_permissions,
)
from .client import TOOLS_LIST_CHANGED, McpClient, McpError, McpToolInfo, missing_note
from .config import (
    AUTH_BEARER,
    AUTH_OAUTH,
    DEFAULT_TIMEOUT_S,
    TRANSPORT_HTTP,
    TRANSPORT_STDIO,
    TRANSPORTS,
    McpConfigError,
    SecretSlot,
    ServerDraft,
    apply_patch,
    config_from_draft,
    config_refs,
    draft_from_row,
    draft_view,
    is_owned_ref,
    slot_key,
    stored_config,
    validate_draft,
)
from .http_transport import StreamableHttpTransport
from .resources import resource_tools
from .transport import (
    CANCEL_POLL_S,
    InProcessTransport,
    McpTransport,
    StdioTransport,
    is_cancelled,
)

# Kept for compatibility with callers of the original (misspelled) name.
TRANSPORT_STDLIO = TRANSPORT_STDIO
#: Upper bound for one `test`/`probe` exchange, whatever the server timeout.
TEST_TIMEOUT_CAP_S = 30.0
#: config_json key: the server's results are the owner's own content.
OWN_CONTENT_KEY = "own_content"


def _now(ctx: AppContext) -> str:
    return now_iso(ctx.clock)


MAX_LOG_ENTRIES = 100

#: Hint keys by failure code when the transport gave none (docs/commands.md).
_HINTS = {
    "MCP_AUTH_REJECTED": "check_credentials",
    "MCP_UNREACHABLE": "check_url_or_network",
    "MCP_TLS": "check_tls_certificate",
    "MCP_TIMEOUT": "server_slow_or_unresponsive",
    "MCP_NOT_FOUND": "check_endpoint_path",
    "MCP_SPAWN_FAILED": "check_command_installed",
    "MCP_PROTOCOL": "not_an_mcp_endpoint",
    "MCP_HTTP_ERROR": "server_error",
    "MCP_TRANSPORT_UNSUPPORTED": "legacy_sse_unsupported",
    "MCP_SECRET_MISSING": "secret_missing",
    "MCP_SESSION_EXPIRED": "session_expired",
    "MCP_DEPENDENCY": "server_exited",
}

#: Connection states of a server (C2). `idle`: enabled and not tried yet (a
#: project server waiting for its trusted project, or the CLI before first use).
STATUS_IDLE = "idle"
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_REAUTH = "reauth_required"
STATUS_ERROR = "error"
STATUS_DISABLED = "disabled"
# A project server saved without its folder: whose it is cannot be told.
UNBOUND_CODE = "MCP_PROJECT_UNKNOWN"
UNBOUND_HINT = "project_unknown"


def unbound(row: Mapping[str, Any]) -> bool:
    return row.get("scope") == "project" and not row.get("project_root")


def unbound_message(name: str) -> str:
    return (
        f"server {name} was saved without its project's folder, so it is offered nowhere. "
        f"Add it again from that folder (`rinari mcp add {name} --scope project ...`), "
        f"or remove it (`rinari mcp remove {name} --scope project`)."
    )


STATUSES = (
    STATUS_IDLE,
    STATUS_CONNECTING,
    STATUS_CONNECTED,
    STATUS_REAUTH,
    STATUS_ERROR,
    STATUS_DISABLED,
)
#: The renewal of a sign-in failed (C1): only the owner can fix it.
_REAUTH_HINTS = frozenset({"reauth_required"})
#: Failures waiting cannot fix: the owner has to change something first.
_OWNER_ACTION_HINTS = frozenset(
    {
        "oauth_required",
        "check_credentials",
        "secret_missing",
        "check_command_installed",
        "check_endpoint_path",
        "check_tls_certificate",
        "not_an_mcp_endpoint",
        "legacy_sse_unsupported",
        "initialize_rejected",
        UNBOUND_HINT,
    }
)
#: Growing wait between attempts at a failed server: 2, 4, 8… up to 5 min.
RETRY_BASE_S = 2.0
RETRY_MAX_S = 300.0
#: Timer retries before the Engine waits for a call or «Reconectar».
MAX_AUTO_RETRIES = 6
#: Tries at a list of tools that its connected server fails to give.
MAX_LIST_TRIES = 3
#: A list read longer ago than this is asked for again when a call is refused.
LIST_IS_OLD_S = 60.0
#: Conversations whose schemas are remembered, the last ones used.
MAX_READERS = 256
#: Margin over the server's timeouts when a call joins an attempt in flight.
_JOIN_MARGIN_S = 5.0


@dataclass
class _ServerState:
    status: str = STATUS_IDLE
    error: McpError | None = None
    changed_at: str | None = None
    # ToolDefinitions of the last `tools/list`; kept while it reconnects.
    tools: list | None = None
    # What that list was: `connection.catalog` of the views (`_read_tools`).
    catalog: dict[str, Any] | None = None
    resources: bool = False
    scope: str = "global"
    # The project folder a project-scope server belongs to ("" = any trusted one).
    root: str = ""
    # Rinari Agency (connectors C8): "agent:ID" when the account belongs to an
    # agent, seen only by that agent's conversations ("" = everyone's).
    owner: str = ""
    # The saved configuration it was last started with (`_saved_as`): another
    # process may edit the row.
    saved: str = ""
    project: Path | None = None
    # Failed attempts in a row, and when the next one may run (monotonic).
    attempts: int = 0
    retry_at: float | None = None
    timer: threading.Timer | None = None
    # Set when the attempt in flight ends; None when none runs.
    attempt: threading.Event | None = None
    # The list of tools is read again while calls run: how many times it was
    # asked for and the newest of them answered (an answer that comes after a
    # newer one is dropped), and when that was (monotonic), None while it is
    # being read.
    lists_asked: int = 0
    list_answered: int = 0
    list_read_at: float | None = None
    # Bumped by disconnect/reconfigure: an older attempt's result is dropped.
    generation: int = 0
    # What the server says it is for (`serverInfo`, `instructions`) at its
    # last connection; kept while it reconnects (C6: the model's index).
    about: dict[str, str] | None = None


class _Follower:
    """A registry that receives the live servers' tools (a turn's runtime)."""

    __slots__ = ("__weakref__", "agent", "allowed", "given", "project", "registry")

    def __init__(
        self,
        registry: Any,
        project: Path | None,
        allowed: frozenset[str] | None = None,
        agent: str | None = None,
        given: dict[str, str] | None = None,
    ) -> None:
        self.registry = registry
        self.project = project
        # Rinari Agency: the connectors an agent's conversation may use
        # (None = no agent, every visible server) and the agent's id.
        self.allowed = allowed
        self.agent = agent
        # A sub-agent's copy of its parent's registry: the only tools it may
        # have, each with its server.
        self.given = given


def _unavailable(name: str, state: _ServerState, now: float, *, stopped: bool) -> McpError:
    """The stored failure, said without waiting for another timeout."""
    error = state.error
    wait = max(0, round((state.retry_at or now) - now))
    reason = error.message if error is not None else "not connected"
    again = (
        f"Rinari stopped trying to connect it after {state.attempts} attempts. The owner can "
        "reconnect it in Settings → Connectors, and a call to one of its tools tries again "
        f"after {wait}s"
        if stopped
        else f"it is retried in {wait}s or when the owner reconnects it"
    )
    return McpError(
        error.code if error is not None else "MCP_NOT_CONNECTED",
        f"MCP server {name} is unavailable ({reason}); {again}",
        retryable=True,
        http_status=error.http_status if error is not None else None,
        hint=(error.hint or _HINTS.get(error.code)) if error is not None else None,
    )


def _plain(exc: McpError, name: str) -> McpError:
    """A failed sign-in renewal said so the model tells the owner (C6)."""
    if (exc.hint or "") not in _REAUTH_HINTS:
        return exc
    return McpError(
        exc.code,
        f"MCP server {name}: {exc.message.rstrip('.')}. Its sign-in has to be renewed in "
        "Settings → Connectors (Reconnect); tell the owner instead of trying another way.",
        http_status=exc.http_status,
        hint=exc.hint,
    )


def _with_resources(client: McpClient, name: str) -> McpClient:
    if "resources" not in (client.capabilities or {}):
        raise McpError(
            "MCP_NOT_FOUND", f"server {name} does not offer resources", hint="no_resources"
        )
    return client


def _about(client: McpClient) -> dict[str, str]:
    """`serverInfo.description`/`title` and `instructions`, as the server sent them."""
    info = client.server_info or {}
    about = {
        key: info[key]
        for key in ("description", "title")
        if isinstance(info.get(key), str) and info[key].strip()
    }
    note = getattr(client, "instructions", None)
    if isinstance(note, str) and note.strip():
        about["instructions"] = note
    return about


def owned_by(owner: str, tags: Any) -> bool:
    """Whether an account's owner is one of a conversation's owner tags.

    `tags` is one tag ("agent:ID"), several (a post: the agent's and its
    team's) or None.
    """
    if not owner or not tags:
        return False
    if isinstance(tags, str):
        return owner == tags
    return owner in tags


class McpService:
    def __init__(
        self,
        ctx: AppContext,
        trust: TrustService,
        credentials: CredentialStore | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._ctx = ctx
        self._trust = trust
        self._credentials = credentials or CredentialStore(ctx.layout)
        self._env: Mapping[str, str] = env if env is not None else os.environ
        self._clients: dict[str, McpClient] = {}
        self._logs: list[dict] = []
        # Connection state (C2). One lock for states, clients and followers;
        # no I/O runs while it is held.
        self._lock = threading.RLock()
        self._states: dict[str, _ServerState] = {}
        # Whether each project folder is trusted, checked outside the lock
        # (`_check_trust`: git runs) and read under it by `_visible`.
        self._trust_seen: dict[str, bool] = {}
        self._followers: weakref.WeakSet[_Follower] = weakref.WeakSet()
        # Connections whose changed tools somebody is reading (`_read_changes`).
        self._reading: set[McpClient] = set()
        # What each conversation read of the tools (`schemas_read`), the last used last.
        self._readers: dict[str, dict[str, tuple[str, str]]] = {}
        # Rinari Agency: (allowed connectors, agent id) of a conversation, set by
        # the services; None means no conversation is an agent's.
        self.scope_of: Any = None
        self._outbox: list[str] = []
        # Timers retry failed servers only in a serving Engine (start_background).
        self._autoconnect = False
        self._monotonic: Callable[[], float] = time.monotonic
        #: `on_status(view)` when a server's state changes (the Engine's event).
        self.on_status: Callable[[dict[str, Any]], None] | None = None

    def _log_entry(self, name: str, level: str, message: str) -> None:
        # Messages come from McpError/TransportError texts, which never carry
        # header values, tokens or query strings (http_transport.safe_url).
        with self._lock:
            self._logs.append(
                {"at": _now(self._ctx), "server": name, "level": level, "message": message}
            )
            if len(self._logs) > MAX_LOG_ENTRIES:
                del self._logs[: len(self._logs) - MAX_LOG_ENTRIES]

    # -- registry -------------------------------------------------------------

    def add(
        self,
        name: str,
        command: list[str] | None = None,
        *,
        scope: str = "global",
        env_refs: dict[str, str] | None = None,
        transport: str | None = None,
        url: str | None = None,
        env: dict[str, Any] | None = None,
        auth: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        project_root: str | Path | None = None,
        owner: str | None = None,
    ) -> dict:
        """Create (or replace) a server. Raises ValueError on invalid config.

        `owner` (Rinari Agency, C8): an agent's or a team's own account, saved
        with the server before it connects, so nobody else ever sees it.

        `project_root` ties a project-scope server to one folder (C4: a
        server accepted from that folder's `.mcp.json`); without it a project
        server is visible in every trusted project, as before.
        """
        if not isinstance(name, str) or not name.strip():
            raise McpConfigError("MCP servers need a name")
        if transport is not None and transport not in TRANSPORTS:
            raise McpConfigError(f"unsupported MCP transport: {transport!r} (stdio or http)")
        if transport is None:
            transport = TRANSPORT_HTTP if url and not command else TRANSPORT_STDIO
        params: dict[str, Any] = {
            "transport": transport,
            "command": list(command or []),
            "url": url,
            "env_refs": env_refs or None,
            "env": env,
            "auth": auth,
            "headers": headers,
            "timeout_s": timeout_s,
        }
        draft = apply_patch(ServerDraft(transport=transport), params)
        validate_draft(draft)
        existing = self._ctx.mcp_server_repo.find(name, scope)
        root = canonical_root(project_root) if project_root and scope == "project" else None
        return self._write(
            name, scope, draft, existing, enabled=True, project_root=root, owner=owner
        )

    def update(self, name: str, params: Mapping[str, Any], *, scope: str = "global") -> dict:
        """Edit an existing server: transport, command/url, env, auth, headers.

        Maps merge per key (`null` removes one); a new literal secret replaces
        the stored one; switching auth to `none` clears the token. Raises
        LookupError for an unknown server, ValueError for invalid config.
        """
        existing = self._ctx.mcp_server_repo.find(name, scope)
        if existing is None:
            raise LookupError(name)
        draft = apply_patch(draft_from_row(existing), params)
        validate_draft(draft)
        return self._write(name, scope, draft, existing, enabled=bool(existing.get("enabled")))

    def restore_secrets(self, name: str, values: Mapping[str, Any]) -> list[str]:
        """Keys copied from another environment (plan «Entornos», E7c).

        The definition arrived with the library, without its secrets: each one
        given here goes into its slot (`url`, `token`, `client_secret`,
        `headers`), replacing the one this machine stored, if any. An
        `env://NAME` reference is the owner's and stays. Returns the slots
        filled; raises LookupError for an unknown connector."""
        row = self._ctx.mcp_server_repo.find(name, "global")
        if row is None or row.get("transport") != TRANSPORT_HTTP:
            raise LookupError(name)
        config = stored_config(row)
        server_id = row["id"]
        filled: list[str] = []
        retired: set[str] = set()

        def put(holder: dict[str, Any], field_name: str, label: str, value: Any) -> None:
            if not isinstance(value, str) or not value:
                return
            current = holder.get(field_name)
            if isinstance(current, str) and current and not is_owned_ref(current):
                return  # env://NAME: the owner's own
            ref = self._credentials.store_secret(slot_key(server_id, label), value)
            if isinstance(current, str) and current and current != ref:
                retired.add(current)
            holder[field_name] = ref
            filled.append(label)

        if "url_ref" in config or values.get("url"):
            put(config, "url_ref", "url", values.get("url"))
        auth = config.get("auth")
        if isinstance(auth, dict):
            if auth.get("kind") == AUTH_BEARER:
                put(auth, "token_ref", "auth-token", values.get("token"))
            if auth.get("kind") == AUTH_OAUTH and auth.get("client_id"):
                put(auth, "client_secret_ref", "oauth-client-secret", values.get("client_secret"))
        headers = config.get("headers")
        given = values.get("headers")
        if isinstance(headers, dict) and isinstance(given, Mapping):
            for header, value in given.items():
                spec = headers.get(header)
                if isinstance(spec, dict) and "ref" in spec:
                    put(spec, "ref", f"header-{str(header).lower()}", value)
        if not filled:
            raise ValueError("nothing in that key belongs to a slot of this connector")
        self._ctx.mcp_server_repo.set_config(
            server_id, json.dumps(config, sort_keys=True), _now(self._ctx)
        )
        self._retire_refs(retired)
        self._restart(name)
        return filled

    def _write(
        self,
        name: str,
        scope: str,
        draft: ServerDraft,
        existing: dict | None,
        *,
        enabled: bool,
        project_root: str | None = None,
        owner: str | None = None,
    ) -> dict:
        server_id = existing["id"] if existing is not None else self._ctx.ids.new("mcp")
        if project_root is None:
            project_root = (existing or {}).get("project_root") or ""
        created: list[str] = []
        try:
            self._store_literals(server_id, draft, created)
            config = config_from_draft(draft)
            if existing is not None:
                # The owner's tool permissions (C5) survive an edit of the server.
                kept = stored_config(existing).get(tool_permissions.PERMISSIONS_KEY)
                if kept:
                    config[tool_permissions.PERMISSIONS_KEY] = kept
                # So does whether its results are the owner's own content.
                if stored_config(existing).get(OWN_CONTENT_KEY) is True:
                    config[OWN_CONTENT_KEY] = True
            row = self._ctx.mcp_server_repo.add(
                server_id,
                name=name,
                transport=draft.transport,
                command=" ".join(draft.argv) if draft.transport == TRANSPORT_STDIO else "",
                url=draft.url if draft.transport == TRANSPORT_HTTP else "",
                scope=scope,
                enabled=enabled,
                config_json=json.dumps(config, sort_keys=True),
                created_at=_now(self._ctx),
                project_root=project_root,
            )
        except Exception:
            # A secret stored for a write that never landed is not referenced.
            previous = config_refs(stored_config(existing)) if existing is not None else set()
            for ref in created:
                if ref not in previous:
                    with contextlib.suppress(Exception):
                        self._credentials.delete(ref)
            raise
        if owner is not None:
            # Before the connection starts: its state is read with the owner.
            self._ctx.mcp_server_repo.set_owner(name, scope, owner)
            row = {**row, "owner": owner}
        if existing is not None:
            self._retire_refs(config_refs(stored_config(existing)) - config_refs(config))
        self._restart(name, _own_folder(row))  # connects again with the new config
        return row

    def _store_literals(self, server_id: str, draft: ServerDraft, created: list[str]) -> None:
        def store(slot: SecretSlot | None, label: str) -> None:
            if slot is None or slot.literal is None:
                return
            try:
                ref = self._credentials.store_secret(slot_key(server_id, label), slot.literal)
            except RinariError as exc:
                raise McpConfigError(f"cannot store the secret for {label}: {exc.message}") from exc
            created.append(ref)
            slot.ref, slot.literal = ref, None

        store(draft.url_secret, "url")
        if draft.auth_kind == AUTH_BEARER:
            store(draft.auth_token, "auth-token")
        if draft.auth_kind == AUTH_OAUTH and draft.oauth is not None:
            store(draft.oauth.client_secret, "oauth-client-secret")
        for header_name, header in draft.headers.items():
            store(header.secret, f"header-{header_name.lower()}")
        for env_name, slot in draft.env.items():
            store(slot, f"env-{env_name}")

    def _retire_refs(self, refs: set[str]) -> None:
        for ref in refs:
            if is_owned_ref(ref):  # env:// references belong to the user
                with contextlib.suppress(Exception):
                    self._credentials.delete(ref)

    def remove(self, name: str, scope: str = "global") -> bool:
        self.disconnect(name)
        row = self._ctx.mcp_server_repo.find(name, scope)
        removed = self._ctx.mcp_server_repo.delete(name, scope)
        if removed and row is not None:
            # OAuth tokens: revoked when possible, then deleted (before the
            # client secret they may need is retired).
            oauth.forget_server(
                self._credentials, row["id"], draft_from_row(row), home=self._ctx.home
            )
            self._retire_refs(config_refs(stored_config(row)))
        if removed and self._find_row(name) is None:
            with self._lock:
                self._states.pop(name, None)
        return removed

    def enable(self, name: str, scope: str = "global", project: Path | None = None) -> dict | None:
        """Turn a server on. A project's connects for `project`, or for its own
        folder; one tied to none waits for a conversation of a trusted project."""
        if not self._ctx.mcp_server_repo.set_enabled(name, scope, True, _now(self._ctx)):
            return None
        row = self._ctx.mcp_server_repo.find(name, scope)
        if row is not None:
            self._restart(name, project or _own_folder(row))
        return row

    def disable(self, name: str, scope: str = "global") -> dict | None:
        """Turn a server off, in every conversation that uses it."""
        if not self._ctx.mcp_server_repo.set_enabled(name, scope, False, _now(self._ctx)):
            return None
        self._switch_off(name)
        return self._ctx.mcp_server_repo.find(name, scope)

    def _switch_off(self, name: str) -> None:
        """Its connection closes and its tools leave the conversations that have them."""
        self.disconnect(name)
        with self._lock:
            state = self._states.get(name)
            if state is not None:
                self._set(name, state, STATUS_DISABLED, None)
        self._flush()

    def list(self, scope: str | None = None) -> list[dict]:
        return self._ctx.mcp_server_repo.list(scope)

    def show(
        self, name: str, scope: str = "global", project: str | Path | None = None
    ) -> dict | None:
        """A saved server; with `project`, a project's only when that folder has it."""
        row = self._ctx.mcp_server_repo.find(name, scope)
        root = row.get("project_root") if row is not None and scope == "project" else None
        if project and root and root != canonical_root(project):
            return None
        return row

    def view(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Presentation-safe configuration and connection state (no secret values)."""
        return {**draft_view(draft_from_row(row), self._env), **self.status(row)}

    # -- connections (C2: in the Engine process, in parallel, never blocking) ---
    #
    # Each enabled server has a state: idle → connecting → connected, or
    # error / reauth_required / disabled. Connecting runs on its own daemon
    # thread, so neither «Preparando» nor a turn waits for any server. A
    # connected server keeps its client and its last `tools/list`, shared by
    # every session of this process; the server's `list_changed` refreshes it.
    # Registries that follow the service (one per turn runtime) receive a
    # server's tools when it connects or changes. A server that fails keeps
    # its state and hint; it is retried with a growing wait (on a timer in
    # the Engine, or when one of its tools is called) or by `reconnect`.

    def _visible(self, scope: str | None, project: Path | None, root: str = "") -> bool:
        if scope != "project":
            return True
        if project is None or not root:
            return False
        key = canonical_root(project)
        if key != root:
            return False
        trusted = self._trust_seen.get(key)
        if trusted is None:  # no entry point checked it: here, and not kept
            trusted = self._trust.is_trusted(project)
        return trusted

    def _check_trust(self, project: Path | None, needed: bool | None = None) -> None:
        """Check `project`'s trust before taking the lock, only if a project
        server could need it: `is_trusted` runs git, and nothing under the
        service's lock may wait on it."""
        if project is None:
            return
        if needed is None:
            needed = bool(self._ctx.mcp_server_repo.list("project"))
        if not needed:
            return
        trusted = self._trust.is_trusted(project)
        with self._lock:
            self._trust_seen[canonical_root(project)] = trusted

    def _sees(
        self,
        name: str,
        state: _ServerState,
        project: Path | None,
        allowed: frozenset[str] | None = None,
        agent: str | None = None,
    ) -> bool:
        """Whether a conversation sees a server: its folder, then its agent.

        Rinari Agency (connectors C8): an account owned by an agent is seen
        only by that agent's conversations; an agent's conversation sees only
        its allowed connectors and the accounts it owns.
        """
        if not self._visible(state.scope, project, state.root):
            return False
        # `agent` is the conversation's owner tag ("agent:ID") or, in a post,
        # its tags (the agent's and "team:ID", D-33).
        mine = owned_by(state.owner, agent)
        if state.owner and not mine:
            return False
        return allowed is None or mine or name in allowed

    def session_scope(self, session_id: str | None) -> tuple[frozenset[str] | None, str | None]:
        """(allowed connectors, agent id) of a conversation, (None, None) if no agent's.

        A sub-agent's work goes by its conversation's id and its own
        (`agents.orchestrator.agent_session`), which no saved conversation has:
        it reaches what its conversation does.
        """
        hook = self.scope_of
        if hook is None or not session_id:
            return None, None
        try:
            for asked in dict.fromkeys((session_id, session_id.split("-", 1)[0])):
                scope = hook(asked)
                if scope != (None, None):
                    return scope
        except Exception:  # what is not known of it is no agent's
            pass
        return None, None

    def reaches(
        self, name: str, allowed: frozenset[str] | None = None, agent: str | None = None
    ) -> bool:
        """Whether a permanent rule (no conversation, no folder) may call a server.

        Only global servers; an agent's rule reaches its allowed connectors
        and the accounts it owns, and nobody else's account (C8).
        """
        row = self._ctx.mcp_server_repo.find(name, "global")
        if row is None or not row.get("enabled"):
            return False
        owner = row.get("owner") or ""
        mine = owned_by(owner, agent)
        if owner and not mine:
            return False
        return allowed is None or mine or name in allowed

    def reads_only(self, name: str, tool: str) -> bool:
        """Whether a tool only reads, from its annotations (and the owner's corrections).

        Unknown (the server never listed it, or does not say) is not read-only.
        """
        from rinari.mcp.adapter import facts_of

        for definition in self.known_tools(name):
            if (definition.manifest or {}).get("raw_name") == tool:
                facts = facts_of(definition)
                return bool(facts is not None and facts.read_only)
        return False

    def decision_for(self, name: str, tool: str) -> str | None:
        """The owner's Allow / Ask / Block (deny) for a tool, or None (C5)."""
        settings = self.permissions(name)
        spec = (settings.get("tools") or {}).get(tool) or {}
        return spec.get("decision") or settings.get("default")

    def _trusted(self, row: dict, project: Path | None) -> bool:
        return self._visible(row.get("scope"), project, row.get("project_root") or "")

    def _resolve(self, slot: SecretSlot | None, label: str) -> str:
        if slot is None:
            raise McpError(
                "MCP_SECRET_MISSING", f"no secret configured for {label}", hint="secret_missing"
            )
        if slot.literal is not None:
            return slot.literal
        try:
            return self._credentials.resolve(slot.ref or "")
        except RinariError as exc:
            # The reason (env var unset, entry missing…) without any value.
            raise McpError(
                "MCP_SECRET_MISSING",
                f"secret for {label} is not available: {exc.message}",
                hint="secret_missing",
            ) from exc

    def _transport_for(self, row: dict) -> McpTransport:
        return self._transport_from_draft(draft_from_row(row), row.get("id"))

    def _transport_from_draft(
        self, draft: ServerDraft, server_id: str | None = None
    ) -> McpTransport:
        timeout = draft.timeout_s or DEFAULT_TIMEOUT_S
        if draft.transport == TRANSPORT_STDIO:
            env: dict[str, str] = {}
            for key, slot in draft.env.items():
                if slot.is_env:
                    # Legacy semantics: an unset process variable is skipped
                    # (servers often treat their env vars as optional).
                    value = self._env.get((slot.ref or "")[len("env://") :])
                    if value is not None:
                        env[key] = value
                else:
                    env[key] = self._resolve(slot, f"env.{key}")
            return StdioTransport(list(draft.argv), env=env or None)
        if draft.transport == TRANSPORT_HTTP:
            headers: dict[str, str] = {}
            for header_name, header in draft.headers.items():
                if header.secret is not None:
                    headers[header_name] = self._resolve(header.secret, f"headers.{header_name}")
                else:
                    headers[header_name] = header.value or ""
            if draft.auth_kind == AUTH_BEARER:
                token = self._resolve(draft.auth_token, "auth.token")
                headers["Authorization"] = f"Bearer {token}"
            url = draft.url
            if draft.url_secret is not None:
                url = self._resolve(draft.url_secret, "url")
            return StreamableHttpTransport(
                url,
                headers=headers,
                timeout_s=timeout,
                home=self._ctx.home,
                # Saved OAuth servers only: tokens are kept per server id.
                auth=oauth.session_for(
                    self._credentials, server_id or "", draft, home=self._ctx.home
                ),
            )
        raise McpError(
            "MCP_TRANSPORT_UNSUPPORTED",
            f"unsupported transport: {draft.transport}",
            hint="legacy_sse_unsupported",
        )

    def _find_row(self, name: str) -> dict | None:
        for scope in ("global", "project"):
            row = self._ctx.mcp_server_repo.find(name, scope)
            if row is not None:
                return row
        return None

    # -- state -------------------------------------------------------------

    def _state(self, name: str) -> _ServerState:
        state = self._states.get(name)
        if state is None:
            state = self._states[name] = _ServerState()
        return state

    def _set(self, name: str, state: _ServerState, status: str, error: McpError | None) -> None:
        """Change a server's status; the event goes out after the lock (`_flush`)."""
        state.status = status
        state.error = error
        state.changed_at = _now(self._ctx)
        self._outbox.append(name)

    def _flush(self) -> None:
        """Send the status events queued under the lock, outside of it."""
        with self._lock:
            names, self._outbox = self._outbox, []
            payloads = [
                {"name": name, **self._state_view(self._states[name])}
                for name in dict.fromkeys(names)
                if name in self._states
            ]
        listener = self.on_status
        if listener is None:
            return
        for payload in payloads:
            with contextlib.suppress(Exception):  # a client never breaks a server
                listener(payload)

    def _stopped(self, state: _ServerState) -> bool:
        """Whether no timer will try a failed server again: a call to one of its
        tools does, once the wait is over, or the owner."""
        return (
            self._autoconnect
            and state.status == STATUS_ERROR
            and state.retry_at is not None
            and state.attempts > MAX_AUTO_RETRIES
        )

    def _state_view(self, state: _ServerState) -> dict[str, Any]:
        error = state.error
        retry_in = None
        stopped = self._stopped(state)
        if state.retry_at is not None and state.status == STATUS_ERROR and not stopped:
            retry_in = max(0, round(state.retry_at - self._monotonic()))
        return {
            "status": state.status,
            "connection": {
                "code": error.code if error is not None else None,
                "hint": (error.hint or _HINTS.get(error.code)) if error is not None else None,
                "message": error.message if error is not None else None,
                "tools": len(state.tools or ()),
                "catalog": state.catalog,
                "resources": state.resources,
                "attempts": state.attempts,
                "retry_in_s": retry_in,
                "retries_stopped": stopped,
                "changed_at": state.changed_at,
            },
        }

    def status(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """`{status, connection}` of a saved server for views (never a secret)."""
        with self._lock:
            state = self._states.get(str(row.get("name")))
            if not row.get("enabled"):
                view = self._state_view(_ServerState(status=STATUS_DISABLED))
                view["connection"]["changed_at"] = state.changed_at if state else None
                return view
            if unbound(row):
                view = self._state_view(_ServerState(status=STATUS_ERROR))
                view["connection"].update(
                    code=UNBOUND_CODE,
                    hint=UNBOUND_HINT,
                    message=unbound_message(str(row.get("name"))),
                    changed_at=None,
                )
                return view
            return self._state_view(state if state is not None else _ServerState())

    # -- connecting ----------------------------------------------------------

    def _begin(self, name: str, project: Path | None) -> tuple[threading.Event, int] | None:
        """Claim the next attempt for `name` (under the lock); None if one runs."""
        state = self._state(name)
        if state.attempt is not None:
            return None
        if state.timer is not None:
            state.timer.cancel()
            state.timer = None
        if project is not None:
            state.project = project
        state.attempt = threading.Event()
        state.retry_at = None
        self._set(name, state, STATUS_CONNECTING, state.error)
        return state.attempt, state.generation

    def _spawn(self, name: str, project: Path | None) -> None:
        """Connect `name` on its own thread (caller holds the lock)."""
        claimed = self._begin(name, project)
        if claimed is None:
            return
        done, generation = claimed
        threading.Thread(
            target=self._attempt,
            args=(name, project, generation, done),
            name=f"mcp-connect-{name}",
            daemon=True,
        ).start()

    def _open(
        self, name: str, project: Path | None
    ) -> tuple[McpClient, tuple[list, dict], bool, tuple[str, str, str]]:
        """Connect and list the tools (no lock held: this is the slow part)."""
        row = self._find_row(name)
        if row is None:
            raise McpError(
                "MCP_NOT_FOUND", f"unknown MCP server: {name}", hint="server_not_registered"
            )
        if not row.get("enabled"):
            raise McpError(
                "MCP_NOT_CONNECTED",
                f"server {name} is turned off; the owner can turn it on in Settings → Connectors",
                hint="server_disabled",
            )
        if unbound(row):
            raise McpError("MCP_NOT_CONNECTED", unbound_message(name), hint=UNBOUND_HINT)
        if not self._trusted(row, project):
            raise McpError(
                "MCP_NOT_CONNECTED",
                f"server {name} is project-scoped and the project is not trusted",
                hint="project_not_trusted",
            )
        scope = row.get("scope") or "global"
        root = row.get("project_root") or ""
        owner = row.get("owner") or ""
        try:
            transport = self._transport_for(row)
        except McpError as exc:
            self._log_entry(name, "error", f"connect failed: {exc.message}")
            raise
        timeout = draft_from_row(row).timeout_s or DEFAULT_TIMEOUT_S
        client = McpClient(transport, timeout_s=timeout)
        try:
            client.connect()
            listed = self._read_tools(name, client)
        except McpError as exc:
            self._log_entry(name, "error", f"connect failed: {exc.message}")
            with contextlib.suppress(Exception):
                client.close()
            raise
        self._log_entry(name, "info", f"connected ({row['transport']})")
        resources = "resources" in (client.capabilities or {})
        return client, listed, resources, (scope, root, owner, _saved_as(row))

    def _read_tools(
        self, name: str, client: McpClient, cancellation: Any = None
    ) -> tuple[list, dict[str, Any]]:
        """The server's tools as it lists them now, and what that list was."""
        infos = client.list_tools(cancellation=cancellation)
        definitions = self._definitions(name, client, infos)
        missing = left_out(infos)
        for note in (missing_note("tools", infos.partial), left_out_note(missing)):
            if note is not None:
                self._log_entry(name, "warning", note)
        return definitions, {
            "read_at": _now(self._ctx),
            "received": infos.received,
            "registered": len(definitions),
            "left_out": missing,
            "partial": infos.partial,
            "refresh_error": None,
        }

    def _attempt(
        self, name: str, project: Path | None, generation: int, done: threading.Event
    ) -> McpError | None:
        """One connection attempt; returns why it failed, or None."""
        stale: McpClient | None = None
        failure: McpError | None = None
        try:
            try:
                client, listed, resources, scope = self._open(name, project)
            except McpError as exc:
                failure = exc
            except Exception as exc:  # a connect thread never dies silently
                failure = McpError(
                    "MCP_DEPENDENCY",
                    f"connect failed: {type(exc).__name__}",
                    hint="server_error",
                )
            with self._lock:
                state = self._states.get(name)
                current = state is not None and state.generation == generation
                if current and state.attempt is done:
                    state.attempt = None
                if failure is not None:
                    if current:
                        self._fail(name, state, failure)
                elif not current:
                    stale = client  # disconnected or reconfigured meanwhile
                else:
                    stale = self._clients.get(name)
                    self._clients[name] = client
                    state.tools, state.catalog = listed
                    state.resources = resources
                    state.scope, state.root, state.owner, state.saved = scope
                    state.about = _about(client)
                    state.attempts = 0
                    state.retry_at = None
                    state.list_read_at = self._monotonic()
                    self._set(name, state, STATUS_CONNECTED, None)
                    self._settle(state)
                    client.add_listener(
                        lambda method, _params: self._on_notice(name, client, method)
                    )
                    self._sync(name)
                    if client.tools_changed.is_set():  # said before anyone listened
                        self._on_notice(name, client, TOOLS_LIST_CHANGED)
        finally:
            done.set()
            if stale is not None:
                with contextlib.suppress(Exception):
                    stale.close()
            self._flush()
        return failure

    def _fail(self, name: str, state: _ServerState, exc: McpError) -> None:
        """Record a failed attempt and when to try again (under the lock)."""
        hint = exc.hint or _HINTS.get(exc.code)
        if hint == "server_not_registered":
            self._states.pop(name, None)
            self._sync(name)
            return
        if hint == "project_not_trusted":
            # Another, trusted project may still use it: nothing to keep.
            state.attempts = 0
            self._set(name, state, STATUS_IDLE, None)
            return
        if hint == "server_disabled":
            self._set(name, state, STATUS_DISABLED, None)
            return
        if hint in _REAUTH_HINTS:
            self._set(name, state, STATUS_REAUTH, exc)
            return
        state.attempts += 1
        self._set(name, state, STATUS_ERROR, exc)
        if hint in _OWNER_ACTION_HINTS:
            return
        delay = min(RETRY_BASE_S * 2 ** (state.attempts - 1), RETRY_MAX_S)
        state.retry_at = self._monotonic() + delay
        if self._autoconnect and state.attempts <= MAX_AUTO_RETRIES:
            timer = threading.Timer(delay, self._retry, (name, state.generation))
            timer.daemon = True
            state.timer = timer
            timer.start()

    def _retry(self, name: str, generation: int) -> None:
        with self._lock:
            state = self._states.get(name)
            if state is None or state.generation != generation or not self._autoconnect:
                return
            state.timer = None
            if state.status == STATUS_ERROR:
                self._spawn(name, state.project)
        self._flush()

    def _dropped(self, name: str, state: _ServerState, exc: McpError | None = None) -> None:
        """A connected server went away (under the lock): keep its tools, reconnect."""
        self._clients.pop(name, None)
        state.attempts = 0
        state.retry_at = None
        self._set(
            name,
            state,
            STATUS_ERROR,
            exc or McpError("MCP_DEPENDENCY", "the server connection closed", hint="server_exited"),
        )
        self._log_entry(name, "error", "connection lost")
        if self._autoconnect:
            self._spawn(name, state.project)

    def _client(
        self,
        name: str,
        project: Path | None = None,
        *,
        force: bool = False,
        cancellation: Any = None,
    ) -> McpClient:
        """The connected client of `name`, connecting it in this thread if needed.

        A call joins an attempt already in flight. Without `force` (a tool
        call), a server that failed is retried only once its wait is over,
        and one that needs a new sign-in is not retried at all: the call
        fails at once with the stored reason instead of waiting a timeout.
        With `cancellation` the connecting runs on its own thread and the
        call stops waiting for it when the turn is cancelled; `initialize`
        itself is never cancelled (MCP spec) and finishes in the background.
        """
        self._check_trust(project)
        with self._lock:
            cached = self._clients.get(name)
            state = self._states.get(name)
            if cached is not None and state is not None:
                if not self._visible(state.scope, project, state.root):
                    raise McpError(
                        "MCP_NOT_CONNECTED",
                        f"server {name} is project-scoped and the project is not trusted",
                        hint="project_not_trusted",
                    )
                if cached.connected and state.status == STATUS_CONNECTED:
                    return cached
                if not cached.connected and state.status == STATUS_CONNECTED:
                    self._dropped(name, state)
            state = self._state(name)
            joining = state.attempt
            claimed = None
            if joining is None:
                if not force and state.status == STATUS_REAUTH and state.error is not None:
                    raise _plain(state.error, name)
                if (
                    not force
                    and state.status == STATUS_ERROR
                    and state.retry_at is not None
                    and self._monotonic() < state.retry_at
                ):
                    raise _unavailable(name, state, self._monotonic(), stopped=self._stopped(state))
                claimed = self._begin(name, project)
        self._flush()
        failure: McpError | None = None
        if claimed is not None:
            failure = self._attempt_for_call(name, project, claimed, cancellation)
        elif joining is not None:
            _wait_unless_cancelled(joining, self._join_timeout(name), cancellation, name)
        with self._lock:
            client = self._clients.get(name)
            state = self._states.get(name)
            if (
                client is not None
                and client.connected
                and state is not None
                and state.status == STATUS_CONNECTED
            ):
                return client
            if failure is None and state is not None:
                failure = state.error
        if failure is not None:
            raise _plain(failure, name)
        raise McpError("MCP_NOT_CONNECTED", f"server {name} is not connected", retryable=True)

    def _attempt_for_call(
        self,
        name: str,
        project: Path | None,
        claimed: tuple[threading.Event, int],
        cancellation: Any,
    ) -> McpError | None:
        """The attempt a call claimed: in this thread, or on its own when
        the call can be cancelled (the attempt then ends on its own)."""
        done, generation = claimed
        if cancellation is None:
            return self._attempt(name, project, generation, done)
        outcome: queue.Queue = queue.Queue(maxsize=1)

        def run() -> None:
            try:
                outcome.put(self._attempt(name, project, generation, done))
            except Exception as exc:  # the caller never waits for nothing
                outcome.put(
                    McpError(
                        "MCP_DEPENDENCY",
                        f"connect failed: {type(exc).__name__}",
                        hint="server_error",
                    )
                )

        threading.Thread(target=run, name=f"mcp-connect-{name}", daemon=True).start()
        while True:
            try:
                return outcome.get(timeout=CANCEL_POLL_S)
            except queue.Empty:
                if is_cancelled(cancellation):
                    raise _connect_cancelled(name) from None

    def _join_timeout(self, name: str) -> float:
        row = self._find_row(name)
        timeout = (draft_from_row(row).timeout_s if row is not None else None) or DEFAULT_TIMEOUT_S
        return timeout * 2 + _JOIN_MARGIN_S  # initialize + tools/list

    def start(self, project: Path | None = None) -> None:
        """Connect, in the background, every enabled server not tried yet.

        Never waits. Global servers, and project ones when `project` is
        trusted. Servers already connecting, connected or waiting for their
        retry are left alone. Called when a session builds its runtime.
        """
        rows = self.list()
        switched_off: list[str] = []
        scopes: dict[str, set] = {}
        for row in rows:
            scopes.setdefault(row["name"], set()).add(row.get("scope"))
        self._check_trust(project, any(row.get("scope") == "project" for row in rows))
        self._drop_outdated(rows)
        with self._lock:
            for row in rows:
                name = row["name"]
                if row.get("scope") == "project" and "global" in scopes[name]:
                    continue  # the global server of the same name wins (`_find_row`)
                state = self._states.get(name)
                if not row.get("enabled"):
                    if state is not None and state.status != STATUS_DISABLED:
                        switched_off.append(name)
                    continue
                if not self._visible(row.get("scope"), project, row.get("project_root") or ""):
                    continue
                state = self._state(name)
                if state.status in (STATUS_IDLE, STATUS_DISABLED) and state.attempt is None:
                    _adopt(state, row)
                    self._spawn(name, project)
        self._flush()
        for name in switched_off:  # by another process: a terminal, with the app open
            self._switch_off(name)

    def _drop_outdated(self, rows: list[dict]) -> None:
        """Close what another process (a terminal, with the app open) removed or
        edited: `start` then connects the edited one as it is saved now."""
        with self._lock:
            # A global server wins over a project's of the same name (`_find_row`).
            saved = {row["name"]: row for row in rows if row.get("scope") == "project"}
            saved |= {row["name"]: row for row in rows if row.get("scope") != "project"}
            gone = [name for name in self._states if name not in saved]
            edited = [
                name
                for name, state in self._states.items()
                if name in saved and state.saved and state.saved != _saved_as(saved[name])
            ]
        for name in gone:
            if self._find_row(name) is not None:
                continue  # saved meanwhile
            self.disconnect(name)
            with self._lock:
                self._states.pop(name, None)
                self._sync(name)
        for name in edited:
            self.disconnect(name)
        self._flush()

    def start_background(self) -> None:
        """The Engine connects its servers at start and retries them on timers."""
        self._autoconnect = True
        self.start(None)

    def stop_background(self) -> None:
        """Stop the retry timers (the connections stay)."""
        with self._lock:
            self._autoconnect = False
            for state in self._states.values():
                if state.timer is not None:
                    state.timer.cancel()
                    state.timer = None

    def reconnect(self, name: str, project: Path | None = None) -> dict[str, Any]:
        """«Reconectar»: a new connection now, in the background, whatever the wait.

        Returns the server's state (`connecting`, unless it is disabled).
        Raises LookupError for an unknown server.
        """
        row = self._find_row(name)
        if row is None:
            raise LookupError(name)
        previous: McpClient | None = None
        with self._lock:
            known = self._states.get(name)
            project = project or (known.project if known is not None else None) or _own_folder(row)
        self._check_trust(project)
        with self._lock:
            state = self._state(name)
            if not row.get("enabled"):
                self._set(name, state, STATUS_DISABLED, None)
            elif state.attempt is None:
                # A fresh session: the old one is dropped, whatever its state.
                previous = self._clients.pop(name, None)
                state.attempts = 0
                _adopt(state, row)
                self._spawn(name, project)
            view = self._state_view(state)
        if previous is not None:
            with contextlib.suppress(Exception):
                previous.close()
        self._log_entry(name, "info", "reconnect requested")
        self._flush()
        return view

    def connect(self, name: str, project: Path | None = None) -> dict | None:
        client = self._client(name, project, force=True)
        info = client.server_info or {}
        return {"name": name, "connected": True, "serverInfo": info}

    def client(self, name: str, project: Path | None = None) -> McpClient:
        """Public accessor for a connected client (introspection commands)."""
        return self._client(name, project, force=True)

    def is_connected(self, name: str) -> bool:
        with self._lock:
            client = self._clients.get(name)
            state = self._states.get(name)
            return bool(
                client is not None
                and client.connected
                and state is not None
                and state.status == STATUS_CONNECTED
            )

    def disconnect(self, name: str) -> bool:
        """Drop the connection; the next use (or `start`) connects again."""
        with self._lock:
            client = self._clients.pop(name, None)
            state = self._states.get(name)
            if state is not None:
                state.generation += 1
                if state.timer is not None:
                    state.timer.cancel()
                    state.timer = None
                state.attempt = None
                state.tools = None
                state.catalog = None
                state.resources = False
                state.attempts = 0
                state.retry_at = None
                self._set(name, state, STATUS_IDLE, None)
                self._sync(name)
        if client is not None:
            client.close()
        self._flush()
        return client is not None

    def _restart(self, name: str, project: Path | None = None) -> None:
        """New configuration or enabled again: the Engine connects it at once.

        A project's server only for `project`, when that folder is trusted.
        """
        self.disconnect(name)
        if self._autoconnect:
            row = self._find_row(name)
            if row is not None and row.get("enabled"):
                root = row.get("project_root") or ""
                self._check_trust(project)
                with self._lock:
                    if self._visible(row.get("scope"), project, root):
                        _adopt(self._state(name), row)
                        self._spawn(name, project)
            self._flush()

    def close(self) -> None:
        """Stop the timers and close every connection (end of the process)."""
        self.stop_background()
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            for state in self._states.values():
                # An attempt still connecting finds itself stale and closes
                # its client, instead of leaving a stdio server running.
                state.generation += 1
                state.attempt = None
        for client in clients:
            with contextlib.suppress(Exception):
                client.close()

    # -- notifications -------------------------------------------------------

    def _on_notice(self, name: str, client: McpClient, method: str) -> None:
        """A server notification, on its transport's thread: never block here."""
        if method != TOOLS_LIST_CHANGED:
            return
        with self._lock:
            if client in self._reading:
                return  # whoever reads them looks again before it ends
            self._reading.add(client)
        threading.Thread(
            target=self._read_changes, args=(name, client), name=f"mcp-tools-{name}", daemon=True
        ).start()

    def _read_changes(self, name: str, client: McpClient) -> None:
        """Read a server's tools until no change is left to read.

        One reader for each connection: a server that says it once per tool is
        not asked once per tool, and one that says it every time it is asked
        waits longer each time. In a serving Engine a list that cannot be read
        is tried a few times; after that the one it had stands, marked.
        """
        times = failed = 0
        while True:
            times += 1
            failed = 0 if self._refresh_tools(name, client) else failed + 1
            with self._lock:
                again = client.tools_changed.is_set() or (
                    self._autoconnect and 0 < failed < MAX_LIST_TRIES
                )
                if not again or self._clients.get(name) is not client:
                    self._reading.discard(client)
                    return
            if failed or times > 1:
                time.sleep(min(RETRY_BASE_S * 2 ** min(times - 2, 10), RETRY_MAX_S))

    def _refresh_tools(self, name: str, client: McpClient, cancellation: Any = None) -> bool:
        """Read a connected server's tools again; whether that worked.

        While they cannot be read, the last ones that were stand and
        `connection.catalog.refresh_error` says so. Neither an older answer nor
        another connection's takes the place of what there is.
        """
        with self._lock:
            state = self._states.get(name)
            if state is None or self._clients.get(name) is not client:
                return False
            state.lists_asked += 1
            turn = state.lists_asked
            state.list_read_at = None
        failure: McpError | None = None
        try:
            listed = self._read_tools(name, client, cancellation)
        except McpError as exc:
            failure = exc
        except Exception as exc:  # the thread that reads them never dies silently
            failure = McpError("MCP_PROTOCOL", f"its tools could not be read: {type(exc).__name__}")
        if failure is not None:
            self._failed_call(name, client, failure)  # the connection itself may be gone
            if failure.code == "MCP_CANCELLED":
                # Whoever asked is gone, and what it was asking is still not known.
                client.tools_changed.set()
                self._on_notice(name, client, TOOLS_LIST_CHANGED)
                return False
            self._log_entry(name, "error", f"tools refresh failed: {failure.message}")
        with self._lock:
            if self._clients.get(name) is not client or turn < state.list_answered:
                return failure is None
            state.list_answered = turn
            state.list_read_at = self._monotonic()
            if failure is None:
                state.tools, state.catalog = listed
                self._settle(state)
                self._sync(name)
            else:
                state.catalog = {
                    **(state.catalog or {}),
                    "refresh_error": {
                        "code": failure.code,
                        "hint": failure.hint or _HINTS.get(failure.code),
                        "message": failure.message,
                        "at": _now(self._ctx),
                    },
                }
            self._outbox.append(name)
        if failure is None:
            self._log_entry(name, "info", f"tools refreshed ({len(listed[0])})")
        self._flush()
        return failure is None

    def listed_now(self, name: str, raw: str, *, cancellation: Any = None) -> tuple[Any, bool]:
        """(a tool as its server lists it, or None; whether that list is whole and
        was read well). Asked for after the server refused a call: a list read
        long ago, or not read yet since it changed, is read again first."""
        with self._lock:
            state, client = self._states.get(name), self._clients.get(name)
            read_at = state.list_read_at if state is not None else None
            old = read_at is None or self._monotonic() - read_at >= LIST_IS_OLD_S
        if client is not None and (old or client.tools_changed.is_set()):
            self._refresh_tools(name, client, cancellation)
        with self._lock:
            state = self._states.get(name)
            tools, catalog = (state.tools, state.catalog) if state is not None else (None, None)
        found = next((t for t in tools or () if (t.manifest or {}).get("raw_name") == raw), None)
        whole = bool(catalog) and not (catalog.get("partial") or catalog.get("refresh_error"))
        return found, whole

    def schemas_read(self, session_id: str) -> dict[str, tuple[str, str]]:
        """What a conversation read of the connectors' tools (`mcp.versions`):
        {tool: (server, version)}, for the caller to read and write.

        Kept in this process, for the conversations used last. Without it, a
        call that no longer fits is an argument error like any other.
        """
        with self._lock:
            read = self._readers.pop(session_id, {})
            self._readers[session_id] = read
            while len(self._readers) > MAX_READERS:
                del self._readers[next(iter(self._readers))]
            return read

    # -- registries that follow the live servers --------------------------------

    def follow(
        self, registry: Any, project: Path | None = None, session_id: str | None = None
    ) -> None:
        """Put the known tools in `registry` and keep it up to date.

        For a turn's registry: a server that connects later, changes its
        tools or goes away updates it while the turn runs (`capability.search`
        and `tool.call` read the registry on each call). The model's tool list
        never changes: MCP tools are always on demand (F42). The registry
        keeps the follower alive; the service only holds a weak reference.
        """
        allowed, agent = self.session_scope(session_id)
        follower = _Follower(registry, project, allowed, agent)
        self._check_trust(project)
        with self._lock:
            self._followers.add(follower)
            registry.followers.append(follower)
            for name in list(self._states):
                self._sync_one(follower, name)
            self._sync_resources(follower)

    def follow_copy(self, registry: Any, project: Path | None = None) -> dict[str, str]:
        """Keep the connectors' tools of a copied registry as they are now.

        A sub-agent gets a copy of its parent's tools: one that its server
        changed, or the owner blocked, stayed there as it was when the agent
        started. It follows the servers like its parent, with the tools it was
        given and never one more: {tool: server}, returned the first time and
        empty for a registry that already follows.
        """
        with self._lock:
            if any(isinstance(follower, _Follower) for follower in registry.followers):
                return {}
            tools = [registry.get(name) for name in registry.names()]
            manifests = {tool.name: tool.manifest or {} for tool in tools if tool is not None}
            given = {
                name: str(manifest.get("server"))
                for name, manifest in manifests.items()
                if manifest.get("source") == "mcp" and manifest.get("server") in self._states
            }
            if given:
                follower = _Follower(registry, project, given=given)
                self._followers.add(follower)
                registry.followers.append(follower)
                for name in set(given.values()):
                    self._sync_one(follower, name)
            return given

    def available_tools(self, project: Path | None = None, session_id: str | None = None) -> list:
        """The tools known right now for a session in `project` (no waiting)."""
        self._check_trust(project)
        allowed, agent = self.session_scope(session_id)
        with self._lock:
            tools = [
                tool
                for name, state in self._states.items()
                if state.tools and self._sees(name, state, project, allowed, agent)
                for tool in state.tools
            ]
            if self._resource_servers_locked(project, allowed, agent):
                tools.extend(resource_tools())
        return tools

    def _settle(self, changed: _ServerState) -> None:
        """Servers that share a group: a tool name is the oldest one's (under the lock)."""
        if not changed.tools:
            return
        group = changed.tools[0].namespace
        sharing = [
            (name, state)
            for name in self._groups()  # oldest first
            if (state := self._states.get(name)) is not None
            and state.tools
            and state.tools[0].namespace == group
        ]
        taken: set[str] = set()
        for name, state in sharing:
            tools = apart(state.tools, taken)
            taken |= {tool.name for tool in tools}
            if [tool.name for tool in tools] != [tool.name for tool in state.tools]:
                state.tools = tools
                if state is not changed:  # the caller syncs the one that changed
                    self._sync(name)

    def _sync(self, name: str) -> None:
        for follower in list(self._followers):
            with contextlib.suppress(Exception):
                self._sync_one(follower, name)
                self._sync_resources(follower)

    def _sync_one(self, follower: _Follower, name: str) -> None:
        state = self._states.get(name)
        given = follower.given
        if state is None:
            tools = []
        elif given is not None:  # what its parent saw is what it sees
            tools = [tool for tool in state.tools or () if given.get(tool.name) == name]
        elif self._sees(name, state, follower.project, follower.allowed, follower.agent):
            tools = list(state.tools or ())
        else:
            tools = []
        follower.registry.replace_where(
            lambda tool: (
                (tool.manifest or {}).get("source") == "mcp"
                and (tool.manifest or {}).get("server") == name
            ),
            tools,
        )

    def _sync_resources(self, follower: _Follower) -> None:
        if follower.given is not None:
            return
        wanted = bool(
            self._resource_servers_locked(follower.project, follower.allowed, follower.agent)
        )
        follower.registry.replace_where(
            lambda tool: bool((tool.manifest or {}).get("mcp_resources")),
            resource_tools() if wanted else [],
        )

    def _resource_servers_locked(
        self,
        project: Path | None,
        allowed: frozenset[str] | None = None,
        agent: str | None = None,
    ) -> list[str]:
        return sorted(
            name
            for name, state in self._states.items()
            if state.resources
            and state.status == STATUS_CONNECTED
            and self._sees(name, state, project, allowed, agent)
        )

    def connectors(
        self,
        project: Path | None = None,
        session_id: str | None = None,
        *,
        allowed: frozenset[str] | None = None,
        agent: str | None = None,
        only: Collection[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The servers a session in `project` can see, with their state now (C6).

        `{name, group, status, hint, stopped, partial, outdated}`
        (`group`: what its tools are called by; `stopped`: it failed and
        nothing tries it again on its own; `partial`: why its list of tools
        is not whole; `outdated`: it could not be read again) plus what the server
        said it is for at its last connection (`description`, `title`,
        `instructions`), sorted by name and never a secret. For the model's
        index of what is connected; one that is off, or nothing tried yet, is
        there too with its status.
        An agent's conversation (by `session_id`, or `allowed`/`agent` given)
        sees only its connectors (Rinari Agency), and a sub-agent `only` those
        it was given tools of.
        """
        self._check_trust(project)
        if allowed is None and agent is None:
            allowed, agent = self.session_scope(session_id)
        rows = self.list()
        groups = self._groups(rows)
        with self._lock:
            states = {row["name"]: _untried(row) for row in rows} | self._states
            return [
                {
                    "name": name,
                    "group": state.tools[0].namespace if state.tools else groups.get(name),
                    **self._standing(state),
                    "partial": (state.catalog or {}).get("partial"),
                    "outdated": bool((state.catalog or {}).get("refresh_error")),
                    **(state.about or {}),
                }
                for name, state in sorted(states.items())
                if (
                    name in only
                    if only is not None
                    else self._sees(name, state, project, allowed, agent)
                )
            ]

    def _standing(self, state: _ServerState) -> dict[str, Any]:
        """How a server is for whoever would call it (under the lock)."""
        error = state.error
        hint = (error.hint or _HINTS.get(error.code)) if error is not None else None
        return {
            "status": state.status,
            "hint": hint,
            "stopped": self._stopped(state),
        }

    def standing(self, name: str) -> dict[str, Any] | None:
        """How `name` is now for a call to a tool of it that a conversation
        already has, or None when it is no longer among the connectors."""
        with self._lock:
            state = self._states.get(name)
            if state is not None:
                return self._standing(state)
        row = self._find_row(name)
        return self._standing(_untried(row)) if row is not None else None

    def connectors_for(self, registry: Any) -> list[dict[str, Any]] | None:
        """`connectors` for a registry that follows the service, else None.

        A registry that never followed (a remote target's runtime) gets no
        MCP server in its index: none of their tools can reach it.
        """
        with self._lock:
            follower = next(
                (
                    f
                    for f in getattr(registry, "followers", ())
                    if isinstance(f, _Follower) and f in self._followers
                ),
                None,
            )
        if follower is None:
            return None
        return self.connectors(
            follower.project,
            allowed=follower.allowed,
            agent=follower.agent,
            only=set(follower.given.values()) if follower.given is not None else None,
        )

    def resource_servers(
        self, project: Path | None = None, session_id: str | None = None
    ) -> list[str]:
        """Connected servers that offer resources, for a session in `project`."""
        self._check_trust(project)
        allowed, agent = self.session_scope(session_id)
        with self._lock:
            return self._resource_servers_locked(project, allowed, agent)

    # -- capabilities -------------------------------------------------------------

    def _groups(self, rows: list[dict] | None = None) -> dict[str, str]:
        """What the tools of each saved server are called by (`mcp.<server>`)."""
        saved = self.list() if rows is None else rows
        saved = sorted(saved, key=lambda row: (row.get("created_at") or "", row["id"]))
        return server_groups(row["name"] for row in saved)

    def _definitions(self, name: str, client: McpClient, infos: list[McpToolInfo]) -> list:
        definitions = mcp_tool_definitions(
            name, infos, self.permissions(name), self._groups().get(name)
        )
        note = getattr(client, "instructions", None)
        if note:
            from dataclasses import replace

            definitions = [
                replace(tool, manifest={**tool.manifest, "server_instructions": note})
                for tool in definitions
            ]
        return definitions

    # -- the owner's permissions per tool (connectors plan, C5) -------------------

    def permissions(self, name: str, scope: str | None = None) -> dict[str, Any]:
        """The server's `{default, tools}` settings (`mcp/permissions.py`)."""
        row = self._find_row(name) if scope is None else self._ctx.mcp_server_repo.find(name, scope)
        return tool_permissions.stored_permissions(stored_config(row) if row is not None else None)

    def known_tools(self, name: str) -> list:
        """The server's tools from its last `tools/list`, without connecting."""
        with self._lock:
            state = self._states.get(name)
            return list(state.tools or ()) if state is not None else []

    def set_tool_permission(
        self, name: str, tool: str, *, scope: str | None = None, **changes: Any
    ) -> dict[str, Any]:
        """Change one tool's `decision` and/or `annotations` (only those given).

        Raises LookupError for an unknown server, ValueError for bad input.
        The connection is kept: the tools are classified again in place.
        """
        row = self._permission_row(name, scope)
        updated = tool_permissions.with_tool_setting(
            tool_permissions.stored_permissions(stored_config(row)), tool, **changes
        )
        return self._save_permissions(row, updated)

    def set_default_permission(
        self, name: str, decision: str | None, *, scope: str | None = None
    ) -> dict[str, Any]:
        """The server's Allow / Ask / Block for tools without their own setting."""
        row = self._permission_row(name, scope)
        updated = tool_permissions.with_default(
            tool_permissions.stored_permissions(stored_config(row)), decision
        )
        return self._save_permissions(row, updated)

    # -- the owner's own content (mcp_content_trust_v1) ------------------------

    def owns_content(self, name: str) -> bool:
        """Whether this server's results are the owner's own content.

        A server the owner marks as theirs (their notes, their own vault)
        does not count as outside content: reading from it does not raise
        the guard of external content for the rest of the turn.
        """
        row = self._find_row(name)
        return bool(row is not None and stored_config(row).get(OWN_CONTENT_KEY) is True)

    def set_own_content(self, name: str, value: bool, *, scope: str | None = None) -> dict:
        row = self._permission_row(name, scope)
        config = stored_config(row)
        if value:
            config[OWN_CONTENT_KEY] = True
        else:
            config.pop(OWN_CONTENT_KEY, None)
        # Same row, same id, folder and secrets: only config_json changes.
        self._ctx.mcp_server_repo.set_config(
            row["id"], json.dumps(config, sort_keys=True), _now(self._ctx)
        )
        return self._ctx.mcp_server_repo.find(row["name"], row["scope"]) or row

    def _permission_row(self, name: str, scope: str | None) -> dict:
        row = self._find_row(name) if scope is None else self._ctx.mcp_server_repo.find(name, scope)
        if row is None:
            raise LookupError(name)
        return row

    def _save_permissions(self, row: dict, updated: dict[str, Any]) -> dict[str, Any]:
        config = stored_config(row)
        block = tool_permissions.serialized(updated)
        if block is None:
            config.pop(tool_permissions.PERMISSIONS_KEY, None)
        else:
            config[tool_permissions.PERMISSIONS_KEY] = block
        # Same row, same id, folder and secrets: only config_json changes.
        self._ctx.mcp_server_repo.set_config(
            row["id"], json.dumps(config, sort_keys=True), _now(self._ctx)
        )
        saved = tool_permissions.stored_permissions(config)
        name = row["name"]
        live = self._find_row(name)  # the global row wins over a project one
        if live is not None and live.get("id") == row["id"]:
            with self._lock:
                state = self._states.get(name)
                if state is not None and state.tools:
                    state.tools = with_permissions(state.tools, saved)
                    self._sync(name)
        self._log_entry(name, "info", "tool permissions changed")
        return saved

    def tools(self, name: str, project: Path | None = None) -> list:
        """The server's tools, connecting it if needed; `tools/list` is cached."""
        self._client(name, project, force=True)
        with self._lock:
            state = self._states.get(name)
            return list(state.tools or ()) if state is not None else []

    def _failed_call(self, name: str, client: McpClient, exc: McpError) -> None:
        """What a failed call says about the connection (C1: `reauth_required`).

        A cancelled call says nothing about it: the server keeps its state.
        """
        if exc.code == "MCP_CANCELLED":
            self._log_entry(name, "info", exc.message)
            return
        with self._lock:
            state = self._states.get(name)
            if state is None or self._clients.get(name) is not client:
                return
            reauth = (exc.hint or "") in _REAUTH_HINTS
            if reauth:
                self._clients.pop(name, None)
                self._set(name, state, STATUS_REAUTH, exc)
            elif not client.connected:
                self._dropped(name, state, exc)
        if reauth:
            with contextlib.suppress(Exception):
                client.retire()  # out of the registry: nothing else would close it
        self._flush()

    def invoke(
        self,
        name: str,
        tool: str,
        arguments: dict,
        project: Path | None = None,
        *,
        cancellation: Any = None,
        keep: Any = None,
    ) -> dict:
        """Call one tool. `cancellation` (the turn's token) ends the wait with
        `MCP_CANCELLED` and tells the server (`notifications/cancelled`).
        `keep(data, mime, label)` stores the bytes of an image, audio or file
        the result carries and returns where (see `_content_summary`)."""
        result = self._ask(
            name,
            project,
            cancellation,
            lambda client: client.call_tool(tool, arguments, cancellation=cancellation),
        )
        payload: dict = {"content": _content_summary(result.get("content"), keep)}
        # Structured output is any JSON value the negotiated version allows;
        # never restrict it artificially to dict/list (§7).
        if "structuredContent" in result and result["structuredContent"] is not None:
            payload["structuredContent"] = result["structuredContent"]
        return payload

    def _ask(
        self,
        name: str,
        project: Path | None,
        cancellation: Any,
        ask: Callable[[McpClient], Any],
        *,
        again: bool = True,
    ) -> Any:
        """What a server answers on the connection its conversations share.

        When one of them reconnects it, or fails to renew its sign-in, just
        before a request of another leaves, that request was never sent: it
        goes on the connection there is now, or fails with why there is none.
        """
        client = self._client(name, project, cancellation=cancellation)
        try:
            return ask(client)
        except McpError as exc:
            self._failed_call(name, client, exc)
            if again and exc.unsent:
                return self._ask(name, project, cancellation, ask, again=False)
            raise _plain(exc, name)  # noqa: B904 - the same error, or said plainly

    def list_resources(
        self, name: str, project: Path | None = None, *, cancellation: Any = None
    ) -> list[dict]:
        return self._ask(
            name,
            project,
            cancellation,
            lambda client: _with_resources(client, name).list_resources(cancellation=cancellation),
        )

    def read_resource(
        self, name: str, uri: str, project: Path | None = None, *, cancellation: Any = None
    ) -> dict:
        return self._ask(
            name,
            project,
            cancellation,
            lambda client: _with_resources(client, name).read_resource(
                uri, cancellation=cancellation
            ),
        )

    def logs(self, name: str | None = None, limit: int = 50) -> list[dict]:
        """The last `limit` entries, the newest first."""
        with self._lock:
            entries = list(self._logs)
        if name is not None:
            entries = [e for e in entries if e["server"] == name]
        return entries[::-1][:limit]

    # -- testing -----------------------------------------------------------------

    def test(self, name: str, project: Path | None = None) -> dict:
        """Diagnose a saved server with a fresh connection (never raises).

        A fresh client measures what the user changed, not a cached session;
        the connection turns use is left alone. A disabled server can still
        be tested (that is how a user checks it before enabling it).
        """
        row = self._find_row(name)
        if row is None:
            return _failure(
                name,
                None,
                McpError(
                    "MCP_NOT_FOUND", f"unknown MCP server: {name}", hint="server_not_registered"
                ),
            )
        if unbound(row):
            refused = McpError("MCP_NOT_CONNECTED", unbound_message(name), hint=UNBOUND_HINT)
            return _failure(name, row.get("transport"), refused)
        project = project or _own_folder(row)
        self._check_trust(project)
        if not self._trusted(row, project):
            return _failure(
                name,
                row.get("transport"),
                McpError(
                    "MCP_NOT_CONNECTED",
                    f"server {name} is project-scoped and the project is not trusted",
                    hint="project_not_trusted",
                ),
            )
        draft = draft_from_row(row)
        try:
            transport = self._transport_from_draft(draft, row.get("id"))
        except McpError as exc:
            return _failure(name, draft.transport, exc)
        timeout = min(draft.timeout_s or DEFAULT_TIMEOUT_S, TEST_TIMEOUT_CAP_S)
        result = _diagnose(name, draft.transport, transport, timeout)
        if result["ok"]:
            self._log_entry(name, "info", "test ok")
        else:
            self._log_entry(name, "error", f"test failed: {result['message']}")
        return result

    def probe(
        self,
        params: Mapping[str, Any],
        *,
        name: str | None = None,
        scope: str = "global",
    ) -> dict:
        """Test a configuration without saving it (never stores a secret).

        With `name`, `params` is a patch over that saved server (the same
        merge as `update`), so an edit form can test a new URL without
        re-typing a stored token. Raises ValueError/LookupError on invalid
        input; connection failures are reported in the result.
        """
        server_id: str | None = None
        if name is not None:
            existing = self._ctx.mcp_server_repo.find(name, scope)
            if existing is None:
                raise LookupError(name)
            draft = draft_from_row(existing)
            server_id = existing.get("id")
        else:
            draft = ServerDraft()
        draft = apply_patch(draft, params)
        validate_draft(draft)
        try:
            transport = self._transport_from_draft(draft, server_id)
        except McpError as exc:
            return _failure(name, draft.transport, exc)
        timeout = min(draft.timeout_s or DEFAULT_TIMEOUT_S, TEST_TIMEOUT_CAP_S)
        return _diagnose(name, draft.transport, transport, timeout)


def _connect_cancelled(name: str) -> McpError:
    return McpError(
        "MCP_CANCELLED",
        f"the turn was cancelled while MCP server {name} was still connecting; nothing was "
        "sent to it and it keeps connecting in the background",
        hint="cancelled",
    )


def _wait_unless_cancelled(
    event: threading.Event, timeout_s: float, cancellation: Any, name: str
) -> None:
    """`event.wait(timeout_s)`, in slices that end on the turn's cancel."""
    if cancellation is None:
        event.wait(timeout_s)
        return
    deadline = time.monotonic() + timeout_s
    while not event.wait(max(0.0, min(CANCEL_POLL_S, deadline - time.monotonic()))):
        if is_cancelled(cancellation):
            raise _connect_cancelled(name)
        if time.monotonic() >= deadline:
            return


def canonical_root(path: str | Path) -> str:
    """How a project folder is compared and stored (resolved, case per OS)."""
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _own_folder(row: Mapping[str, Any]) -> Path | None:
    """The folder a project's server is tied to: the one it works for when the
    owner acts on it from outside a conversation, in Settings or a terminal."""
    root = row.get("project_root")
    return Path(root) if row.get("scope") == "project" and root else None


def _adopt(state: _ServerState, row: Mapping[str, Any]) -> None:
    """Who sees a server, from its row, before it starts connecting."""
    state.scope = row.get("scope") or "global"
    state.root = row.get("project_root") or ""
    state.owner = row.get("owner") or ""
    state.saved = _saved_as(row)


def _saved_as(row: Mapping[str, Any]) -> str:
    """What a connection is made of; the owner's settings about its tools are not."""
    config = dict(stored_config(row))
    config.pop(tool_permissions.PERMISSIONS_KEY, None)
    config.pop(OWN_CONTENT_KEY, None)
    keys = ("id", "transport", "command", "url", "scope", "project_root")
    return json.dumps([[row.get(key) for key in keys], config], sort_keys=True)


def _untried(row: Mapping[str, Any]) -> _ServerState:
    """The state of a saved server this process has not tried."""
    state = _ServerState(status=STATUS_IDLE if row.get("enabled") else STATUS_DISABLED)
    _adopt(state, row)
    return state


def _failure(
    name: str | None, transport: str | None, exc: McpError, started: float | None = None
) -> dict:
    return {
        "ok": False,
        "server": name,
        "transport": transport,
        "latency_ms": int((time.monotonic() - started) * 1000) if started is not None else None,
        "code": exc.code,
        "error": exc.code,  # legacy key (CLI, earlier clients)
        "message": exc.message,
        "http_status": exc.http_status,
        "hint": exc.hint or _HINTS.get(exc.code),
        "retryable": exc.retryable,
        "tools": 0,
    }


def _diagnose(
    name: str | None, transport_name: str | None, transport: McpTransport, timeout_s: float
) -> dict:
    started = time.monotonic()
    client = McpClient(transport, timeout_s=timeout_s)
    try:
        client.connect()
        tools = client.list_tools()
        latency = int((time.monotonic() - started) * 1000)
        capabilities = client.capabilities
        partial = {"tools": tools.partial}
        resources = _optional_count(client, "resources", capabilities, partial)
        prompts = _optional_count(client, "prompts", capabilities, partial)
    except McpError as exc:
        return _failure(name, transport_name, exc, started)
    finally:
        with contextlib.suppress(Exception):
            client.close()
        with contextlib.suppress(Exception):
            transport.close()
    info = client.server_info or {}
    return {
        "ok": True,
        "server": name,
        "transport": transport_name,
        "latency_ms": latency,
        "server_info": {
            "name": info.get("name") if isinstance(info.get("name"), str) else None,
            "version": info.get("version") if isinstance(info.get("version"), str) else None,
        },
        "serverInfo": info,  # legacy key
        "protocol_version": client.protocol_version,
        "tools": len(tools),
        "names": [t.name for t in tools],
        "resources": resources,
        "prompts": prompts,
        # The lists that may lack some, with why: their count is «at least».
        "partial": {kind: why for kind, why in partial.items() if why is not None},
    }


def _optional_count(
    client: McpClient, kind: str, capabilities: dict, partial: dict[str, str | None]
) -> int | None:
    """Count resources/prompts when the server advertises them; None otherwise."""
    if kind not in capabilities:
        return None
    try:
        items = client.list_resources() if kind == "resources" else client.list_prompts()
    except McpError:
        return None
    partial[kind] = items.partial
    return len(items)


#: What a result's media may take (2026-12 review): beyond this an item is
#: named, with its size, but not kept.
MAX_KEPT_ITEMS = 8
MAX_KEPT_BYTES = 16 * 1024 * 1024


def _content_summary(content, keep=None) -> list[dict]:
    """The content of a tool result, for the model: every item is accounted for.

    Text stays text. An image, audio or embedded file (base64) is never inlined:
    `keep(data, mime, label)` stores it and returns its address (an artifact
    the model can look at or present), or the address and a note when the
    model is not shown it (an image no request can carry), and without a
    keeper (or past the limits) the item is named with its type and size. An
    embedded resource keeps its uri and its text; a resource link its uri and
    name. Only text was kept before, and a resource's uri was read from the
    wrong place, so a screenshot or a file a connector returned vanished.
    """
    import base64

    if not isinstance(content, list):
        return []
    summary: list[dict] = []
    kept = 0
    for index, item in enumerate(content):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            summary.append({"type": "text", "text": item["text"]})
            continue
        if kind == "resource_link":
            link = {"type": "resource_link", "uri": item.get("uri")}
            for key, out in (
                ("name", "name"),
                ("mimeType", "mime_type"),
                ("description", "description"),
            ):
                if isinstance(item.get(key), str):
                    link[out] = item[key]
            summary.append(link)
            continue
        if kind == "resource":
            resource = item.get("resource") if isinstance(item.get("resource"), dict) else {}
            entry = {"type": "resource", "uri": resource.get("uri") or item.get("uri")}
            mime = resource.get("mimeType")
            if isinstance(mime, str):
                entry["mime_type"] = mime
            if isinstance(resource.get("text"), str):
                entry["text"] = resource["text"]
                summary.append(entry)
                continue
            encoded = resource.get("blob")
        elif kind in ("image", "audio"):
            entry = {"type": kind}
            mime = item.get("mimeType")
            if isinstance(mime, str):
                entry["mime_type"] = mime
            encoded = item.get("data")
        else:
            summary.append(
                {"type": str(kind or "unknown"), "note": "content of this type is not shown"}
            )
            continue
        if not isinstance(encoded, str) or not encoded:
            summary.append(entry)
            continue
        size = len(encoded) * 3 // 4
        entry["bytes"] = size
        if keep is None:
            entry["note"] = "not kept: this caller keeps no files"
        elif kept >= MAX_KEPT_ITEMS or size > MAX_KEPT_BYTES:
            entry["note"] = "not kept: past the limit for one result"
        else:
            try:
                data = base64.b64decode(encoded, validate=False)
                entry["bytes"] = len(data)
                kept_as = keep(data, str(mime or ""), f"{kind}-{index + 1}")
                if isinstance(kept_as, tuple):  # kept, with what the model should know
                    kept_as, entry["note"] = kept_as
                entry["artifact"] = kept_as
                kept += 1
            except Exception as exc:  # unreadable or unstorable: say so, keep going
                entry["note"] = f"not kept: {type(exc).__name__}"
        summary.append(entry)
    return summary


__all__ = [
    "STATUSES",
    "STATUS_CONNECTED",
    "STATUS_CONNECTING",
    "STATUS_DISABLED",
    "STATUS_ERROR",
    "STATUS_IDLE",
    "STATUS_REAUTH",
    "TRANSPORTS",
    "TRANSPORT_HTTP",
    "TRANSPORT_STDIO",
    "TRANSPORT_STDLIO",
    "InProcessTransport",
    "McpService",
    "canonical_root",
]
