"""Copy a key you typed to another environment (plan «Entornos», E7c, D30).

Your library carries a provider or a connector to every environment, but not
its key: each one shows «Falta conectar». Instead of typing it again there,
the origin Engine seals the key for the destination's public key and the
destination opens it with its private one (`sealed.py`). The desktop app's
main process asks for the envelope and hands it over; the window never sees
the key nor the envelope, and the Gateway relays it without keeping it.

Only what the owner typed by hand is exported: a provider's API key and a
remote connector's token, secret headers, secret URL and own OAuth client
secret. Never an OAuth token (a sign-in is done again in each environment,
some services revoke a token used from two places), never the environment's
private key, never the link's tokens. An `env://NAME` reference already
travels with the definition: there is nothing to copy.

A provider is the same in both places by its library key (R31); a connector
by its name.
"""

from __future__ import annotations

from typing import Any

from rinari.library.sealed import SealError, open_sealed, public_key_bytes, seal

#: What can be copied, as the library calls it.
KINDS = ("provider", "mcp_remote")


class CopyError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SecretCopy:
    def __init__(self, services: Any, identity: Any) -> None:
        self._services = services
        self._identity = identity

    @property
    def _ctx(self) -> Any:
        return self._services.ctx

    def _here(self) -> str:
        return str((self._identity.describe() or {}).get("id") or "")

    # -- origin ------------------------------------------------------------------------

    def export(self, kind: str, key: str, to: dict[str, Any]) -> dict[str, Any]:
        destination = to.get("id")
        if not isinstance(destination, str) or not destination:
            raise CopyError("INVALID_PARAMS", "Param 'to' needs the environment's id.")
        if destination == self._here():
            raise CopyError("INVALID_PARAMS", "The key is already here.")
        if kind not in KINDS:
            raise CopyError("INVALID_PARAMS", f"Param 'kind' must be one of {', '.join(KINDS)}.")
        try:
            # No secret is read for a destination that could not open it.
            public_key_bytes(to.get("public_key"))
        except SealError as exc:
            raise CopyError(exc.code, exc.message) from exc
        if kind == "provider":
            values = self._provider_values(key)
        elif kind == "mcp_remote":
            values = self._connector_values(key)
        else:
            raise CopyError("INVALID_PARAMS", f"Param 'kind' must be one of {', '.join(KINDS)}.")
        slot = f"{kind}:{key}"
        try:
            envelope = seal(
                {"kind": kind, "key": key, "values": values},
                origin=self._here(),
                destination=destination,
                slot=slot,
                public_key=to.get("public_key"),
            )
        except SealError as exc:
            raise CopyError(exc.code, exc.message) from exc
        return {"envelope": envelope, "fields": sorted(_fields(values))}

    def _provider(self, key: str) -> Any:
        from rinari.library.kinds import provider_key

        for record in self._ctx.provider_repo.list():
            if provider_key(record) == key:
                return record
        raise CopyError("NOT_FOUND", "That provider is not here.")

    def _provider_values(self, key: str) -> dict[str, Any]:
        record = self._provider(key)
        if record.auth_method == "oauth":
            raise CopyError(
                "NOT_COPYABLE",
                "A subscription sign-in is not copied: sign in again in that environment.",
            )
        if record.auth_method in ("none", "external-cli"):
            raise CopyError("NOTHING_TO_COPY", "That provider has no key.")
        credential = self._ctx.provider_repo.get_credential(record.id)
        ref = getattr(credential, "secret_ref", None)
        if not isinstance(ref, str) or not ref:
            raise CopyError("NOTHING_TO_COPY", "That provider has no key here either.")
        if ref.startswith("env://"):
            raise CopyError(
                "NOTHING_TO_COPY",
                f"It reads its key from {ref[len('env://') :]}: set that variable there.",
            )
        return {"api_key": self._resolve(ref)}

    def _connector_values(self, name: str) -> dict[str, Any]:
        from rinari.mcp.config import TRANSPORT_HTTP, is_owned_ref, stored_config

        row = self._ctx.mcp_server_repo.find(name, "global")
        if row is None or row.get("transport") != TRANSPORT_HTTP:
            raise CopyError("NOT_FOUND", "That remote connector is not here.")
        config = stored_config(row)

        def read(ref: Any) -> str | None:
            return self._resolve(ref) if isinstance(ref, str) and is_owned_ref(ref) else None

        values: dict[str, Any] = {}
        if url := read(config.get("url_ref")):
            values["url"] = url
        auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
        if token := read(auth.get("token_ref")):
            values["token"] = token
        if client_secret := read(auth.get("client_secret_ref")):
            values["client_secret"] = client_secret
        headers = config.get("headers") if isinstance(config.get("headers"), dict) else {}
        secret_headers = {
            header: value
            for header, spec in headers.items()
            if isinstance(spec, dict) and (value := read(spec.get("ref")))
        }
        if secret_headers:
            values["headers"] = secret_headers
        if not values:
            raise CopyError("NOTHING_TO_COPY", "That connector has no key typed here.")
        return values

    def _resolve(self, ref: str) -> str:
        try:
            return str(self._services.credentials.resolve(ref))
        except Exception as exc:
            raise CopyError("SECRET_UNAVAILABLE", "The key cannot be read here now.") from exc

    # -- destination ---------------------------------------------------------------------

    def import_(self, envelope: Any) -> dict[str, Any]:
        private = self._identity.private_key()
        if private is None:
            raise CopyError(
                "NO_PRIVATE_KEY",
                "This environment has no usable key store to receive a secret: type it here.",
            )
        try:
            header, payload = open_sealed(envelope, private_key=private, here=self._here())
        except SealError as exc:
            raise CopyError(exc.code, exc.message) from exc
        kind, key, values = payload.get("kind"), payload.get("key"), payload.get("values")
        if (
            kind not in KINDS
            or not isinstance(key, str)
            or not isinstance(values, dict)
            or header["slot"] != f"{kind}:{key}"
        ):
            raise CopyError("INVALID_ENVELOPE", "The sealed secret does not say what it is for.")
        if kind == "provider":
            filled = self._provider_import(key, values)
        else:
            filled = self._connector_import(key, values)
        return {"kind": kind, "key": key, "filled": filled, "from": header["from"]}

    def _provider_import(self, key: str, values: dict[str, Any]) -> list[str]:
        secret = values.get("api_key")
        if not isinstance(secret, str) or not secret:
            raise CopyError("INVALID_ENVELOPE", "The sealed secret has no key.")
        try:
            record = self._provider(key)
        except CopyError as exc:
            raise CopyError(
                "NOT_FOUND", "That provider has not arrived here yet: wait for the library."
            ) from exc
        if record.auth_method != "api-key":
            raise CopyError("NOT_COPYABLE", "That provider does not use a key here.")
        self._services.providers.apply_update(record.id, secret=secret)
        return ["api_key"]

    def _connector_import(self, name: str, values: dict[str, Any]) -> list[str]:
        try:
            return self._services.mcp.restore_secrets(name, values)
        except LookupError as exc:
            raise CopyError(
                "NOT_FOUND", "That connector has not arrived here yet: wait for the library."
            ) from exc
        except ValueError as exc:
            raise CopyError("INVALID_ENVELOPE", str(exc)) from exc


def _fields(values: dict[str, Any]) -> list[str]:
    fields = [field for field in values if field != "headers"]
    headers = values.get("headers")
    if isinstance(headers, dict):
        fields += [f"header:{name}" for name in headers]
    return fields


__all__ = ["KINDS", "CopyError", "SecretCopy"]
