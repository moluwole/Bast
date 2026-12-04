"""The message of a queued `mail.send` job, encrypted: someone who can read the queue (Redis) learns
nothing of it, not even a password reset token in its body.

AES-256-GCM (`cryptography`, installed with `bast[jobs]`) with a key derived from APP_KEY under the
label "bast.mail" (`bast.jobs.envelope.derived_key`, as the envelope signing key is under "bast.jobs"),
a random 96-bit nonce per message and the associated data b"bast.mail.send", so a ciphertext made for
anything else does not open here. The text stored is base64 of nonce + ciphertext + tag.

Rotating APP_KEY makes queued mail unreadable as well as unsigned: drain the `mail` queue first.
"""

import base64
import binascii
import json
import os
from typing import Any, Final

from bast.errors import ConfigurationError
from bast.jobs.envelope import derived_key

KEY_LABEL: Final = b"bast.mail"
ASSOCIATED_DATA: Final = b"bast.mail.send"
_NONCE_BYTES: Final = 12
_TAG_BYTES: Final = 16


def _cipher() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise ConfigurationError("Queued mail is encrypted with 'cryptography': pip install 'Bast[jobs]'") from None
    key = derived_key(KEY_LABEL)
    if key is None:
        raise ConfigurationError("Queued mail is encrypted with a key from APP_KEY: set APP_KEY (panther generate:key)")
    return AESGCM(key)


def seal(data: dict[str, Any]) -> str:
    """`data` (a message's JSON) encrypted for the job's inputs."""
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps(data, separators=(",", ":")).encode()
    return base64.b64encode(nonce + _cipher().encrypt(nonce, plaintext, ASSOCIATED_DATA)).decode("ascii")


def unseal(text: str) -> dict[str, Any]:
    """The data `seal` encrypted. ValueError (never quoting `text`) when it does not decrypt: changed,
    made with another APP_KEY, or not a sealed message at all."""
    from cryptography.exceptions import InvalidTag

    cipher = _cipher()
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The queued message is not valid base64") from None
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise ValueError("The queued message is too short to be a sealed message")
    try:
        plaintext = cipher.decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], ASSOCIATED_DATA)
    except InvalidTag:
        raise ValueError("The queued message does not decrypt: it was changed, or sealed with another APP_KEY") from None
    data: Any = json.loads(plaintext)
    if not isinstance(data, dict):
        raise ValueError("The queued message is not a mapping of fields")
    return data  # pyright: ignore[reportUnknownVariableType]
