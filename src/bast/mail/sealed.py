"""The message of a queued `mail.send` job, encrypted: someone who can read the queue (Redis) learns
nothing of it, not even a password reset token in its body.

AES-256-GCM (`cryptography`, installed with `bast[jobs]`) with a key derived from APP_KEY under the
label "bast.mail" (`bast.keys.derived_key`, as the envelope signing key is under "bast.jobs"),
a random 96-bit nonce per message and the associated data b"bast.mail.send", so a ciphertext made for
anything else does not open here. The text stored is base64 of nonce + ciphertext + tag.

Rotating APP_KEY does not strand queued mail: `seal` uses the current key only, while `unseal` tries
APP_KEY, then APP_KEY_NEXT, then each APP_KEY_PREVIOUS (`bast.keys.candidate_keys`), so mail sealed
before a rotation still opens until its key is dropped. `reseal` moves a message to the current key,
and `unseal(text, keys=[mail_key_from(old)])` opens one with an old APP_KEY an operator types (after a
leak, when the old key is no longer configured).
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
from collections.abc import Sequence
from typing import Any, Final

from bast.errors import ConfigurationError
from bast.keys import candidate_keys, derived_key

KEY_LABEL: Final = b"bast.mail"
ASSOCIATED_DATA: Final = b"bast.mail.send"
_NONCE_BYTES: Final = 12
_TAG_BYTES: Final = 16


def _aesgcm() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise ConfigurationError("Queued mail is encrypted with 'cryptography': pip install 'Bast[jobs]'") from None
    return AESGCM


def _cipher() -> Any:
    aesgcm = _aesgcm()
    key = derived_key(KEY_LABEL)
    if key is None:
        raise ConfigurationError("Queued mail is encrypted with a key from APP_KEY: set APP_KEY (panther generate:key)")
    return aesgcm(key)


def mail_key_from(raw_app_key: str) -> bytes:
    """The mail key derived from a raw APP_KEY an operator typed, to pass as `keys=[...]`. ValueError
    (never quoting the value) when it is shorter than the minimum APP_KEY length."""
    from bast.modules.auth import MIN_APP_KEY_BYTES

    secret = raw_app_key.encode()
    if len(secret) < MIN_APP_KEY_BYTES:
        raise ValueError(f"An APP_KEY is at least {MIN_APP_KEY_BYTES} bytes")
    return hmac.new(secret, KEY_LABEL, hashlib.sha256).digest()


def seal(data: dict[str, Any]) -> str:
    """`data` (a message's JSON) encrypted for the job's inputs, always with the current APP_KEY."""
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps(data, separators=(",", ":")).encode()
    return base64.b64encode(nonce + _cipher().encrypt(nonce, plaintext, ASSOCIATED_DATA)).decode("ascii")


def unseal(text: str, *, keys: Sequence[bytes] | None = None) -> dict[str, Any]:
    """The data `seal` encrypted, opened with the first of `keys` that works (default: APP_KEY, then
    APP_KEY_NEXT, then APP_KEY_PREVIOUS; explicit `keys` replace those). ValueError (never quoting
    `text`) when none opens it: changed, made with another APP_KEY, or not a sealed message at all."""
    from cryptography.exceptions import InvalidTag

    aesgcm = _aesgcm()
    candidates = candidate_keys(KEY_LABEL) if keys is None else tuple(keys)
    if not candidates:
        raise ConfigurationError("Queued mail is encrypted with a key from APP_KEY: set APP_KEY (panther generate:key)")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The queued message is not valid base64") from None
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise ValueError("The queued message is too short to be a sealed message")
    plaintext: bytes | None = None
    for key in candidates:
        try:
            plaintext = aesgcm(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], ASSOCIATED_DATA)
            break
        except InvalidTag:
            continue
    if plaintext is None:
        raise ValueError("The queued message does not decrypt: it was changed, or sealed with another APP_KEY")
    data: Any = json.loads(plaintext)
    if not isinstance(data, dict):
        raise ValueError("The queued message is not a mapping of fields")
    return data  # pyright: ignore[reportUnknownVariableType]


def reseal(text: str, *, keys: Sequence[bytes] | None = None) -> str:
    """`text` opened with `keys` (see `unseal`) and sealed again with the current APP_KEY."""
    return seal(unseal(text, keys=keys))
