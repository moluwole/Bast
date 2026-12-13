"""Sealed job inputs: secrets encrypted with a key from APP_KEY (rotation as for sealed mail), and the
envelope's `sealed` field, which is signed with the rest and absent when a job has no secret."""

import base64
import json
from dataclasses import replace
from typing import Any

import pytest

from bast.actors import ActorRef
from bast.errors import ConfigurationError
from bast.jobs.envelope import Envelope, sign, verify
from bast.jobs.sealed import inputs_key_from, reseal, seal, unseal
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import SECRET, use_keys

OLD = SECRET.get_secret_value()
NEW = "the-new-jobs-key-also-at-least-32-bytes-long"
PINNED_KEY = "sealed-envelope-tests-key-at-least-32-bytes"
PINNED_SIGNATURE = "b97802eaf5f9a4f1f222a7b47bb24fe791baef3840995f3956fbcbc7bf7deef2"  # computed before `sealed` existed
SECRETS = {"password": "hunter2-correct-horse", "nested": {"token": "tok-123"}}


def envelope(**changes: Any) -> Envelope:
    ref = ActorRef(type="user", id="5", organization_id=3)
    return Envelope(
        job_id="job-1", name="shop.ship", queue="default", inputs={"order": 7, "note": "hi"}, actor=ref,
        organization_id=3, max_retries=2, timeout=30, enqueued_at=1000.0, not_before=1000.0, **changes,
    )  # fmt: skip


# --- seal and unseal ------------------------------------------------------------------------------


def test_seal_round_trip() -> None:
    use_keys(OLD)
    assert unseal(seal(SECRETS, name="a", job_id="1"), name="a", job_id="1") == SECRETS


def test_sealed_text_does_not_contain_the_secret() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    assert "hunter2" not in text and "tok-123" not in text


@pytest.mark.parametrize("other", [{"name": "b", "job_id": "1"}, {"name": "a", "job_id": "2"}])
def test_unseal_refuses_other_job_id_and_other_name(other: dict[str, str]) -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    with pytest.raises(ValueError) as caught:
        unseal(text, **other)
    assert text not in str(caught.value)


def test_unseal_with_previous_key_after_rotation() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    use_keys(NEW, previous=OLD)
    assert unseal(text, name="a", job_id="1") == SECRETS


def test_unseal_refuses_after_key_dropped() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    use_keys(NEW)
    with pytest.raises(ValueError) as caught:
        unseal(text, name="a", job_id="1")
    assert text not in str(caught.value)


def test_unseal_with_explicit_old_key() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    use_keys(NEW)
    assert unseal(text, name="a", job_id="1", keys=[inputs_key_from(OLD)]) == SECRETS


def test_reseal_moves_to_the_current_key() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    use_keys(NEW, previous=OLD)
    moved = reseal(text, name="a", job_id="1")
    use_keys(NEW)
    assert unseal(moved, name="a", job_id="1") == SECRETS


def test_seal_without_app_key_is_configuration_error() -> None:
    configure_settings(get_settings().model_copy(update={"app_key": None}))
    with pytest.raises(ConfigurationError) as caught:
        seal(SECRETS, name="a", job_id="1")
    assert "hunter2" not in str(caught.value)


# --- the envelope field ---------------------------------------------------------------------------


def test_envelope_without_sealed_serializes_as_before() -> None:
    use_keys(PINNED_KEY)
    signed = sign(envelope())
    assert set(json.loads(signed.to_json())) == {
        "job_id", "name", "queue", "inputs", "actor", "organization_id", "attempt", "max_retries", "timeout",
        "enqueued_at", "not_before", "delivery", "signature",
    }  # fmt: skip
    assert "sealed" not in signed.to_json()
    assert signed.signature == PINNED_SIGNATURE


def test_envelope_with_sealed_round_trips_and_is_signed() -> None:
    use_keys(OLD)
    signed = sign(envelope(sealed=seal(SECRETS, name="shop.ship", job_id="job-1")))
    assert Envelope.from_json(signed.to_json()) == signed
    assert verify(signed)
    assert not verify(replace(signed, sealed="AAAA"))
    assert not verify(replace(signed, sealed=None))


def test_from_dict_rejects_unknown_field_and_non_str_sealed() -> None:
    data = envelope().to_dict()
    assert Envelope.from_dict({**data, "sealed": "abc"}).sealed == "abc"
    with pytest.raises(ValueError):
        Envelope.from_dict({**data, "extra": 1})
    with pytest.raises(ValueError):
        Envelope.from_dict({**data, "sealed": 5})
    with pytest.raises(ValueError):
        Envelope.from_dict({**data, "sealed": None})


# --- review fixes -----------------------------------------------------------------------------------


def test_ciphertext_is_not_in_the_envelope_repr() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="shop.ship", job_id="job-1")
    assert text not in repr(envelope(sealed=text))


def test_persisted_key_label_and_associated_data_are_pinned() -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from bast.keys import key_from

    use_keys(OLD)
    raw = base64.b64decode(seal(SECRETS, name="a", job_id="1"))
    key = key_from(OLD, b"bast.jobs.sealed")
    plaintext = AESGCM(key).decrypt(raw[:12], raw[12:], b"bast.jobs.inputs\0" + b"a" + b"\0" + b"1")
    assert json.loads(plaintext) == SECRETS


@pytest.mark.parametrize("bad", [{"name": "a\0b", "job_id": "1"}, {"name": "a", "job_id": "1\0"}])
def test_seal_and_unseal_reject_nul_in_name_or_job_id(bad: dict[str, str]) -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    with pytest.raises(ValueError):
        seal(SECRETS, **bad)
    with pytest.raises(ValueError):
        unseal(text, **bad)


def test_unseal_refuses_a_tampered_byte() -> None:
    use_keys(OLD)
    raw = bytearray(base64.b64decode(seal(SECRETS, name="a", job_id="1")))
    raw[-1] ^= 1
    with pytest.raises(ValueError):
        unseal(base64.b64encode(bytes(raw)).decode(), name="a", job_id="1")


@pytest.mark.parametrize("text", ["not base64!", "AAAA"])
def test_unseal_refuses_invalid_base64_and_too_short(text: str) -> None:
    use_keys(OLD)
    with pytest.raises(ValueError) as caught:
        unseal(text, name="a", job_id="1")
    assert text not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_unseal_refuses_plaintext_that_is_not_a_mapping() -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from bast.keys import key_from

    use_keys(OLD)
    nonce = b"\0" * 12
    ad = b"bast.jobs.inputs\0a\0" + b"1"
    text = base64.b64encode(nonce + AESGCM(key_from(OLD, b"bast.jobs.sealed")).encrypt(nonce, b"[1,2]", ad)).decode()
    with pytest.raises(ValueError):
        unseal(text, name="a", job_id="1")


def test_two_seals_of_the_same_inputs_differ() -> None:
    use_keys(OLD)
    assert seal(SECRETS, name="a", job_id="1") != seal(SECRETS, name="a", job_id="1")


def test_too_short_app_key_is_configuration_error() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    use_keys("too-short")
    with pytest.raises(ConfigurationError):
        seal(SECRETS, name="a", job_id="1")
    with pytest.raises(ConfigurationError):
        unseal(text, name="a", job_id="1")


def test_unseal_with_empty_explicit_keys_is_configuration_error() -> None:
    use_keys(OLD)
    text = seal(SECRETS, name="a", job_id="1")
    with pytest.raises(ConfigurationError):
        unseal(text, name="a", job_id="1", keys=[])


def test_unseal_refuses_plaintext_that_is_not_json_without_keeping_the_parse_error() -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from bast.keys import key_from

    use_keys(OLD)
    nonce = b"\0" * 12
    ad = b"bast.jobs.inputs\0a\0" + b"1"
    plaintext = b'{"password": "hunter2-correct-horse"'  # cut short: a JSON error would hold this text
    text = base64.b64encode(nonce + AESGCM(key_from(OLD, b"bast.jobs.sealed")).encrypt(nonce, plaintext, ad)).decode()
    with pytest.raises(ValueError, match="not a mapping") as caught:
        unseal(text, name="a", job_id="1")
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_sealing_without_cryptography_is_configuration_error_without_the_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    use_keys(OLD)
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    with pytest.raises(ConfigurationError, match="pip install") as caught:
        seal(SECRETS, name="a", job_id="1")
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_the_runner_without_a_usable_app_key_refuses_without_the_configuration_error() -> None:
    from bast.jobs.runner import _inputs_of  # pyright: ignore[reportPrivateUsage]

    use_keys(OLD)
    sealed = replace(envelope(), name="a", job_id="1", sealed=seal(SECRETS, name="a", job_id="1"))
    configure_settings(get_settings().model_copy(update={"app_key": None}))
    with pytest.raises(ValueError, match="no usable APP_KEY") as caught:
        _inputs_of(sealed)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
