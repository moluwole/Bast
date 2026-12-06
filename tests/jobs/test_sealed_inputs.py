"""Sealed job inputs: secrets encrypted with a key from APP_KEY (rotation as for sealed mail), and the
envelope's `sealed` field, which is signed with the rest and absent when a job has no secret."""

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
