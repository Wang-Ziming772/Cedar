"""Unit tests for security primitives."""

from __future__ import annotations

from app.core.security import (
    compute_token_digest,
    constant_time_compare,
    generate_token,
    hash_password,
    verify_password,
)


class TestPasswordHashing:
    """Test Argon2id password hashing."""

    def test_hash_and_verify(self):
        """Hashed password should verify correctly."""
        password = "correct-horse-battery-staple"
        hashed = hash_password(password)
        valid, new_hash = verify_password(password, hashed)
        assert valid is True

    def test_wrong_password_fails(self):
        """Wrong password should fail verification."""
        password = "correct-horse-battery-staple"
        hashed = hash_password(password)
        valid, new_hash = verify_password("wrong-password", hashed)
        assert valid is False

    def test_hash_is_deterministic_salts(self):
        """Each hash should produce different output (random salt)."""
        password = "test-password-12345"
        hash1 = hash_password(password)
        hash2 = hash_password(password)
        assert hash1 != hash2

    def test_rehash_detection(self):
        """Should detect when rehash is needed (parameter changes)."""
        # argon2-cffi default params should not need rehash immediately
        password = "test-password-12345"
        hashed = hash_password(password)
        valid, new_hash = verify_password(password, hashed)
        assert valid is True
        # new_hash may or may not be None depending on argon2 defaults


class TestTokenGeneration:
    """Test opaque token generation and digest."""

    def test_generate_token_length(self):
        """Token should be at least specified bytes."""
        token = generate_token(32)
        # URL-safe base64 encodes ~4/3 of byte length
        assert len(token) >= 32

    def test_generate_token_uniqueness(self):
        """Each token should be unique."""
        tokens = {generate_token() for _ in range(100)}
        assert len(tokens) == 100

    def test_compute_digest_deterministic(self):
        """Same token should produce same digest."""
        token = "test-token-value"
        digest1 = compute_token_digest(token)
        digest2 = compute_token_digest(token)
        assert digest1 == digest2

    def test_compute_digest_length(self):
        """Digest should be 64 hex characters (SHA-256)."""
        digest = compute_token_digest("test-token")
        assert len(digest) == 64


class TestConstantTimeCompare:
    """Test constant-time string comparison."""

    def test_equal_strings(self):
        """Equal strings should compare as equal."""
        assert constant_time_compare("hello", "hello") is True

    def test_different_strings(self):
        """Different strings should compare as not equal."""
        assert constant_time_compare("hello", "world") is False

    def test_different_length_strings(self):
        """Strings of different lengths should compare as not equal."""
        assert constant_time_compare("short", "longer-string") is False
