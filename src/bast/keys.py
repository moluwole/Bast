"""The keyring: which secrets sign and encrypt, and which may only verify and decrypt.

APP_KEY is the only key that signs or encrypts. To rotate it without breaking what is already
signed or encrypted, set APP_KEY_NEXT (staged: it only verifies and decrypts, so every server can
learn it before it is promoted) and, after promoting, APP_KEY_PREVIOUS (a comma-separated list of
retired keys that still verify and decrypt until nothing signed with them is left).

`candidate_keys` is the order a reader tries: current, then next, then the previous keys as listed.
Each purpose gets its own key, derived from a secret with HMAC-SHA256 over a label, so a key made
for one purpose is useless for another.

No key value is ever put in an error, a log line or a repr: `check_keys` names a key by its place
("APP_KEY_PREVIOUS entry 2"), never by its value.
"""

import hashlib
import hmac

from bast.errors import ConfigurationError
from bast.settings import Settings, get_settings


def _min_bytes() -> int:
    # Imported here: `bast.modules.auth` imports from this package's neighbours, so a top-level
    # import would be a cycle.
    from bast.modules.auth import MIN_APP_KEY_BYTES

    return MIN_APP_KEY_BYTES


def _derive(secret: str, label: bytes) -> bytes:
    return hmac.new(secret.encode(), label, hashlib.sha256).digest()


def _usable(secret: str) -> bool:
    return len(secret.encode()) >= _min_bytes()


def key_from(raw: str, label: bytes) -> bytes:
    """The key for `label` derived from a raw secret given outside the settings (an old APP_KEY an
    operator types to open what it sealed), exactly as the keyring derives one. ValueError, naming
    the minimum and never the value, when it is shorter than `MIN_APP_KEY_BYTES`."""
    if not _usable(raw):
        raise ValueError(f"An APP_KEY is at least {_min_bytes()} bytes")
    return _derive(raw, label)


def previous_keys(settings: Settings) -> tuple[str, ...]:
    """The raw APP_KEY_PREVIOUS secrets, in the order listed, each stripped and empty entries dropped."""
    raw = settings.app_key_previous
    return () if raw is None else split_keys(raw.get_secret_value())


def split_keys(raw: str) -> tuple[str, ...]:
    """A comma-separated key list as `APP_KEY_PREVIOUS` holds it: each entry stripped, empty ones dropped."""
    return tuple(part for part in (item.strip() for item in raw.split(",")) if part)


def _current(settings: Settings) -> str | None:
    if settings.app_key is None:
        return None
    secret = settings.app_key.get_secret_value()
    return secret if _usable(secret) else None


def derived_key(label: bytes) -> bytes | None:
    """A key for one purpose (`label`), derived from APP_KEY with HMAC-SHA256; None without APP_KEY,
    and None for an APP_KEY that is empty or shorter than `MIN_APP_KEY_BYTES` (treated as unset: a
    key that can be guessed must not make anything computable). Only this key signs or encrypts."""
    secret = _current(get_settings())
    return None if secret is None else _derive(secret, label)


def candidate_keys(label: bytes) -> tuple[bytes, ...]:
    """Every key for `label` a reader may try, in order: APP_KEY, APP_KEY_NEXT (if staged), then
    each APP_KEY_PREVIOUS. Empty without a usable APP_KEY. These verify or decrypt only; never sign
    with anything but `derived_key`."""
    settings = get_settings()
    current = _current(settings)
    if current is None:
        return ()
    secrets = [current]
    if settings.app_key_next is not None:
        secrets.append(settings.app_key_next.get_secret_value().strip())
    secrets.extend(previous_keys(settings))
    return tuple(_derive(secret, label) for secret in secrets if _usable(secret))


def check_keys(settings: Settings) -> None:
    """Raise ConfigurationError, naming the key by position and never by value, if APP_KEY_NEXT or
    APP_KEY_PREVIOUS is too short, repeats another key, or is set without an APP_KEY. APP_KEY's own
    length is checked where it is used (`auth`, `mail`, storage), not here."""
    minimum = _min_bytes()
    named: list[tuple[str, str]] = []
    if settings.app_key_next is not None and settings.app_key_next.get_secret_value().strip():
        named.append(("APP_KEY_NEXT", settings.app_key_next.get_secret_value().strip()))
    named.extend((f"APP_KEY_PREVIOUS entry {i}", secret) for i, secret in enumerate(previous_keys(settings), 1))
    if not named:
        return

    if settings.app_key is None or not settings.app_key.get_secret_value():
        raise ConfigurationError(
            "APP_KEY_NEXT or APP_KEY_PREVIOUS is set but APP_KEY is not: they only verify what APP_KEY "
            "signs, so set APP_KEY (run `panther generate:key`)"
        )

    # APP_KEY is compared as written, the extras stripped: a stray space makes a different key, and a
    # different derived key, so a near-duplicate is harmless.
    seen = {settings.app_key.get_secret_value(): "APP_KEY"}
    for name, secret in named:
        if len(secret.encode()) < minimum:
            raise ConfigurationError(f"{name} must be at least {minimum} bytes")
        if secret in seen:
            raise ConfigurationError(f"{name} repeats {seen[secret]}: list each key once")
        seen[secret] = name
