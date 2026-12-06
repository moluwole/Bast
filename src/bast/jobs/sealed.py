"""The secret inputs of a queued job, encrypted: someone who can read the queue (Redis) learns nothing
of them. The envelope carries the ciphertext in its `sealed` field; its public `inputs` hold a
placeholder where each secret was.

AES-256-GCM (`cryptography`, installed with `bast[jobs]`), as for queued mail (`bast.mail.sealed`):
a key derived from APP_KEY under the label "bast.jobs.sealed" (`bast.keys.derived_key`), a random
96-bit nonce per seal, and the associated data b"bast.jobs.inputs" + the job's action name + its job
id, so a ciphertext cut out of one envelope and pasted into another (another job, or another
action) does not open there. The text stored is base64 of nonce + ciphertext + tag.

Rotating APP_KEY does not strand queued jobs: `seal` uses the current key only, while `unseal` tries
APP_KEY, then APP_KEY_NEXT, then each APP_KEY_PREVIOUS (`bast.keys.candidate_keys`). `reseal` moves
a sealed text to the current key, and `unseal(..., keys=[inputs_key_from(old)])` opens one with an old
APP_KEY an operator types (after a leak, when the old key is no longer configured).

Nothing here puts a key, a ciphertext or a secret value in an error message.
"""

import base64
import binascii
import json
import os
from collections.abc import Sequence
from typing import Any, Final

from bast.errors import ConfigurationError
from bast.keys import candidate_keys, derived_key, key_from

KEY_LABEL: Final = b"bast.jobs.sealed"
_AD_PREFIX: Final = b"bast.jobs.inputs\0"
_NONCE_BYTES: Final = 12
_TAG_BYTES: Final = 16
_NOT_JSON: Final = object()
_NO_KEY: Final = "Secret job inputs are encrypted with a key from APP_KEY: set APP_KEY (panther generate:key)"


def _aesgcm() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        pass
    else:
        return AESGCM
    # raised outside the `except`, so the exception has no __context__
    raise ConfigurationError("Secret job inputs are encrypted with 'cryptography': pip install 'Bast[jobs]'")


def _associated_data(name: str, job_id: str) -> bytes:
    # The parts are joined with NUL, so a NUL inside one could move the boundary: refuse it.
    if "\0" in name or "\0" in job_id:
        raise ValueError("A job's name and id hold no NUL character")
    return _AD_PREFIX + name.encode() + b"\0" + job_id.encode()


def inputs_key_from(raw_app_key: str) -> bytes:
    """The sealing key derived from a raw APP_KEY an operator typed, to pass as `keys=[...]`. ValueError
    (never quoting the value) when it is shorter than the minimum APP_KEY length."""
    return key_from(raw_app_key, KEY_LABEL)


def seal(inputs: dict[str, Any], *, name: str, job_id: str) -> str:
    """`inputs` (the secret values of job `job_id` of action `name`, as JSON) encrypted, always with the
    current APP_KEY. ConfigurationError when there is none."""
    aesgcm = _aesgcm()
    key = derived_key(KEY_LABEL)
    if key is None:
        raise ConfigurationError(_NO_KEY)
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps(inputs, separators=(",", ":")).encode()
    sealed = aesgcm(key).encrypt(nonce, plaintext, _associated_data(name, job_id))
    return base64.b64encode(nonce + sealed).decode("ascii")


def unseal(text: str, *, name: str, job_id: str, keys: Sequence[bytes] | None = None) -> dict[str, Any]:
    """The inputs `seal` encrypted for this `name` and `job_id`, opened with the first of `keys` that
    works (default: APP_KEY, then APP_KEY_NEXT, then APP_KEY_PREVIOUS; explicit `keys` replace those).
    ValueError (never quoting `text`) when none opens it: changed, sealed with another APP_KEY, sealed
    for another job or action, or not sealed inputs at all. ConfigurationError when there is no key to
    try: no usable APP_KEY, or an empty `keys`."""
    from cryptography.exceptions import InvalidTag

    aesgcm = _aesgcm()
    candidates = candidate_keys(KEY_LABEL) if keys is None else tuple(keys)
    if not candidates:
        raise ConfigurationError(_NO_KEY)
    raw: bytes | None = None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        pass
    if raw is None:  # raised outside the `except`, so the exception has no __context__ (the sealed text)
        raise ValueError("The sealed job inputs are not valid base64")
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise ValueError("The sealed job inputs are too short to be sealed inputs")
    associated = _associated_data(name, job_id)
    plaintext: bytes | None = None
    for key in candidates:
        try:
            plaintext = aesgcm(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], associated)
            break
        except InvalidTag:
            continue
    if plaintext is None:
        raise ValueError(
            "The sealed job inputs do not decrypt: changed, sealed with another APP_KEY, or sealed for another job"
        )
    data: Any = _NOT_JSON
    try:
        data = json.loads(plaintext)
    except ValueError:
        pass
    if data is _NOT_JSON:  # raised outside the `except`: a JSON error holds the whole plaintext (`doc`)
        raise ValueError("The sealed job inputs are not a mapping of fields")
    if not isinstance(data, dict):
        raise ValueError("The sealed job inputs are not a mapping of fields")
    return data  # pyright: ignore[reportUnknownVariableType]


def reseal(text: str, *, name: str, job_id: str, keys: Sequence[bytes] | None = None) -> str:
    """`text` opened with `keys` (see `unseal`) and sealed again with the current APP_KEY."""
    return seal(unseal(text, name=name, job_id=job_id, keys=keys), name=name, job_id=job_id)
