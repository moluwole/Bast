"""Planted: validation-detail entries, some built as the rule asks and some not. Never imported, only parsed."""

from typing import Any

from bast.errors import FieldError, InvalidInput
from pydantic_core import PydanticCustomError

KNOWN = "already_registered"


def refusals(code: str) -> list[Any]:
    return [
        FieldError(code="already_registered", message="Already registered"),  # kept: listed, written out
        FieldError(code=KNOWN, message="Already registered"),  # kept: a module-level constant
        FieldError(code="made_up_detail", message="No"),  # planted-unlisted: not in the catalogue
        FieldError(code=code, message="No"),  # planted-unwritten: a code not written out
        {"code": "already_registered", "message": "No"},  # planted-display: not built as FieldError
        InvalidInput(details={"email": {"code": "invalid", "message": "No"}}),  # planted-display: nor here
        {"jsonrpc": "2.0", "error": {"code": -32600, "message": "No"}},  # kept: a JSON-RPC error, not a detail
        PydanticCustomError("made_up_type", "No"),  # planted-unlisted: a Pydantic type not in the catalogue
    ]
