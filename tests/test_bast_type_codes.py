"""Bast's own input types refuse a value with a code of their own, not Pydantic's generic `value_error`
(17tnw2bvm2r): `Email`, `Name` and `Role` from `bast.auth`, and `BigInt` and `Int32` from `bast.types`."""

from typing import Annotated, Any

import pytest
from pydantic import TypeAdapter, ValidationError

from bast.auth.actions import Email, Name, Role
from bast.errors import validation_details
from bast.types import BigInt, Int32


def _refusal(kind: Any, value: object) -> tuple[str, str]:
    try:
        TypeAdapter(kind).validate_python(value)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
    else:
        raise AssertionError(f"{value!r} was accepted")
    (entry,) = validation_details(errors, value)["__root__"]
    return entry["code"], entry["message"]


@pytest.mark.parametrize(
    ("kind", "value", "code", "message"),
    [
        (Email, "nope", "not_an_email", "Must be an email address"),
        (Name, "Ada\nLovelace", "not_printable", "Must not contain control characters or line breaks"),
        (Role, "9lives", "not_a_role_name", "Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)"),
        (BigInt, True, "bigint_type", "A BigInt is an integer, not a boolean"),
        (BigInt, "12a", "bigint_type", "A BigInt is an integer, or a string of base-10 digits"),
        (BigInt, 2**63, "bigint_range", "A BigInt fits 64 bits, as a signed integer"),
        (BigInt, "9" * 40, "bigint_range", "A BigInt fits 64 bits, as a signed integer"),
        (Annotated[int, Int32], 2**31, "int32_range", "An Int32 is a whole number from -2147483648 to 2147483647"),
    ],
)
def test_a_bast_type_refuses_with_its_own_code(kind: Any, value: object, code: str, message: str) -> None:
    assert _refusal(kind, value) == (code, message)


@pytest.mark.parametrize("value", ["9" * 40 + "secret", "-" + "9" * 40, 2**63 + 424242])
def test_the_refusal_still_holds_no_part_of_the_value(value: object) -> None:
    with pytest.raises(ValidationError) as refused:
        TypeAdapter(BigInt).validate_python(value)
    for shown in (str(refused.value), refused.value.json()):
        assert "secret" not in shown and "9999" not in shown and "424242" not in shown
