"""Unit tests for auth JWT minting, password hashing, and role assignment.

DB-free: exercises jwt_utils + repository helper functions directly. The auth
code reads the module-level `settings` singleton, so we monkeypatch its
attributes (the global mock_settings fixture yields a *separate* Settings()).
"""

import jwt
import pytest

from src.backend.core.config import settings
from src.backend.auth import jwt_utils
from src.backend.auth.repository import PasswordTooLong, hash_password, verify_password


@pytest.fixture
def auth_settings(monkeypatch):
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "unit-test-secret")
    monkeypatch.setattr(settings, "JWT_EXPIRY_HOURS", 24)
    return settings


def test_token_roundtrip(auth_settings):
    token = jwt_utils.create_access_token(
        {"id": "u-1", "email": "a@b.com", "role": "user", "display_name": "A"}
    )
    decoded = jwt.decode(token, "unit-test-secret", algorithms=["HS256"])
    assert decoded["sub"] == "u-1"
    assert decoded["email"] == "a@b.com"
    assert decoded["role"] == "user"
    assert decoded["name"] == "A"


def test_token_wrong_secret_rejected(auth_settings):
    token = jwt_utils.create_access_token({"id": "u-1", "email": "a@b.com", "role": "user"})
    with pytest.raises(jwt.PyJWTError):
        jwt.decode(token, "a-different-secret", algorithms=["HS256"])


def test_password_hash_roundtrip():
    hashed = hash_password("S3cretpw!")
    assert hashed != "S3cretpw!"
    assert verify_password("S3cretpw!", hashed) is True
    assert verify_password("wrong-password", hashed) is False


def test_hash_password_refuses_73_ascii_bytes():
    with pytest.raises(PasswordTooLong, match="^password longer than 72 bytes$"):
        hash_password("a" * 73)


def test_hash_password_refuses_74_utf8_bytes():
    with pytest.raises(PasswordTooLong):
        hash_password("é" * 37)


def test_hash_password_accepts_72_utf8_bytes():
    hashed = hash_password("é" * 36)
    assert verify_password("é" * 36, hashed) is True


def test_verify_password_handles_missing_hash():
    # google-only accounts have no password hash
    assert verify_password("anything", None) is False
    assert verify_password("anything", "") is False
