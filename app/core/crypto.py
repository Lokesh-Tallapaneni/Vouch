"""Session-token signing and password hashing.

Both are wire-compatible with what the app used before it moved to FastAPI,
so the port signs nobody out and locks nobody out:

* **Tokens** are standard HS256 JWTs. Signing and verification go through
  PyJWT rather than hand-rolled HMAC; a token minted by the previous build is
  an ordinary JWT and verifies here unchanged.
* **Password hashes** keep the stored format ``scrypt$n:r:p$salt$hash``
  (URL-safe base64, no padding) with the same cost parameters, so every hash
  already in the graph still verifies. ``tests/core/test_crypto.py`` pins
  both against values produced by the previous implementation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections.abc import Mapping, Sequence
from typing import Any

import jwt

#: Every way a token can be untrustworthy (bad signature, expiry, unlisted
#: algorithm, malformed segments) raises a subclass of this.
JWTError = jwt.PyJWTError

# scrypt cost: n=2**15, r=8, p=1 is a ~32 MiB working set (RFC 7914, OWASP).
_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SALT_BYTES = 16
# Bounds on parameters read back from storage, so a tampered row cannot ask
# verify_password for a gigabyte of memory or a trivially weak derivation.
_MIN_SCRYPT_N, _MAX_SCRYPT_N = 2**14, 2**20
_MAX_SCRYPT_R = 32
_MAX_SCRYPT_P = 16


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _scrypt(password: bytes, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password, salt=salt, n=n, r=r, p=p, dklen=_SCRYPT_DKLEN, maxmem=256 * n * r * p
    )


def encode_jwt(claims: Mapping[str, Any], secret: str, *, alg: str = "HS256") -> str:
    """Sign ``claims`` into a compact JWT."""
    if not secret:
        raise ValueError("secret must be non-empty")
    return jwt.encode(dict(claims), secret, algorithm=alg)


def decode_jwt(token: str, secret: str, *, algorithms: Sequence[str]) -> dict[str, Any]:
    """Verify and decode a token, or raise :data:`JWTError`.

    An empty allow-list or an empty secret is a misconfigured caller, not an
    untrustworthy token, so it raises ``ValueError`` instead -- a real bug
    must not be downgraded to an ordinary "signed out".
    """
    if not algorithms:
        raise ValueError("algorithms allow-list is required and must be non-empty")
    if not secret:
        raise ValueError("secret must be non-empty")
    claims: dict[str, Any] = jwt.decode(token, secret, algorithms=list(algorithms))
    return claims


def hash_password(password: str) -> str:
    """Derive a salted scrypt verifier, encoded for storage."""
    raw = password.encode("utf-8")
    if not raw:
        raise ValueError("password must be non-empty")
    salt = secrets.token_bytes(_SALT_BYTES)
    derived = _scrypt(raw, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    params = f"{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}"
    return f"scrypt${params}${_b64encode(salt)}${_b64encode(derived)}"


def verify_password(stored: str, candidate: str) -> bool:
    """Check ``candidate`` against a stored verifier in constant time.

    Returns False, never raises, for a wrong password, a malformed or
    unknown-method hash, or out-of-bounds parameters.
    """
    raw = candidate.encode("utf-8")
    if not stored or not raw:
        return False
    try:
        method, params, salt_b64, hash_b64 = stored.split("$", 3)
        n, r, p = (int(part) for part in params.split(":"))
        salt = _b64decode(salt_b64)
        expected = _b64decode(hash_b64)
    except ValueError:
        return False
    if method != "scrypt" or len(expected) != _SCRYPT_DKLEN:
        return False
    if not (_MIN_SCRYPT_N <= n <= _MAX_SCRYPT_N and 1 <= r <= _MAX_SCRYPT_R):
        return False
    if not 1 <= p <= _MAX_SCRYPT_P:
        return False
    try:
        derived = _scrypt(raw, salt, n, r, p)
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(derived, expected)
