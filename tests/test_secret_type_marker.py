"""`Password`, `NewPassword` and `Token` are redacted from the audit log by their type, whatever the field is called
(design 17tnw2buww3, 2.3): a field `access_code: Password` was audited in plain text when only names counted."""

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from bast import Action, Context
from bast._redaction import REDACTED, audit_inputs, inert_inputs, secret_field_names
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import NewPassword, Password, Token


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    """The actions declared here are forgotten afterwards: their policies are never registered."""
    with _registry_snapshot():
        yield


def test_a_password_typed_field_is_a_secret_whatever_its_name() -> None:
    class UnlockLocker(Action):
        """Unlock a locker with its code."""

        policy = "lockers.unlock"

        async def handle(self, ctx: Context, access_code: Password, label: str) -> None:
            return None

    spec = spec_for(UnlockLocker)
    assert "access_code" in secret_field_names(spec)
    assert "label" not in secret_field_names(spec)
    audited = audit_inputs({"access_code": "open sesame", "label": "front"}, spec)
    assert audited == {"access_code": REDACTED, "label": "front"}


def test_new_password_and_token_typed_fields_are_secrets() -> None:
    class Pair(BaseModel):
        pairing: Token
        device: str

    class PairDevice(Action):
        """Pair a device."""

        policy = "devices.pair"

        async def handle(self, ctx: Context, pin: NewPassword, codes: list[Token], pair: Pair) -> None:
            return None

    names = secret_field_names(spec_for(PairDevice))
    assert {"pin", "codes", "pairing"} <= names
    assert "device" not in names


def test_a_marked_field_is_not_inert() -> None:
    """A job's public copy of inert inputs is their plain dump: a marked secret must never be called inert."""

    class StoreCode(Action):
        """Store a code."""

        policy = "codes.store"

        async def handle(self, ctx: Context, secret_code: Token) -> None:
            return None

    assert inert_inputs(spec_for(StoreCode)) is False


@pytest.mark.parametrize(("kind", "too_long"), [(Password, 1025), (NewPassword, 1025), (Token, 513)])
def test_the_types_still_validate_as_before(kind: Any, too_long: int) -> None:
    holder = TypeAdapter[str](kind)
    assert holder.validate_python("x" * 12) == "x" * 12
    with pytest.raises(ValidationError):
        holder.validate_python("x" * too_long)
    with pytest.raises(ValidationError):
        holder.validate_python("")
