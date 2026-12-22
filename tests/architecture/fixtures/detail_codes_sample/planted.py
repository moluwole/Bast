"""Planted: validation-detail entries, some built as the rule asks and some not. Never imported, only parsed."""

from typing import Any

from bast.errors import FieldError, InvalidInput
from bast.organizations import DeliveryRefused
from pydantic_core import PydanticCustomError
from pydantic_core import PydanticCustomError as Custom  # planted-aliased: read by name, so refused

KNOWN = "already_registered"


def refusals(code: str) -> list[Any]:
    return [
        InvalidInput(
            details={
                "email": [
                    FieldError(code="already_registered", message="Already registered"),  # kept: listed, written out
                    FieldError(code=KNOWN, message="Already registered"),  # kept: a module-level constant
                    FieldError(code="made_up_detail", message="No"),  # planted-unlisted: not in the catalogue
                    FieldError(code=code, message="No"),  # planted-unwritten: a code not written out
                ]
            }
        ),
        {"code": "already_registered", "message": "No"},  # planted-display: not built as FieldError
        InvalidInput(details={"email": {"code": "invalid", "message": "No"}}),  # planted-display: nor here # planted-loose: so not entries
        {"jsonrpc": "2.0", "error": {"code": -32600, "message": "No"}},  # kept: a JSON-RPC error, not a detail
        PydanticCustomError("made_up_type", "No"),  # planted-unlisted: a Pydantic type not in the catalogue
        InvalidInput(details={"email": FieldError(code="invalid", message="No")}),  # kept: entries
        InvalidInput(details={"email": [FieldError(code="invalid", message="No")]}),  # kept: a list of entries
        InvalidInput(details={"email": "No"}),  # planted-loose: a bare message
        InvalidInput(details=given),  # planted-loose: not a named pass-on
        InvalidInput("Refused", {"email": "No"}),  # planted-loose: given positionally
        DeliveryRefused("made_up_reason", "No"),  # planted-unlisted: a reason Bast gives is a detail code
        DeliveryRefused(code, "No"),  # planted-unwritten: nor this one
    ]


given: dict[str, Any] = {}


def payload(entry: dict[str, str]) -> dict[str, Any]:
    return {
        "error": FieldError(code="invalid", message="No"),  # planted-misplaced: an error payload, not a detail
        "entry": FieldError(**entry),  # planted-misplaced: likewise # planted-unwritten: no code to read
    }


class Capped(DeliveryRefused):
    def __init__(self) -> None:
        super().__init__("made_up_cap", "No")  # planted-unlisted: a subclass's reason


CUSTOM = Custom  # the alias, used
Entry = FieldError  # planted-aliased: an alias by assignment
