"""Password hashing with argon2 (argon2-cffi defaults)."""

from argon2 import PasswordHasher

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """The argon2 hash of `password`, as stored in `User.password_hash`."""
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """True if `password` matches; False on a mismatch or a malformed hash (never raises).

    argon2-cffi raises several types for a bad hash (VerificationError, InvalidHashError,
    UnicodeEncodeError for non-ASCII input, ...), so any Exception means "does not verify".
    """
    try:
        return _hasher.verify(password_hash, password)
    except Exception:
        return False
