"""Wire compatibility with the previous build, plus app.core.crypto's guards.

The two fixtures below were produced by the Veloce 0.12.1 implementation the
app used before the FastAPI port (``hash_password`` and ``encode_jwt``). If
either stops verifying, every stored password or every live session breaks on
deploy.
"""

from __future__ import annotations

import pytest

from app.core.crypto import JWTError, decode_jwt, encode_jwt, hash_password, verify_password
from app.core.security import read_session_token
from app.models.account import SessionClaims

PREVIOUS_BUILD_HASH = (
    "scrypt$32768:8:1$2UkQJWSpxx5zak1kIgw7uw$"
    "u7YFjVqb3D8rqRbDCu05sgJklgvRaxj-mWqP9W_1lfHR22KT-qopxi_Hhzf0nTZ5piGjANzEtu5VN0sK-5-_pQ"
)
PREVIOUS_BUILD_PASSWORD = "correct horse battery"

#: Claims {"sub": "acc-1", "pid": "me", "nm": "Priya Sharma", "iat": 1700000000,
#: "exp": 4102444800}, signed HS256 with SECRET.
PREVIOUS_BUILD_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJhY2MtMSIsInBpZCI6Im1lIiwibm0iOiJQcml5YSBTaGFybWEiLCJpYXQiOjE3MDAwMDAwMDAs"
    "ImV4cCI6NDEwMjQ0NDgwMH0.enaX3Dcju4hz5-wqk99K5WmaX81fUO6oRFYYLvZ94Cg"
)
SECRET = "test-secret-that-is-long-enough-to-sign"


def test_a_password_hashed_by_the_previous_build_still_verifies() -> None:
    assert verify_password(PREVIOUS_BUILD_HASH, PREVIOUS_BUILD_PASSWORD)
    assert not verify_password(PREVIOUS_BUILD_HASH, "wrong")


def test_new_hashes_use_the_same_stored_format() -> None:
    method, params, _salt, _hash = hash_password("anything").split("$")
    assert (method, params) == ("scrypt", "32768:8:1")


def test_a_session_minted_by_the_previous_build_still_reads() -> None:
    assert read_session_token(PREVIOUS_BUILD_TOKEN, SECRET) == SessionClaims(
        account_id="acc-1", person_id="me", name="Priya Sharma"
    )


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "scrypt",
        "pbkdf2:sha256$600000$c2FsdA$aGFzaA",  # a method this app never wrote
        "scrypt$1024:8:1$c2FsdA$aGFzaA",  # cost below the floor
        "scrypt$1048577:8:1$c2FsdA$aGFzaA",  # cost above the ceiling
        "scrypt$32768:8$c2FsdA$aGFzaA",  # missing parameter
        "scrypt$32768:8:1$!!!$???",  # not base64
    ],
)
def test_a_malformed_stored_hash_is_false_not_an_exception(stored: str) -> None:
    assert verify_password(stored, "anything") is False


def test_an_empty_password_cannot_be_hashed() -> None:
    with pytest.raises(ValueError):
        hash_password("")


def test_a_misconfigured_decode_raises_value_error_not_jwt_error() -> None:
    token = encode_jwt({"sub": "a"}, SECRET)
    with pytest.raises(ValueError):
        decode_jwt(token, SECRET, algorithms=[])
    with pytest.raises(ValueError):
        decode_jwt(token, "", algorithms=["HS256"])
    with pytest.raises(JWTError):
        decode_jwt(token, "a-different-secret-of-a-decent-length", algorithms=["HS256"])
