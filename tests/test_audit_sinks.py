"""Name-pattern audit redaction as a kernel helper (`bast._redaction`), shared by every audit sink."""

from decimal import Decimal
from typing import Any

import pytest

from bast import Model, field
from bast._redaction import audit_inputs, redact_names
from bast.audit import REDACTED, redact
from bast.crud import generate_crud
from bast.models import registry as models_registry


@pytest.fixture
def vault() -> Any:
    """A model with a hidden field named like nothing sensitive."""

    class SinkVault(Model):
        label: str
        pin_code: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create", "update"]

    try:
        yield SinkVault
    finally:
        models_registry.unregister("SinkVault")


def test_redact_names_redacts_every_pattern_at_any_depth() -> None:
    inputs = {
        "Password": "p",
        "x": {"api-key": "k", "list": [{"Session_id": "s"}, ("t", {"private_key": "z"})]},
        "note": "n",
    }
    assert redact_names(inputs) == {
        "Password": REDACTED,
        "x": {"api-key": REDACTED, "list": [{"Session_id": REDACTED}, ["t", {"private_key": REDACTED}]]},
        "note": "n",
    }


def test_redact_names_leaves_the_caller_inputs_alone() -> None:
    inputs = {"token": "t", "x": {"password": "p", "l": [{"secret": "s"}]}}
    redact_names(inputs)
    assert inputs == {"token": "t", "x": {"password": "p", "l": [{"secret": "s"}]}}


def test_redact_names_handles_cycles_and_non_string_keys() -> None:
    d: dict[Any, Any] = {1: "a"}
    d["self"] = d
    assert redact_names(d) == {1: "a", "self": "[circular]"}


def test_audit_inputs_applies_hidden_and_names(vault: Any) -> None:
    spec = {s.name: s for s in generate_crud(vault)}["create_sink_vault"]
    out = audit_inputs({"pin_code": "1", "token": "t", "label": "l"}, spec)
    assert out == {"pin_code": REDACTED, "token": REDACTED, "label": "l"}
    assert audit_inputs({"token": "t"}) == {"token": REDACTED}


def test_audit_redact_is_unchanged() -> None:
    out = redact({"password": "p", "amount": Decimal("1.5"), "Cookie": "c", "ok": 1})
    assert out == {"password": REDACTED, "amount": "1.5", "Cookie": REDACTED, "ok": 1}
