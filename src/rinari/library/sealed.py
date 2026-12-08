"""A secret sealed for one environment (plan «Entornos», E7c, R7, D30).

Copying an API key to another environment never shows it to anyone in
between: the origin Engine seals it for the destination's public key (the
X25519 key of its hello) and only the destination's private key, which never
leaves its credential store, opens it. The desktop app's main process carries
the envelope; the Gateway relays it and keeps nothing (R25).

The envelope is bound to its origin, its destination and the secret's slot
(authenticated data): one sealed for an environment cannot be imported by
another, nor passed off as a different secret.

Scheme: ephemeral X25519, HKDF-SHA256 (salt: both public keys), then
ChaCha20-Poly1305 with the header as authenticated data.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any

VERSION = 1
ALGORITHM = "x25519-hkdf-sha256-chacha20poly1305"
KEY_PREFIX = "x25519:"
_INFO = b"rinari secret copy v1"
#: Header fields, in this order, are the authenticated data.
_HEADER = ("v", "alg", "from", "to", "slot")


class SealError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: Any, what: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise SealError("INVALID_ENVELOPE", f"The envelope has no {what}.")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, binascii.Error) as exc:
        raise SealError("INVALID_ENVELOPE", f"The envelope's {what} is not base64.") from exc


def public_key_bytes(public_key: Any) -> bytes:
    """`x25519:<base64url>` from a hello → the raw 32 bytes."""
    if not isinstance(public_key, str) or not public_key.startswith(KEY_PREFIX):
        raise SealError("NO_PUBLIC_KEY", "That environment has no key to receive a secret.")
    raw = _unb64(public_key[len(KEY_PREFIX) :], "public key")
    if len(raw) != 32:
        raise SealError("NO_PUBLIC_KEY", "That environment's key is not an X25519 key.")
    return raw


def _aad(header: dict[str, Any]) -> bytes:
    return json.dumps([header[field] for field in _HEADER], separators=(",", ":")).encode()


def _key(shared: bytes, ephemeral: bytes, recipient: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=ephemeral + recipient, info=_INFO
    ).derive(shared)


def seal(
    payload: dict[str, Any], *, origin: str, destination: str, slot: str, public_key: str
) -> dict[str, Any]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    recipient = public_key_bytes(public_key)
    ephemeral = X25519PrivateKey.generate()
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(recipient))
    epk = ephemeral.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    header = {"v": VERSION, "alg": ALGORITHM, "from": origin, "to": destination, "slot": slot}
    nonce = os.urandom(12)
    data = ChaCha20Poly1305(_key(shared, epk, recipient)).encrypt(
        nonce, json.dumps(payload, separators=(",", ":")).encode(), _aad(header)
    )
    return {**header, "epk": _b64(epk), "nonce": _b64(nonce), "data": _b64(data)}


def open_sealed(
    envelope: Any, *, private_key: bytes, here: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The header and the payload, or SealError. Only `here` may open it."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    if not isinstance(envelope, dict):
        raise SealError("INVALID_ENVELOPE", "The envelope must be an object.")
    if envelope.get("v") != VERSION or envelope.get("alg") != ALGORITHM:
        raise SealError("INVALID_ENVELOPE", "This version of Rinari cannot open that envelope.")
    header = {field: envelope.get(field) for field in _HEADER}
    if not all(
        isinstance(header[field], str) and header[field] for field in ("from", "to", "slot")
    ):
        raise SealError("INVALID_ENVELOPE", "The envelope does not say where it goes.")
    if header["to"] != here:
        raise SealError("WRONG_ENVIRONMENT", "That secret was sealed for another environment.")
    key = X25519PrivateKey.from_private_bytes(private_key)
    recipient = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    epk = _unb64(envelope.get("epk"), "ephemeral key")
    if len(epk) != 32:
        raise SealError("INVALID_ENVELOPE", "The envelope's ephemeral key is not X25519.")
    shared = key.exchange(X25519PublicKey.from_public_bytes(epk))
    try:
        plain = ChaCha20Poly1305(_key(shared, epk, recipient)).decrypt(
            _unb64(envelope.get("nonce"), "nonce"),
            _unb64(envelope.get("data"), "data"),
            _aad(header),
        )
    except InvalidTag as exc:
        raise SealError(
            "SEAL_MISMATCH",
            "The secret does not open here: it was sealed for another key or changed on the way.",
        ) from exc
    try:
        payload = json.loads(plain)
    except ValueError as exc:
        raise SealError("INVALID_ENVELOPE", "The sealed secret is not readable.") from exc
    if not isinstance(payload, dict):
        raise SealError("INVALID_ENVELOPE", "The sealed secret is not readable.")
    return header, payload


__all__ = ["ALGORITHM", "VERSION", "SealError", "open_sealed", "public_key_bytes", "seal"]
