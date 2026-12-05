"""Pydantic input/output models derived from a model declaration."""

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, create_model

from bast._redaction import MODEL_TAG
from bast.models.fields import DECIMAL_PRECISION, DECIMAL_SCALE, FieldSpec

if TYPE_CHECKING:
    from bast.models.base import Model

_QUANTUM = Decimal(1).scaleb(-DECIMAL_SCALE)


def _decimal_to_str(value: Decimal) -> str:
    return str(value.quantize(_QUANTUM))


_InputDecimal = Annotated[Decimal, Field(max_digits=DECIMAL_PRECISION, decimal_places=DECIMAL_SCALE)]
_OutputDecimal = Annotated[Decimal, PlainSerializer(_decimal_to_str, return_type=str, when_used="json")]


def input_type(spec: FieldSpec) -> Any:
    """The annotation a client-sent value of this field is validated against, in every generated input.

    Shared by `Model.input_model()` and the generated CRUD actions (`bast.crud`), so the two never
    disagree: a bounded `str` carries its `max_length`, a `Decimal` the column's precision and
    scale, a `datetime` must be timezone-aware.
    """
    tp: Any = spec.python_type
    if tp is Decimal:
        tp = _InputDecimal
    elif tp is datetime:
        tp = AwareDatetime
    elif tp is str and spec.max_length is not None:
        tp = Annotated[str, Field(max_length=spec.max_length)]
    return tp | None if spec.nullable else tp


def _output_type(spec: FieldSpec) -> Any:
    tp: Any = _OutputDecimal if spec.python_type is Decimal else spec.python_type
    return tp | None if spec.nullable else tp


def build_input_model(model: type["Model"], *, partial: bool) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for spec in model.__bast__.fields.values():
        if spec.read_only:  # ruling R16: output only
            continue
        if partial:
            # Omitted fields stay unset (use `model_dump(exclude_unset=True)`); explicit null is
            # still rejected for non-nullable fields because the default is not validated.
            default: Any = None
        elif spec.has_default:
            default = spec.make_default()
        elif spec.nullable:
            default = None
        else:
            default = ...
        fields[spec.name] = (input_type(spec), default)
    suffix = "Patch" if partial else "Input"
    built = create_model(f"{model.__name__}{suffix}", __config__=ConfigDict(extra="forbid"), **fields)
    setattr(built, MODEL_TAG, model)  # the way back to `model`, for audit redaction of its hidden fields
    return built


def build_output_model(model: type["Model"]) -> type[BaseModel]:
    info = model.__bast__
    fields: dict[str, Any] = {"id": (int, ...)}
    for spec in info.fields.values():
        if spec.hidden:  # secrets never leave through a door
            continue
        fields[spec.name] = (_output_type(spec), ...)
    if info.tenant:
        fields["organization_id"] = (int, ...)
    fields["created_at"] = (datetime, ...)
    fields["updated_at"] = (datetime, ...)
    return create_model(
        f"{model.__name__}Output", __config__=ConfigDict(from_attributes=True), **fields
    )
