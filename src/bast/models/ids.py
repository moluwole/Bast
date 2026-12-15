"""Public ids: the one place an id a client sends becomes a primary key, and a primary key becomes what a
client sees.

A model with a public id (`Meta.public_id`, or the app's `public_ids` in `config/app.py`) is named by that
field on every door: outputs show it as `id` (and a belongs-to's `<name>_id` as the target's public id), and
every id a client sends (REST's `{id}`, a record parameter's `<param>_id`, a relation input or filter, a
GraphQL or MCP argument, a WebSocket record channel, a subscription's `id`, the organization header or
argument) is turned into the record, or its primary key, here, scoped like every query. The primary key
stays the key of every foreign key, join and index, and never leaves the server: list cursors over such a
model are sealed (`seal_cursor`).

Doors parse no id themselves (`tests/architecture/test_public_ids.py`): they call these functions, or take
the value through an input field typed `record_ref(model)`, which validates it as the model's id type when
the input is validated.
"""

import base64
import binascii
import os
import re
from typing import TYPE_CHECKING, Any, ClassVar, Final, LiteralString, cast

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler, TypeAdapter, ValidationError
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import PydanticCustomError, core_schema

from bast.errors import ConfigurationError, NotFound
from bast.models.fields import UUID_TEXT_LENGTH, as_uuid

if TYPE_CHECKING:
    from bast.models.base import Model

REFERENCE_PREFIX: Final = "_bast_public_"
"""The mapped attribute holding a `<name>_id` column's target public id is `_bast_public_<name>_id`."""


def reference_attribute(column: str) -> str:
    """The mapped attribute holding the public id of the record `column` (a `<name>_id`) refers to."""
    return f"{REFERENCE_PREFIX}{column}"


# --- what a client sends --------------------------------------------------------------------------

_PK_TEXT: Final = re.compile(r"[0-9]{1,18}")
"""A primary key as a URL or a channel names it: a non-negative integer of at most 18 digits."""

_INT: Final = TypeAdapter(int)


def public_id_of(model: "type[Model]") -> str | None:
    """The field that is `model`'s public id, or None (its primary key is the id clients see)."""
    return model.__bast__.public_id


def _public_value(model: "type[Model]", value: object) -> Any:
    """`value` as `model`'s public id holds it (a `UUID`, or a str within the field's length); a
    `PydanticCustomError` otherwise: an int or a bool is never a public id."""
    info = model.__bast__
    assert info.public_id is not None
    spec = info.fields[info.public_id]
    if spec.python_type is str:
        if isinstance(value, str) and value and (spec.max_length is None or len(value) <= spec.max_length):
            return value
        raise PydanticCustomError("public_id", "Input should be a valid {model} id", {"model": model.__name__})
    try:
        return as_uuid(value)
    except (TypeError, ValueError):
        raise PydanticCustomError(
            "uuid_parsing", "Input should be a valid {model} id (a UUID)", {"model": model.__name__}
        ) from None


def _primary_key(value: object) -> int:
    try:
        return _INT.validate_python(value)
    except ValidationError as exc:
        error = exc.errors()[0]
        # pydantic's own wording, kept: the type and message an int field gives.
        raise PydanticCustomError(cast(LiteralString, error["type"]), cast(LiteralString, error["msg"])) from None


class RecordRef:
    """The type of an input field that names a record of `model` (`record_ref(model)`): an int (its primary
    key) when the model has no public id; its public id, with one: a `UUID` (or its text) or a slug, and an
    int is refused. Decided when the value is validated, from the app's configuration, so one action spec
    serves an app with public ids and one without."""

    model: ClassVar["type[Model]"]
    __bast_record_ref__: ClassVar[bool] = True
    """Marks the type for doors that do not import the model layer (GraphQL types it with `takes_public_id`)."""

    @classmethod
    def target(cls) -> "type[Model]":
        """The model whose records the field names."""
        return cls.model

    @classmethod
    def takes_public_id(cls) -> bool:
        """Whether the model currently has a public id (GraphQL types the field `ID`, else `Int`)."""
        return public_id_of(cls.target()) is not None

    @classmethod
    def validate(cls, value: object) -> Any:
        model = cls.target()
        if public_id_of(model) is None:
            return _primary_key(value)
        return _public_value(model, value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls.validate, serialization=core_schema.plain_serializer_function_ser_schema(_dumped)
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        info = cls.target().__bast__
        if info.public_id is None:
            return {"type": "integer"}
        spec = info.fields[info.public_id]
        if spec.python_type is str:
            return {"type": "string", "minLength": 1, **({} if spec.max_length is None else {"maxLength": spec.max_length})}
        return {"type": "string", "format": "uuid", "minLength": UUID_TEXT_LENGTH, "maxLength": UUID_TEXT_LENGTH}


def _dumped(value: Any) -> Any:
    return value if isinstance(value, int | str) else str(value)


_REFS: dict[str, "type[RecordRef]"] = {}


def record_ref(model: "type[Model]") -> "type[RecordRef]":
    """The input type naming a record of `model` (see `RecordRef`): one class per model, made once."""
    key = f"{model.__module__}.{model.__qualname__}:{id(model)}"
    ref = _REFS.get(key)
    if ref is None or ref.model is not model:
        ref = _REFS[key] = cast("type[RecordRef]", type(f"{model.__name__}Id", (RecordRef,), {"model": model}))
    return ref


class OrganizationRef(RecordRef):
    """The type of an action's organization argument (`Action.organization_argument`): the organization's
    primary key, or its public id when it has one (an int is then refused). The organization model is read
    when a value is validated, so an action can be declared before `bast.organizations` is loaded; the
    pipeline then hands the action the primary key it declared (`int`)."""

    @classmethod
    def target(cls) -> "type[Model]":
        from bast.models import registry

        return registry.models["Organization"]


def organization_ref() -> "type[RecordRef]":
    """The input type of an organization argument (see `OrganizationRef`)."""
    return OrganizationRef


def is_record_ref(annotation: object) -> bool:
    """Whether `annotation` is a `record_ref(...)` type."""
    return isinstance(annotation, type) and issubclass(annotation, RecordRef) and annotation is not RecordRef


def takes_public_id(annotation: object) -> bool:
    """Whether a `record_ref(...)` annotation currently takes a public id (GraphQL then types it `ID`)."""
    return is_record_ref(annotation) and cast("type[RecordRef]", annotation).takes_public_id()


def parse_path_id(model: "type[Model]", text: str) -> Any:
    """The id in a URL path or a channel name (`/api/orders/{id}`, `orders.<id>`) as `model`'s id type:
    its public id with one (in its canonical text form), else a primary key of at most 18 digits. `NotFound` for anything else: a route
    never says what an id looks like, and with a public id an integer names nothing."""
    if public_id_of(model) is None:
        if not _PK_TEXT.fullmatch(text):
            raise NotFound()
        return int(text)
    try:
        return _dumped(_public_value(model, text))  # as text: it joins the input as the client sent it
    except PydanticCustomError:
        raise NotFound() from None


async def load_record(model: "type[Model]", value: Any) -> "Model":
    """The record of `model` that a validated id (`record_ref`'s value) names, in the current context's
    organization and the actor's scopes; `NotFound` when there is none: an unknown id and another
    organization's are the same answer."""
    public = public_id_of(model)
    if public is None:
        return await model.find_or_fail(value)
    record = await model.where(**{public: value})._only()  # pyright: ignore[reportPrivateUsage]
    if record is None:
        raise NotFound(f"{model.__name__} not found")
    return record


async def find_by_key(model: "type[Model]", key: int) -> "Model | None":
    """The record of `model` with the primary key `key`, in the current context's organization and the
    actor's scopes, or None. Only for a key Bast holds itself (a broker message, a subscription that resolved
    the client's id when it subscribed): never a value a client sent, which `load_record` reads."""
    return await model.where(id=key).first()


async def find_by_public_id(model: "type[Model]", value: Any) -> "Model | None":
    """`Model.find_by_public_id`: the record with this public id in the current scope, or None."""
    public = public_id_of(model)
    if public is None:
        raise ConfigurationError(f"{model.__name__} has no public id: set Meta.public_id, or public_ids in config/app.py")
    try:
        parsed = _public_value(model, value)
    except PydanticCustomError:
        return None
    return await model.where(**{public: parsed})._only()  # pyright: ignore[reportPrivateUsage]


# --- cursors ----------------------------------------------------------------------------------------

CURSOR_KEY_LABEL: Final = b"bast.models.cursor"
"""The label the key sealing a public id model's list cursors is derived from APP_KEY under (`bast.keys`)."""
_NONCE_BYTES: Final = 12
MAX_CURSOR_CHARS: Final = 4096
"""The longest sealed cursor opened: a longer one is refused unread."""


def _aesgcm() -> Any:
    """`cryptography`'s AESGCM, or ConfigurationError naming the package to install (checked at startup too)."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        pass
    else:
        return AESGCM
    raise ConfigurationError(
        "Public ids seal list cursors with 'cryptography' (so no primary key is shown): pip install cryptography "
        "(or 'Bast[jobs]')"
    )


def check_cursor_sealing() -> None:
    """ConfigurationError unless public id cursors can be sealed: `cryptography` and a usable APP_KEY."""
    from bast.keys import derived_key

    _aesgcm()
    if derived_key(CURSOR_KEY_LABEL) is None:
        raise ConfigurationError(
            "Public ids seal list cursors with a key from APP_KEY (so no primary key is shown): set APP_KEY "
            "(run `panther generate:key`)"
        )


def seal_cursor(model: "type[Model]", payload: bytes) -> str:
    """`payload` (a cursor's JSON) sealed for `model`: url-safe base64 of a nonce, the encrypted payload and
    its tag (AES-GCM under APP_KEY's cursor key, the model's name as associated data, so one model's cursor
    never opens for another)."""
    from bast.keys import derived_key

    cipher = _aesgcm()
    key = derived_key(CURSOR_KEY_LABEL)
    if key is None:
        check_cursor_sealing()  # raises, naming APP_KEY
        raise AssertionError  # pragma: no cover
    nonce = os.urandom(_NONCE_BYTES)
    sealed = cipher(key).encrypt(nonce, payload, model.__name__.encode())
    return base64.urlsafe_b64encode(nonce + sealed).decode().rstrip("=")


def open_cursor(model: "type[Model]", cursor: str) -> bytes | None:
    """The payload a `seal_cursor` cursor for `model` carries, opened with APP_KEY, APP_KEY_NEXT or an
    APP_KEY_PREVIOUS; None when it is not one (changed, another model's, sealed with another key, too long)."""
    from bast.keys import candidate_keys

    if len(cursor) > MAX_CURSOR_CHARS:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    except (ValueError, binascii.Error):
        return None
    if len(raw) <= _NONCE_BYTES:
        return None
    cipher = _aesgcm()
    from cryptography.exceptions import InvalidTag  # installed: _aesgcm() found the package

    nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    for key in candidate_keys(CURSOR_KEY_LABEL):
        try:
            return cipher(key).decrypt(nonce, sealed, model.__name__.encode())
        except (InvalidTag, ValueError):
            continue
    return None


# --- the organization a request names ------------------------------------------------------------------

type OrganizationClaim = int | Any
"""An organization a request names: its primary key, or its public id when the organization has one."""


def organization_public_id() -> str | None:
    """The field that is the organization's public id (with the app's `public_ids`), or None."""
    from bast.models import registry

    organization = registry.models.get("Organization")
    return None if organization is None else organization.__bast__.public_id


def parse_organization_claim(text: str) -> OrganizationClaim:
    """The organization a header (or a WebSocket init field, or an organization argument's text) names: its
    public id when the organization has one (an integer is then refused), else its primary key (1-18
    digits). ValueError for anything else; the caller words the refusal."""
    from bast.models import registry

    if organization_public_id() is None:
        if not _PK_TEXT.fullmatch(text):
            raise ValueError("not an organization id")
        return int(text)
    try:
        return _public_value(registry.models["Organization"], text)
    except PydanticCustomError:
        raise ValueError("not an organization id") from None


def organization_claim_value(value: object) -> OrganizationClaim | None:
    """An organization argument's raw value (an int, or text: a query parameter, a form field) as the
    organization it names, as `parse_organization_claim` reads text; None when it names none (a bool, a
    negative or too long number, an int when the organization has a public id, anything else)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if organization_public_id() is not None or not 0 <= value < 10**18:
            return None
        return value
    if isinstance(value, str):
        try:
            return parse_organization_claim(value)
        except ValueError:
            return None
    if organization_public_id() is not None:  # a validated UUID
        try:
            return parse_organization_claim(str(value))
        except ValueError:
            return None
    return None


def organization_condition(claim: OrganizationClaim, column: Any) -> Any:
    """A SQL condition: `column` (an `organization_id` column) holds the organization `claim` names. For a
    public id, a subquery on the organizations table inside the caller's own query (no extra round trip)."""
    from sqlalchemy import select

    from bast.models import registry

    public = organization_public_id()
    if public is None:
        return column == claim
    table = registry.models["Organization"].__table__
    return column.in_(select(table.c.id).where(table.c[public] == claim).scalar_subquery())


def organization_pk_statement(claim: OrganizationClaim) -> Any:
    """The statement reading the primary key of the organization `claim` (a public id) names: run it in the
    caller's lookup. None for a primary key claim (no query needed)."""
    from sqlalchemy import select

    from bast.models import registry

    public = organization_public_id()
    if public is None:
        return None
    table = registry.models["Organization"].__table__
    return select(table.c.id).where(table.c[public] == claim)


def organization_public_statement(organization_id: int) -> Any:
    """The statement reading the public id of organization `organization_id`; None without public ids."""
    from sqlalchemy import select

    from bast.models import registry

    public = organization_public_id()
    if public is None:
        return None
    table = registry.models["Organization"].__table__
    return select(table.c[public]).where(table.c.id == organization_id)


async def told_caller(actor_type: str, actor_id: str | None, organization_id: int | None) -> tuple[Any, Any]:
    """What a client is told its caller is (a WebSocket's `ready`, `connection_ack`): the actor's id and the
    organization, each the public id when its model (User, Organization) has one, else as they are. One
    read-only query, as the system, only when a public id is to be read."""
    from sqlalchemy import select

    from bast._context import open_context, system
    from bast.models import registry

    reads: list[tuple[int, Any]] = []
    user = registry.models.get("User")
    user_public = None if user is None else user.__bast__.public_id
    if user is not None and user_public is not None and actor_type == "user" and actor_id is not None and _PK_TEXT.fullmatch(actor_id):
        table = user.__table__
        reads.append((0, select(table.c[user_public]).where(table.c.id == int(actor_id)).scalar_subquery()))
    organization = organization_public_statement(organization_id) if organization_id is not None else None
    if organization is not None:
        reads.append((1, organization.scalar_subquery()))
    told: list[Any] = [actor_id, organization_id]
    if not reads:
        return told[0], told[1]
    async with open_context(
        actor=system("bast.caller"), org=None, via="websocket", label="realtime.caller",
        defer_events=True, read_only=True, audit_writes=False,
    ) as ctx:
        row = (await ctx.session.execute(select(*(read for _, read in reads)))).one()
    for (slot, _), value in zip(reads, row, strict=True):
        told[slot] = None if value is None else str(value)
    return told[0], told[1]


# --- references a client sends: relation inputs and list filters -------------------------------------------


def public_references_of(model: "type[Model]") -> "dict[str, type[Model]]":
    """Each belongs-to `<name>_id` column of `model` whose target has a public id, by its target: a client
    names those targets by public id, and this module turns it into the primary key the column holds."""
    out: dict[str, type[Model]] = {}
    for relation in model.__bast__.relations.values():
        target = relation.target
        if relation.kind == "belongs_to" and target is not None and relation.column is not None:
            if target.__bast__.public_id is not None:
                out[relation.column] = target
    return out


async def _reference_pk(target: "type[Model]", value: Any) -> int | None:
    """The primary key of the `target` record a public id names, in the current scope (None: none)."""
    public = public_id_of(target)
    assert public is not None
    record = await target.where(**{public: value})._only()  # pyright: ignore[reportPrivateUsage]
    return None if record is None else record.id


async def resolve_references(model: "type[Model]", values: dict[str, Any]) -> dict[str, Any]:
    """`values` (a create or update input) with each belongs-to id given as the target's public id turned
    into the target's primary key, read in the current scope. A public id naming no visible record is
    `InvalidInput` naming the field, as an out-of-scope primary key is when saved, and never with the value."""
    from bast.errors import InvalidInput

    if not model.__bast__.public_references:  # no reference to a model with a public id: nothing to resolve
        return values
    resolved = dict(values)
    for column, target in public_references_of(model).items():
        value = resolved.get(column)
        if value is None or isinstance(value, int):  # absent, null, or the update's "not sent" sentinel
            continue
        if not _is_public_value(value):
            continue
        pk = await _reference_pk(target, value)
        if pk is None:
            raise InvalidInput(f"{column}: no {target.__name__} with this id", details={column: f"No {target.__name__} with this id"})
        resolved[column] = pk
    return resolved


async def resolve_filters(model: "type[Model]", filters: dict[str, Any]) -> dict[str, Any] | None:
    """`filters` (a generated list's exact filters) with each belongs-to filter given as the target's public
    id turned into its primary key; None when one names no visible record (the list is then empty)."""
    if not model.__bast__.public_references:
        return filters
    resolved = dict(filters)
    for column, target in public_references_of(model).items():
        value = resolved.get(column)
        if value is None or not _is_public_value(value):
            continue
        pk = await _reference_pk(target, value)
        if pk is None:
            return None
        resolved[column] = pk
    return resolved


def _is_public_value(value: object) -> bool:
    from uuid import UUID

    return isinstance(value, UUID | str)
