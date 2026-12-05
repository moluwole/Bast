"""Keys derived from APP_KEY, one per purpose, so no two features ever share a key.

Kept dependency-free (the standard library and the settings) so any feature can use it without pulling in
another feature's package or extra: `bast.jobs.envelope` re-exports it for the jobs, mail and storage code
that always imported it from there.
"""

import hashlib
import hmac

from bast.settings import get_settings


def derived_key(label: bytes) -> bytes | None:
    """A key for one purpose (`label`), derived from APP_KEY with HMAC-SHA256; None without APP_KEY,
    and None for an APP_KEY that is empty or shorter than `MIN_APP_KEY_BYTES` (treated as unset: a
    key that can be guessed must not make anything computable)."""
    from bast.modules.auth import MIN_APP_KEY_BYTES

    app_key = get_settings().app_key
    if app_key is None:
        return None
    secret = app_key.get_secret_value().encode()
    if len(secret) < MIN_APP_KEY_BYTES:
        return None
    return hmac.new(secret, label, hashlib.sha256).digest()
