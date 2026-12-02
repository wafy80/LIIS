"""Password hashing with stdlib ``hashlib.scrypt`` (memory-hard, no dependencies).

Stored format: ``scrypt$N$r$p$<salt_b64>$<hash_b64>``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

_N = 2**15
_R = 8
_P = 1
_DKLEN = 32
_MAXMEM = 128 * 1024 * 1024
MIN_PASSWORD_LENGTH = 10


class WeakPassword(ValueError):
    """Password does not meet the policy."""


def check_policy(password: str) -> None:
    """Raise :class:`WeakPassword` if ``password`` is too weak."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPassword(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > 256:
        raise WeakPassword("Password is too long (max 256 characters).")
    if password.lower() == password or password.isdigit():
        raise WeakPassword("Password must mix upper/lower case letters or include digits/symbols.")


def hash_password(password: str) -> str:
    """Return a salted scrypt hash string for ``password``."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P,
                            dklen=_DKLEN, maxmem=_MAXMEM)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(digest)}"


# Dummy hash used to equalise timing when the user does not exist.
_DUMMY = hash_password("dummy-password-for-timing")


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time verification of ``password`` against ``stored``."""
    candidate = stored or _DUMMY
    try:
        scheme, n, r, p, salt_b64, hash_b64 = candidate.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r),
                                p=int(p), dklen=len(expected), maxmem=_MAXMEM)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected) and stored is not None
