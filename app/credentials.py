"""Seal service credentials against a deployment key and an immutable resource binding."""

import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class CredentialUnavailable(Exception):
    pass


def _cipher() -> AESGCM:
    key = os.getenv("AET_MASTER_KEY", "")
    if len(key) != 64 or any(c not in "0123456789abcdefABCDEF" for c in key):
        raise CredentialUnavailable("missing or invalid deployment key")
    return AESGCM(bytes.fromhex(key))


def seal(value: str, binding: str) -> bytes:
    if not value or not binding:
        raise ValueError("empty credential or binding")
    nonce = secrets.token_bytes(12)
    return nonce + _cipher().encrypt(nonce, value.encode(), binding.encode())


def unseal(blob: bytes, binding: str) -> str:
    if len(blob) <= 28 or not binding:
        raise CredentialUnavailable("invalid credential")
    try:
        return _cipher().decrypt(blob[:12], blob[12:], binding.encode()).decode()
    except (InvalidTag, UnicodeError):
        raise CredentialUnavailable("credential unavailable") from None
