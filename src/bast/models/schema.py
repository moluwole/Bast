"""Pydantic input/output models derived from a model declaration."""

from collections.abc import Callable
from datetime import datetime
from decimal import Context, Decimal
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, Final, Optional

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
    create_model,
)
from pydantic_core import PydanticCustomError

from bast._redaction import MODEL_TAG
from bast.models.fields import FieldSpec, decimal_digits
from bast.types import AsString, BigInt, Id, Int32

if TYPE_CHECKING:
    from bast.models.base import Model

def _decimal_writer(places: int) -> Callable[[Decimal], str]:
    """How every door writes a stored decimal of a field with `places` places: at those places, never with an
    exponent. Quantized in a context as wide as the value needs, so a 38-digit column (past Python's default 28
    digits) is written out too."""
    quantum = Decimal(1).scaleb(-places)

    def write(value: Decimal) -> str:
        if not value.is_finite():
            return format(value, "f")
        context = Context(prec=max(1, value.adjusted() + 2 + places))  # one more: rounding can carry (9.999 is 10.00)
        return format(value.quantize(quantum, context=context), "f")

    return write


_NO_WHOLE_DIGITS: Final = "Decimal input should have no more than 0 digits before the decimal point"


def _below_one(value: Decimal) -> Decimal:
    """A field of only places (`max_digits == decimal_places`, NUMERIC(3, 3)) holds -0.999... to 0.999...: zero
    included, which Pydantic's `max_digits` counts as one whole digit and refuses."""
    if value.copy_abs() >= 1:
        raise PydanticCustomError("decimal_whole_digits", _NO_WHOLE_DIGITS)
    return value


@cache
def _input_decimal(digits: int, places: int) -> Any:
    """A client-sent value of a `Decimal` field of `digits` digits and `places` places: refused, never rounded, when
    it has more places (`decimal_max_places`) or more whole digits (`decimal_whole_digits`) than fit. An after
    validator, not a wrap, so a JSON number is still read exactly (`bast._json`)."""
    if digits == places:
        return Annotated[Decimal, Field(decimal_places=places), AfterValidator(_below_one)]
    return Annotated[Decimal, Field(max_digits=digits, decimal_places=places)]


@cache
def _output_decimal(places: int) -> Any:
    """A `Decimal` field's output: a decimal string at the field's places."""
    return Annotated[
        Decimal,
        PlainSerializer(_decimal_writer(places), return_type=str, when_used="json"),
        WithJsonSchema({"type": "string", "format": "decimal"}),  # the MCP output schema: a decimal string
    ]


def marked_type(spec: FieldSpec) -> Any:
    """A field's type as an input or output declares it: `BigInt` and `Id` as such, any other its Python type."""
    return BigInt if spec.api_type == "bigint" else Id if spec.api_type == "id" else spec.python_type


def input_type(spec: FieldSpec, model: "type[Model] | None" = None) -> Any:
    """The annotation a client-sent value of this field is validated against, in every generated input.

    Shared by `Model.input_model()` and the generated CRUD actions (`bast.crud`), so the two never
    disagree: a bounded `str` carries its `max_length`, a `Decimal` the column's precision and
    scale, a `datetime` must be timezone-aware, and a belongs-to's `<name>_id` of `model` names its
    target as the target's records are named (`bast.models.ids.record_ref`: its public id when it has one).
    A field declared `AsString` or `Id` keeps its marker, for the GraphQL door to read; one declared `Int32` keeps its
    marker, which refuses a value outside 32 bits.
    """
    tp: Any = marked_type(spec)
    relation = None if model is None or spec.relation is None else model.__bast__.relations.get(spec.relation)
    if relation is not None and relation.target is not None:
        from bast.models.ids import record_ref

        ref: Any = record_ref(relation.target)
        return ref | None if spec.nullable else ref
    if tp is Decimal:
        tp = _input_decimal(*decimal_digits(spec))
    elif tp is datetime:
        tp = AwareDatetime
    elif spec.python_type is str and spec.max_length is not None:
        tp = Annotated[tp, Field(max_length=spec.max_length)]
    if spec.api_type == "string":
        tp = Annotated[tp, AsString]
    elif spec.api_type == "int32":  # refused outside 32 bits when sent, to fit GraphQL's `Int`
        tp = Annotated[tp, Int32]
    return tp | None if spec.nullable else tp


def is_input(model: type["Model"], spec: FieldSpec) -> bool:
    """Whether a client may send `spec` to `model`'s generated inputs: not when it is read-only (ruling R16), nor when
    it is a stamp's `<name>_id` (`ModelInfo.stamps`, set at the flush from the acting user, `bast.auth.stamps`), nor
    when it is the row's organization (`ModelInfo.never_inputs`, which the call decides)."""
    info = model.__bast__
    return not spec.read_only and spec.name not in info.never_inputs and (spec.relation is None or spec.relation not in info.stamps)


def _output_type(spec: FieldSpec) -> Any:
    tp: Any = _output_decimal(decimal_digits(spec)[1]) if spec.python_type is Decimal else marked_type(spec)
    if spec.api_type == "string":  # the marker kept, for the GraphQL door to read
        tp = Annotated[tp, AsString]
    return tp | None if spec.nullable else tp


def build_input_model(model: type["Model"], *, partial: bool) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for spec in model.__bast__.fields.values():
        if not is_input(model, spec):  # ruling R16: output only; a stamp is set by the flush, the organization by the call
            continue
        if partial:
            # Omitted fields stay unset (use `model_dump(exclude_unset=True)`); explicit null is
            # still rejected for non-nullable fields because the default is not validated.
            default: Any = None
        elif spec.default_is_factory:  # `default=uuid4`: a new value for each input, never one shared
            default = Field(default_factory=spec.default)
        elif spec.has_default:
            default = spec.make_default()
        elif spec.nullable:
            default = None
        else:
            default = ...
        fields[spec.name] = (input_type(spec, model), default)
    suffix = "Patch" if partial else "Input"
    built = create_model(f"{model.__name__}{suffix}", __config__=ConfigDict(extra="forbid"), **fields)
    setattr(built, MODEL_TAG, model)  # the way back to `model`, for audit redaction of its hidden fields
    return built


def _as_text(value: Any) -> Any:
    """A public id read from a record (a `UUID`, or the slug) as text; anything else (None) left to fail."""
    return value if value is None or isinstance(value, str) else str(value)


_PublicId = Annotated[str, BeforeValidator(_as_text)]
"""A public id as a client sees it: text (a UUID's hyphenated form, or the slug itself)."""


def build_output_model(model: type["Model"]) -> type[BaseModel]:
    """The one output model of `model`, every door's (REST, GraphQL, MCP, WebSocket): what a client may read.

    Without a public id: `id`, the visible fields, `organization_id` on a tenant model, the timestamps. With
    one (`bast.models.ids`): `id` is the public id (the field itself is not repeated), and `organization_id`
    the organization's (left out when the organization has none). Either way, a belongs-to's `<name>_id` is
    its target's public id when the target has one: no model's output shows another's primary key."""
    info = model.__bast__
    public = info.public_id
    references = info.public_references
    fields: dict[str, Any] = {"id": (int, ...) if public is None else (_PublicId, Field(validation_alias=public))}
    for spec in info.fields.values():
        if spec.hidden or spec.name == public:  # secrets never leave through a door; the public id is `id`
            continue
        if spec.name in references:
            reference: Any = Optional[_PublicId] if spec.nullable else _PublicId  # noqa: UP045  # Annotated has no `|`
            fields[spec.name] = (reference, Field(validation_alias=references[spec.name]))
            continue
        fields[spec.name] = (_output_type(spec), ...)
    if info.tenant and "organization_id" in references:
        fields["organization_id"] = (_PublicId, Field(validation_alias=references["organization_id"]))
    elif info.tenant and public is None:
        fields["organization_id"] = (int, ...)
    fields["created_at"] = (datetime, ...)
    fields["updated_at"] = (datetime, ...)
    return create_model(
        f"{model.__name__}Output", __config__=ConfigDict(from_attributes=True), **fields
    )
