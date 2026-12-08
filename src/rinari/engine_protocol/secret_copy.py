"""`secret.export` and `secret.import` (plan «Entornos», E7c, D30).

- `secret.export {kind: provider | mcp_remote, key, to: {id, public_key}}` →
  `{envelope, fields}`: the key of a provider (by its library key) or of a
  remote connector (by its name), sealed for that environment only.
- `secret.import {envelope}` → `{kind, key, filled, from}`: opened here with
  this environment's private key and stored in its slot.

The desktop app's main process takes the destination's public key from that
environment's hello, never from the window; neither the key nor the envelope
reaches a window, and nothing here logs either.
"""

from __future__ import annotations

from typing import Any

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.library.secrets import CopyError, SecretCopy


def _error(exc: CopyError) -> EngineProtocolError:
    code = INVALID_PARAMS if exc.code == "INVALID_PARAMS" else exc.code
    return EngineProtocolError(code, exc.message)


class SecretCopyMethods:
    def __init__(self, services: Any, identity: Any) -> None:
        self._copy = SecretCopy(services, identity)

    def register(self, dispatcher: Any) -> None:
        dispatcher.register("secret.export", self.export)
        dispatcher.register("secret.import", self.import_)

    def export(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        kind, key, to = params.get("kind"), params.get("key"), params.get("to")
        if not isinstance(kind, str) or not isinstance(key, str) or not key:
            raise EngineProtocolError(INVALID_PARAMS, "Params 'kind' and 'key' are required.")
        if not isinstance(to, dict):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'to' must be {id, public_key} of the destination."
            )
        try:
            return self._copy.export(kind, key, to)
        except CopyError as exc:
            raise _error(exc) from exc

    def import_(self, params: dict[str, Any]) -> dict[str, Any]:
        envelope = (params or {}).get("envelope")
        if not isinstance(envelope, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'envelope' is required.")
        try:
            return self._copy.import_(envelope)
        except CopyError as exc:
            raise _error(exc) from exc


__all__ = ["SecretCopyMethods"]
