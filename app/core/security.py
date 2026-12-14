"""Security primitives: Argon2id hashing, opaque token generation, HMAC digests."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import settings

_ph = PasswordHasher()


def hash_password(password: str) -> str:
    """Hash a plaintext password with Argon2id."""
    return _ph.hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, str | None]:
    """Verify a password against its hash.

    Returns (valid, new_hash_if_rehash_needed).
    """
    try:
        _ph.verify(password_hash, password)
        if _ph.check_needs_rehash(password_hash):
            return True, _ph.hash(password)
        return True, None
    except (VerificationError, InvalidHashError):
        return False, None


def generate_token(byte_length: int = 32) -> str:
    """Generate a cryptographically random URL-safe token."""
    return secrets.token_urlsafe(byte_length)


def compute_token_digest(token: str) -> str:
    """Compute HMAC-SHA256 digest of a token with pepper."""
    return hmac.new(
        key=settings.auth_token_pepper.get_secret_value().encode("utf-8"),
        msg=token.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()


def generate_csrf_token() -> str:
    """Generate a random CSRF token."""
    return generate_token(32)


def constant_time_compare(a: str, b: str) -> bool:
    """Constant-time string comparison."""
    return hmac.compare_digest(a, b)
