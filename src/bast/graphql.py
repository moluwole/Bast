"""The GraphQL door: a schema generated from ActionSpecs, served at `POST /graphql`.

Naming (fields and arguments are camelCase: `customer_id` -> `customerId`):

    list    Query     <plural>(first, after, <filters>): <Type>Page!   (`OrderPage { items, nextCursor }`)
                      with `Meta.pagination = "offset"`: <plural>(page, pageSize, <filters>): <Type>OffsetPage
                      (`OrderOffsetPage { items, totalCount, page, pageSize, hasNextPage }`)
    get     Query     <singular>(id): <Type>!
    other actions that do not mutate         Query     <camel name>(<inputs>)
    every mutating action                    Mutation  <camel name>(<inputs>)
    model changes and declared events        Subscription  (with `realtime`; see `bast._graphql_subscriptions`)

`id` fills the first record parameter of the generated get/update/delete; other actions take
their record parameters as `<param>Id`. Two fields or types with the same name are a
`ConfigurationError` when the schema is built.

Types: a model is an object type named after it, with its output fields (`Decimal` as the `Decimal` scalar,
`bast.types.BigInt` as the `BigInt` scalar, `int` as `Int`, `AsString` as `String`, `bast.Id` as `ID`, datetimes as `DateTime` in
the REST spelling, JSON dicts as `JSON`, `Literal` as `String`), plus a
field per relation whose target model is itself served through `get` or `list`: belongs-to as a
nullable object, has-many as a nullable list (at most `max_page_size` records, by id). Every
root field is nullable, so one failing field never erases its siblings' data. An action returning `None` answers `true`.

A mutation's answer is built and checked inside its action, before the commit (`_Answer`, the `render` the pipeline
calls): if GraphQL cannot send a value the client selected, the action fails, nothing is saved, the whole field is
null and the error names the first such value. A relation is loaded after the commit, in its own read-only context,
so one that fails is null on its own and the mutation stays saved. A null variable in an `@skip` or `@include` of
a mutation's selection is `bad_request` before the action runs (`_refuse_null_directives`). A read is not checked
ahead: it has nothing to undo.

Typed results: a Pydantic model (not a Bast model, not a `RootModel`), dataclass or TypedDict in a
return annotation, at the root, behind `| None`, in `list[...]` or nested in another one, is an
object type named after the class (or `bast.graphql_name`), its own docstring the description, one
per class however many actions use it (`UserError` -> `UserError`, `list[P]` -> `[P!]`; a class also
taken as an input is `UserErrorInput` there). Its fields are camelCase: a model's fields (not
`exclude=True`) and computed fields, a dataclass's fields, a TypedDict's keys; each field's
metadata holds the key REST renders under `OUTPUT_KEY`. A field is non-null unless its type is
optional, allows `None` in any other way (`Any`, `int | str | None`: `_may_be_null`) or the key `NotRequired` (or
`total=False`), and so is a list item (`list[Any]` is `[JSON]`); an argument is only for `X | None`: `errors:
list[UserError]` is `[UserError!]!`. A nested Bast model is its usual object type (its public `ID`, its relations loaded with the
caller's policies, as at the top level); a nested object class its type; recursive classes are
fine. The value is presented from the declared type (`_Builder.output_type`): each object as a
plain namespace (a TypedDict's `dict` read with `.get`, a missing key null; anything else with `getattr`),
each record as it is at the top level, leaves in REST's JSON spelling. A value that does not match
its declared type (a dict where a Pydantic model or dataclass is declared, anything but a `dict`
for a TypedDict, a leaf of the wrong type) fails its root field as an internal error, logged with
type names only, as REST refuses it (`serialization.JsonRenderer`). A class GraphQL cannot
follow stays `JSON` whole, dumped as REST dumps it: a custom serializer, a name that is not a
GraphQL name, a camelCase clash, a renamed dataclass or TypedDict field. So do unions of several
classes, and every other result that is not a model, a page or a scalar. A type name taken twice
is a `ConfigurationError`.

A page of a result class (`Page[Row]`, `OffsetPage[Row]`) as an action's whole result, or that `| None`, is an object
type `<Row's type>Page` or `<Row's type>OffsetPage` (or `graphql_name(page=, offset_page=)` on the row class), with the
fields of a page of a model (`_Builder.typed_page_type`). Anywhere else a page is `JSON`.

Enums: an `Enum` of strings (`_string_enum`: a `StrEnum`, a `str` mixin, a plain `Enum` of strings) in an action's
arguments, input fields or results is a GraphQL enum named after the class (or `bast.graphql_name`), one per class
(`_Builder.enum_type`). Its values are the members' names, each standing for the member's value: an argument reaches
the input model as the value (`plain`), as over REST; a result is shown by its value. A value the client sends that
is no member is `bad_request`, "Argument 'role': not one of Role's values" (or the variable, and the field path inside
it), never the value; a
result that is none fails its field as "The value of Query.myRole does not fit Role" (`_BastEnumType`). An `IntEnum`,
or any enum with a value that is not a string, stays `JSON`; model fields cannot be enums.

Numbers: `Decimal` is sent as a decimal string, never with an exponent (`format(d, "f")`), and takes a decimal
string or an integer; a float, as a literal or a variable, is refused. `BigInt` is sent as a string of base-10
digits and takes one or an integer, within 64 bits. `Int` stays graphql-core's 32-bit scalar. A value one of them
refuses is `bad_request` with the rule after the argument or variable it came in ("Argument 'total': a Decimal is a
decimal string or an integer"), never the value (`_value_message`). A result `Int` or `BigInt` cannot hold fails
its field as `internal_error`, "The value of <Type.field> does not fit Int" (or `BigInt`), logged as a warning with the
coordinate only (`_Schema.process_errors`). When the app serves this door, each model field declared plain `int`
logs a warning once per process (`_warn_plain_int`): keys, hidden fields, `BigInt` and `Int32` are left out.

Input types: an argument annotated with a Pydantic model (not a Bast model, not a `RootModel`) or a
`TypedDict` is an input object type named `<ClassName>Input` (`list[CheckoutItem]` ->
`[CheckoutItemInput!]!`, `list[X | None]` -> `[XInput]!`, nested lists and objects alike), one per
class however many actions use it. Its fields are camelCase and typed like model fields; a field is
nullable when its type is or when it is not required (a default, `total=False`, `NotRequired`).
Constraints stay the input model's job. The resolver turns the value back into the dict REST would
have sent (keys as REST accepts them: a string `validation_alias`, else the `alias`, else the
name; fields the client omitted left out, explicit nulls kept), so validation errors carry the same
`details` as over REST. String forward references Pydantic has not resolved yet (a model never
rebuilt) are resolved when the schema is built, as Pydantic would at the model's first validation
(`_model_fields`), so they are typed whether or not the app rebuilt the model. When one cannot be
resolved (a class that cannot be found, an annotation that raises), every forward reference of
that model not resolved yet stays `JSON`, as Pydantic cannot validate the model either. A class whose type or field names are not valid GraphQL names, `dict`
annotations and anything else without a GraphQL shape stay `JSON`. A field closing a cycle of
required (non-null, non-list) input object fields is `JSON` too, still non-null, since GraphQL
refuses a type no finite value fills; its value is passed through with REST keys. Each cycle is
walked on its own links from its member with the smallest type name, fields in declaration order,
and the field leading back to a type still being walked closes it
(`_Builder._close_required_cycles`). So the choice depends only on the classes in the cycle, never
on which actions or other types use them: an `A`/`B` cycle is always `AInput.b: BInput!`,
`BInput.a: JSON!`. Two classes giving the same type name, or an input type name taken by another
type, is a `ConfigurationError`.

Every action field: the request's caller (resolved at most once per request for public fields
and once for the others, see `_RequestContext`) -> `run_served(..., via="graphql")` (`run_action` inside the
action middleware, see `bast.middleware`, once per root field). Relation fields load in batches: the rows of one
relation under one root field (its response key, so aliases count apart) join one DataLoader
(`_LoadContext.relation_loader`), whose batch is read by `load_related` (one statement per level
and relation, chunked) inside a new read-only context for the same actor and organization as the
root field, so organization scoping and policy scopes apply exactly as they do to a top-level
query. The target's own `get` policy is then checked per record (or its `list` policy once per
batch); a refused row is `null` with its own error, its siblings unaffected. A record hidden
by either scope resolves to `null`.
Loaders are never shared between root fields, so a mutation's later root field reads what the
earlier ones wrote.

Errors: a `BastError` becomes a GraphQL error with its message and `extensions.code` (and
`extensions.details` for `validation_error`); errors in the request itself (syntax, unknown
fields, bad variables, and so a value the schema refuses: a wrong scalar, an unknown or missing
non-null input field) get code `bad_request`; anything else is logged on the `bast.graphql`
logger and shown only as "Internal server error" with code `internal_error`. A value the schema refuses is never
repeated (17tnw2bu3tv): its message is `<where>[ at <path>]: <rule>`, the variable or argument it came in, the field
path inside it (`items.0.qty`, as REST's `details`) and the rule ("Variable '$flag': a Boolean is true or false"),
built from document and schema names only and never from graphql-core's text, which quotes the value (a variable's in
`_Schema._value_errors`, a literal's or a variable default's in `_ValuesOfCorrectType`; an unrecognised refusal is
"not a valid value"). A key the input does not take is named only when `bast.errors.shown_name` allows it. A syntax
error stops before the first string, number or character it would quote (`_syntax_message`).

Uploads: an action's `Upload` parameter (see `bast.uploads`) is an argument of the `Upload` scalar
(`Upload!`, `Upload` for `Upload | None`, `[Upload!]!` for `list[Upload]`). The scalar is in the
schema whenever a served action takes an `Upload`, whether or not the `storage` feature is on; the
multipart transport (below) needs `storage`, so without it only a reference reaches it. It takes an
upload reference string, or a file sent with a multipart request: converted to a `SpooledPart`, its
content type checked and an empty file input counting as not sent, as over REST multipart (a
`[Upload!]!` whose every file input was empty is `[]`). A file mapped to any other argument is
refused: `bad_request` for a typed argument (its scalar refuses the file), `validation_error` for a
`JSON` one.

Transport: POST with a JSON body (no GET queries, no batching). With the `storage` feature on and
an action taking an `Upload` served, also `multipart/form-data` (the GraphQL multipart request
spec: `operations`, `map` and the files; each file mapped to at most one path, under `variables.`), capped at `REQUEST_UPLOAD_MAX_BYTES` on its
`Content-Length` and while it is received (413 `too_large`, before Strawberry reads the body); its
files are closed when the request ends, whatever the outcome. A JSON body is capped at `REQUEST_MAX_BYTES`
(413 `too_large`, the same way; `bast.body_limit`). GraphiQL at
GET only when `Settings.graphql_ide_enabled` (`GRAPHQL_IDE`, or `DEBUG` when that is unset), told not to
keep its headers editor (the credential) in the browser's `localStorage`;
introspection is on; queries nested deeper than `Settings.graphql_max_depth`, or selecting more than
`Settings.graphql_max_root_fields` root fields (aliases and root fragments included), are refused before anything
runs (`bad_request`); a document over `Settings.graphql_max_document_bytes` or
`Settings.graphql_max_document_lines` is refused before it is parsed, and,
before validation, one over `Settings.graphql_max_tokens`, `graphql_max_selections` or `graphql_max_overlaps`
(`bast._graphql_shape`, which the WebSocket's subscriptions share: one schema); a document of more than one
operation without `operationName` is refused (400 `bad_request`; `error` on the WebSocket) before an operation
is picked, as GraphQL over HTTP asks (`_OneOperation`); past
`Settings.graphql_max_relation_loads` relation fields in one request, further relation fields
resolve to null with a `bad_request` error. GraphQL answers 200 even when a field
fails: the errors are in the body.
"""

import asyncio
import dataclasses
import enum
import inspect
import logging
import re
import types
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID
from tempfile import SpooledTemporaryFile
from functools import partial
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    ForwardRef,
    Literal,
    NewType,
    NoReturn,
    Optional,
    TypeAliasType,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    override,
)
from weakref import WeakKeyDictionary

import strawberry
from cross_web import HTTPException as StrawberryHTTPException
from graphql import (
    BREAK,
    ArgumentNode,
    FieldNode,
    FragmentSpreadNode,
    GraphQLError,
    GraphQLIncludeDirective,
    GraphQLInputObjectType,
    GraphQLResolveInfo,
    GraphQLSkipDirective,
    InlineFragmentNode,
    IntValueNode,
    Node,
    ObjectFieldNode,
    OperationDefinitionNode,
    SelectionSetNode,
    StringValueNode,
    TokenKind,
    TypeInfo,
    TypeInfoVisitor,
    ValidationRule,
    VariableDefinitionNode,
    VariableNode,
    VariableValues,
    Visitor,
    get_directive_values,
    is_leaf_type,
    located_error,
    visit,
)
from graphql import SKIP, ValueNode, VisitorAction
# graphql-core's signatures name `GraphQLList[Unknown]` (its type parameter is not public), hence the ignores:
from graphql import is_list_type, is_non_null_type  # pyright: ignore[reportUnknownVariableType]
from graphql.pyutils import is_iterable  # pyright: ignore[reportUnknownVariableType]
from graphql.utilities.validate_input_value import validate_input_literal  # pyright: ignore[reportUnknownVariableType]
from graphql.validation import ValuesOfCorrectTypeRule
from cross_web import AsyncHTTPRequestAdapter

from pydantic_core import PydanticSerializationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send
from strawberry.asgi import GraphQL
from strawberry.dataloader import DataLoader
from strawberry.exceptions import MissingQueryError
from strawberry.extensions import AddValidationRules, QueryDepthLimiter, SchemaExtension
from strawberry.http import GraphQLHTTPResponse, GraphQLRequestData
from strawberry.scalars import JSON
from strawberry.schema.config import StrawberryConfig
from strawberry.schema.exceptions import CannotGetOperationTypeError, InvalidOperationTypeError
from strawberry.schema.schema_converter import CustomGraphQLEnumType, GraphQLCoreConverter
from strawberry.types.scalar import ScalarDefinition
from strawberry.types import ExecutionContext, ExecutionResult
from strawberry.types.field import StrawberryField
from strawberry.types.graphql import OperationType

from bast import policies
from bast._context import Actor, Via, open_context
from bast._graphql_shape import ShapeLimiter, lines_error
from bast._lazy import is_model_class, offset_page_class, page_class
from bast._naming import camel, snake_case
from bast.actions import ActionSpec
from bast.body_limit import allow_body
from bast.doors import (
    argument_organization,
    audit_refused_caller,
    error_details,
    is_public,
    resolve_caller,
    retry_after,
    run_served,
    served,
    switch_hint,
)
from bast.errors import BastError, Busy, ConfigurationError, InvalidInput, TooLarge, public_code, shown_name
from bast.hooks import Caller, get_hooks
from bast.json_depth import too_deep, too_deep_message
from bast.types import BIGINT_MAX, BIGINT_MIN, INT32_MAX, INT32_MIN, ApiMarker, Id, api_marker, bigint_text, parse_bigint
from bast.output_types import bare, contains_object_output, has_serializer, is_object_output, object_fields, reshapes, serializes_itself
from bast.output_types import TypedPage, strip_qualifiers, typed_page, typeddict_required_keys, valid_graphql_name
from bast.output_types import is_typeddict as _is_typeddict
from bast.serialization import (
    DECIMAL_TEXT_MOST,
    JsonRenderer,
    ResultMismatch,
    decimal_text_length,
    holds_bigint,
    json_values,
    not_utf8,
    result_mismatch,
    to_jsonable,
)
from bast.settings import Settings
from bast.subscriptions import subscription
from bast.uploads.multipart import (
    INCOMPLETE_BODY,
    NOT_MULTIPART,
    not_sent,
    not_upload_field,
    part_content_type,
    part_filename,
)
from bast.uploads.upload import SpooledPart, media_type

if TYPE_CHECKING:
    from pydantic import BaseModel
    from pydantic.fields import FieldInfo

    from bast.models.base import Model, Relation
    from bast.models.query import OffsetPage, Page

logger = logging.getLogger("bast.graphql")

PATH: Final = "/graphql"
DEFAULT_MAX_DEPTH: Final = 10
DEFAULT_MAX_ROOT_FIELDS: Final = 20
DEFAULT_MAX_TOKENS: Final = 1000
DEFAULT_MAX_SELECTIONS: Final = 600
DEFAULT_MAX_OVERLAPS: Final = 1000
INPUT_KEY: Final = "bast.input_key"
"""The `metadata` key of each field of a generated input type holding the key REST accepts for it
(what the resolver passes on): read by clients that build variables from REST-shaped values."""
OUTPUT_KEY: Final = "bast.output_key"
"""The metadata key, on each field of a generated output type, holding the key REST renders for it."""
_INTERNAL_MESSAGE: Final = "Internal server error"
_NAME_RE: Final = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_NOT_ENUM_VALUES: Final = frozenset({"true", "false", "null"})
"""Names GraphQL keeps for its own values: no enum value may take one."""
_RESERVED_TYPE_NAMES: Final = frozenset(
    {
        "Query", "Mutation", "Subscription", "String", "Int", "Float", "Boolean", "ID",
        "DateTime", "Date", "JSON", "Decimal", "BigInt", "Upload",
    }  # fmt: skip
)


# --- scalars --------------------------------------------------------------------------------------


def _passthrough_text(value: object) -> str:
    if isinstance(value, datetime | date):
        return cast(str, to_jsonable(value))
    if isinstance(value, str):  # already in its JSON spelling (see `_Row`)
        return value
    raise TypeError(f"Expected a date or datetime, got {type(value).__name__}")


def _parse_text(value: object) -> str:
    """Inputs stay strings: the action's input model parses and validates them."""
    if not isinstance(value, str):
        raise ValueError("Expected an ISO-8601 string")
    return value


_SPOOL_LOCKS: Final[WeakKeyDictionary[UploadFile, asyncio.Lock]] = WeakKeyDictionary()
"""The lock of each multipart file's spool, while the file lives: one GraphQL variable can be the
argument of several fields, each converted to its own `SpooledPart` over the one spool."""


def _parse_upload(value: object) -> str | SpooledPart:
    """An `Upload` argument: a reference string as sent (the action's input model checks it), or a
    file the multipart request mapped to it (a Starlette `UploadFile`, spooled by Starlette's form
    parser) as a `SpooledPart` sharing its spool, with its size counted. The content type sent is
    checked, and an empty file input dropped, by the resolver (`_upload_input`), which knows the
    argument; the spool is closed when the request ends (`GraphQLApp.__call__`)."""
    if isinstance(value, str):
        return value
    if isinstance(value, UploadFile):
        lock = _SPOOL_LOCKS.get(value)
        if lock is None:  # one lock per spool: a variable used by several fields shares its file
            lock = _SPOOL_LOCKS[value] = asyncio.Lock()
        spool = value.file
        spool.seek(0, 2)
        size = spool.tell()
        spool.seek(0)
        return SpooledPart(
            filename=value.filename or None,
            content_type=value.headers.get("content-type", ""),
            size=size,
            file=cast(SpooledTemporaryFile[bytes], spool),
            lock=lock,
        )
    raise ValueError("An upload must be an upload reference (a string) or a file sent with the request")


def _serialize_upload(value: object) -> NoReturn:
    raise TypeError("An upload is an input only")


class ScalarRefused(ValueError):
    """A value one of Bast's scalars refuses: the scalar's name and the rule it broke. Neither holds the value sent.
    The client is told the rule with the argument or variable it came in (`_value_message`)."""

    def __init__(self, scalar: str, reason: str) -> None:
        super().__init__(reason)
        self.scalar = scalar
        self.reason = reason


class _BastEnumType(CustomGraphQLEnumType):
    """The graphql-core type of an app's enum (`_Builder.enum_type`; `build_schema` gives each one this class): a value
    that is not one of its members is refused with `ScalarRefused`, so the client is told the argument or variable it
    came in and the rule, never graphql-core's message, which repeats the value and suggests the member names. A
    result that is not one of its values is `ScalarUnfit`: its field fails as an internal error naming the field's
    schema coordinate, logged without the value (`_Schema.process_errors`)."""

    def coerce_output_value(self, output_value: Any) -> str:
        try:
            return super().coerce_output_value(output_value)
        except (GraphQLError, ValueError):  # Strawberry's `ValueError` repeats the value too
            raise ScalarUnfit(self.name) from None

    def coerce_input_value(self, input_value: Any, hide_suggestions: bool = False) -> Any:
        try:
            return super().coerce_input_value(input_value, hide_suggestions)
        except GraphQLError:
            raise ScalarRefused(self.name, f"not one of {self.name}'s values") from None

    def coerce_input_literal(self, value_node: Any, hide_suggestions: bool = False) -> Any:
        try:
            return super().coerce_input_literal(value_node, hide_suggestions)
        except GraphQLError:
            raise ScalarRefused(self.name, f"not one of {self.name}'s values") from None


class ScalarUnfit(TypeError):
    """A result one of Bast's scalars cannot represent (a `BigInt` past 64 bits, a value no member of an enum has): the
    type's name only. Its field fails as an internal error naming the field's schema coordinate
    (`_Schema.process_errors`)."""

    def __init__(self, scalar: str) -> None:
        super().__init__(f"A value does not fit {scalar}")
        self.scalar = scalar


_INT_RULE: Final = f"an Int is a whole number from {INT32_MIN} to {INT32_MAX}"
_INT_REFUSED: Final = "Int cannot represent"
"""How graphql-core's own `Int` (`graphql.type.scalars`) begins every refusal, of an argument, a variable or a
result. `Int` stays graphql-core's (a type named `Int` cannot be redefined), so its refusals are recognised by this
wording, which holds no part of the value (`_int_refused`); a test calling graphql-core pins it."""


def _int_refused(error: GraphQLError) -> bool:
    """Whether `error` is graphql-core's `Int` refusing a value: its `original_error` chain ends in a
    `GraphQLError` (no other exception under it) that has no `extensions` (graphql-core's own refusal never has any;
    a resolver's client error does) and whose message begins `_INT_REFUSED`."""
    last = error
    while isinstance(last.original_error, GraphQLError):
        last = last.original_error
    return last.original_error is None and not last.extensions and last.message.startswith(_INT_REFUSED)


_INT_WARNED: Final[set[str]] = set()
"""The fields already warned about (`_warn_plain_int`), by module, qualified model name and field: a field is
named once per process, and a model of the same name in another module is named too."""


def _warn_plain_int(model: "type[Model]", name: str) -> None:
    """Warn, once per process, that a field the app declared plain `int` (a 64-bit column) is GraphQL `Int` (32 bits).
    Keys (`id`, `organization_id`, `<relation>_id`) are not the app's declaration and are left out; `BigInt` and
    `Int32` are how the app answers the warning."""
    key = f"{model.__module__}.{model.__qualname__}.{name}"
    if key in _INT_WARNED:
        return
    _INT_WARNED.add(key)
    logger.warning(
        "%s is a 64-bit int shown as GraphQL Int (32 bits): declare it bast.types.BigInt, or Int32 to accept the limit",
        f"{model.__name__}.{name}",
    )


_DECIMAL_RULE: Final = "a Decimal is a decimal string or an integer"


_DECIMAL_TOO_LONG: Final = f"a Decimal is at most {DECIMAL_TEXT_MOST} characters written out, without an exponent"
_INT_BITS_MOST: Final = 3322
"""The bit length past which an integer has more than `DECIMAL_TEXT_MOST` digits (`2**3322` has 1,001): an integer
argument longer is refused before `str` writes it."""


def _parse_decimal(value: object) -> str:
    """A `Decimal` argument: an integer, or a string `Decimal` reads and that is finite, as sent; at most
    `DECIMAL_TEXT_MOST` characters written out (`decimal_text_length`, computed without writing it)."""
    if isinstance(value, int) and not isinstance(value, bool):
        if value.bit_length() > _INT_BITS_MOST or len(text := str(value)) > DECIMAL_TEXT_MOST:
            raise ScalarRefused("Decimal", _DECIMAL_TOO_LONG)
        return text
    if isinstance(value, str):
        try:
            read = Decimal(value)
        except InvalidOperation:
            read = None
        if read is not None and read.is_finite():
            if decimal_text_length(read) > DECIMAL_TEXT_MOST:
                raise ScalarRefused("Decimal", _DECIMAL_TOO_LONG)
            return value
    raise ScalarRefused("Decimal", _DECIMAL_RULE)


def _parse_decimal_literal(node: Any, variables: Mapping[str, Any] | None = None) -> str:
    if isinstance(node, IntValueNode | StringValueNode):  # an integer literal's digits, kept as text
        return _parse_decimal(node.value)
    raise ScalarRefused("Decimal", _DECIMAL_RULE)


def _serialize_decimal(value: object) -> str:
    """A `Decimal` result, never with an exponent; a string is a result already in REST's spelling. A value longer
    than `DECIMAL_TEXT_MOST` written out is `ScalarUnfit` (an internal error naming the field, not the value)."""
    if isinstance(value, str):
        try:
            value = Decimal(value)
        except InvalidOperation:
            raise TypeError("Expected a Decimal") from None
    if isinstance(value, Decimal) and value.is_finite():
        if decimal_text_length(value) > DECIMAL_TEXT_MOST:
            raise ScalarUnfit("Decimal")
        return format(value, "f")
    raise TypeError(f"Expected a Decimal, got {type(value).__name__}")


_BIGINT_RULE: Final = f"a BigInt is a whole number from {BIGINT_MIN} to {BIGINT_MAX}, as a string or an integer"


def _parse_bigint(value: object) -> int:
    """A `BigInt` argument: an integer, or a string of base-10 digits, within 64 bits (`bast.types.parse_bigint`)."""
    try:
        return parse_bigint(value)
    except ValueError:
        raise ScalarRefused("BigInt", _BIGINT_RULE) from None


def _parse_bigint_literal(node: Any, variables: Mapping[str, Any] | None = None) -> int:
    if isinstance(node, IntValueNode | StringValueNode):  # an integer literal's digits, read as a string's
        return _parse_bigint(node.value)
    raise ScalarRefused("BigInt", _BIGINT_RULE)


def _serialize_bigint(value: object) -> str:
    """A `BigInt` result: an `int` in range as base-10 digits; a string of digits is a result already in REST's spelling."""
    if isinstance(value, int | str) and not isinstance(value, bool):
        try:
            return bigint_text(parse_bigint(value))
        except ValueError:
            pass
    raise ScalarUnfit("BigInt")


DateTimeScalar = NewType("DateTimeScalar", str)
BigIntScalar = NewType("BigIntScalar", int)
DecimalScalar = NewType("DecimalScalar", str)
DateScalar = NewType("DateScalar", str)
UploadScalar = NewType("UploadScalar", object)

_SCALARS: Final[dict[object, ScalarDefinition]] = {
    DateTimeScalar: strawberry.scalar(
        name="DateTime",
        description="An ISO-8601 date and time with its offset (UTC as `Z`).",
        serialize=_passthrough_text,
        parse_value=_parse_text,
    ),
    DecimalScalar: strawberry.scalar(
        name="Decimal",
        description="A decimal number as a string (`\"12.50\"`), or an integer; never a float.",
        serialize=_serialize_decimal,
        parse_value=_parse_decimal,
        parse_literal=_parse_decimal_literal,
    ),
    BigIntScalar: strawberry.scalar(
        name="BigInt",
        description="A 64-bit integer (-2^63 to 2^63 - 1) as a string of digits (`\"9223372036854775807\"`), or an integer.",
        serialize=_serialize_bigint,
        parse_value=_parse_bigint,
        parse_literal=_parse_bigint_literal,
    ),
    DateScalar: strawberry.scalar(
        name="Date", description="An ISO-8601 date.", serialize=_passthrough_text, parse_value=_parse_text
    ),
    UploadScalar: strawberry.scalar(
        name="Upload",
        description=(
            "A file: an upload reference (the `reference` of an upload link), or a file sent with a "
            "multipart request (the GraphQL multipart request spec)."
        ),
        serialize=_serialize_upload,
        parse_value=_parse_upload,
    ),
}
UPLOAD_TYPE_NAME: Final = "Upload"


_SCALAR_MARKERS: Final = ("bigint", "string", "id")
"""The `ApiMarker` kinds that decide a value's GraphQL type (`_value_type`): `BigInt`, `AsString` and `Id`."""


def _strip_annotated(tp: Any) -> Any:
    """`tp` without its `Annotated` wrappers, except a `BigInt`, an `AsString` or an `Id` (its marker decides the
    scalar: `_value_type`)."""
    marker = api_marker(tp)
    return tp if marker is not None and marker.kind in _SCALAR_MARKERS else bare(tp)


def _marked(annotation: Any, info: Any) -> Any:
    """A Pydantic field's annotation with its `BigInt`, `AsString` or `Id` marker: Pydantic moves the metadata of a
    field's own `Annotated` out of `info.annotation` into `info.metadata`, and `_value_type` reads the marker from
    the annotation."""
    for item in getattr(info, "metadata", ()):
        if isinstance(item, ApiMarker) and item.kind in _SCALAR_MARKERS and api_marker(annotation) is None:
            return Annotated[annotation, item]
    return annotation


def _unwrap_optional(tp: Any) -> tuple[Any, bool]:
    tp = _strip_annotated(tp)
    origin = get_origin(tp)
    if origin is Union or origin is types.UnionType:
        args = get_args(tp)
        rest = [arg for arg in args if arg is not type(None)]
        if len(rest) == 1 and len(rest) < len(args):
            return _strip_annotated(rest[0]), True
    return tp, False


def _recursive_alias(alias: TypeAliasType) -> bool:
    """Whether the PEP 695 type alias `alias` refers to itself in its value (through other aliases too)."""
    pending: list[Any] = [alias.__value__]
    seen: set[int] = set()
    while pending:
        tp = pending.pop()
        if tp is alias:
            return True
        if isinstance(tp, TypeAliasType):
            if id(tp) in seen:
                continue
            seen.add(id(tp))
            pending.append(tp.__value__)
        pending.extend(get_args(tp))
    return False


def _output_alias(tp: Any) -> Any:
    """An output annotation with `Annotated` and every plain PEP 695 type alias (`type Errs = list[Err]`)
    unwrapped to its value, so the alias is typed as what it names. A generic alias, or one that refers to
    itself, is kept: it stays `JSON`."""
    tp = _strip_annotated(tp)
    while isinstance(tp, TypeAliasType) and not tp.__type_params__ and not _recursive_alias(tp):
        tp = _strip_annotated(tp.__value__)
    return tp


type _Given = Mapping[Any, Callable[[], bool]]
"""What each type variable of a generic alias stands for, as whether it may be `null` (`_may_be_null`)."""
_NOTHING_GIVEN: Final[_Given] = {}


def _may_be_null(tp: Any, given: _Given = _NOTHING_GIVEN, seen: frozenset[int] = frozenset()) -> bool:
    """Whether a result of the type `tp` may be `null`: it allows `None` anywhere but inside a container (`Any`,
    `object`, a union or a `Literal` with `None`, a type alias of one, such as `JsonValue`, an unbound type variable),
    or Bast writes one of its values as `null` (a `RootModel` of such a type, an enum with a `None` member). A type
    that cannot be read (a name still written as a string) may be. `given` is what the type variables of the generic
    alias being read stand for; `seen` holds the aliases and `RootModel`s being read, for one naming itself."""
    tp = bare(tp)
    if tp is None or tp is type(None) or tp is Any or tp is object or isinstance(tp, str | ForwardRef):
        return True
    if isinstance(tp, TypeVar):
        if tp in given:
            return given[tp]()
        limits = tp.__constraints__ or ((tp.__bound__,) if tp.__bound__ is not None else ())
        return not limits or any(_may_be_null(limit) for limit in limits)
    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Union or origin is types.UnionType:
        return any(_may_be_null(arg, given, seen) for arg in args)
    if origin is Literal:
        return None in args
    alias: Any = tp if origin is None else origin
    inside = seen | {id(alias)}
    try:  # a type alias: read so, `typing_extensions`' own class of it (`JsonValue`) counts too
        value = getattr(alias, "__value__", alias)
    except Exception:  # noqa: BLE001  (evaluated only now, it names something that does not exist)
        return True
    if value is not alias:
        if id(alias) in seen:
            return False
        # Each argument is read as the place that passes it reads it, not as the alias's own body.
        names = zip(alias.__type_params__, args, strict=False)
        passed = {name: partial(_may_be_null, arg, given, seen) for name, arg in names}
        return _may_be_null(value, passed, inside)
    if not isinstance(tp, type):
        return False
    if issubclass(tp, enum.Enum):
        return any(member.value is None for member in tp)
    from pydantic import RootModel

    if not issubclass(tp, RootModel) or id(alias) in seen:
        return False
    model = cast(Any, tp)
    _resolve_references(model)
    return _may_be_null(model.model_fields["root"].annotation, seen=inside)


def _unwrap_output_optional(tp: Any) -> tuple[Any, bool]:
    """`_unwrap_optional` for an output annotation, through plain type aliases (`_output_alias`): also nullable when its
    type allows `None` in any other way (`_may_be_null`), so that a `None` there is an answer, never an error."""
    inner, nullable = _unwrap_optional(_output_alias(tp))
    return _output_alias(inner), nullable or _may_be_null(tp)


def _string_enum(tp: Any) -> bool:
    """Whether `tp` is an `Enum` class GraphQL shows as an enum: one with members, each valued by a `str` (a `StrEnum`,
    a `str` mixin, or a plain `Enum` of strings). An `IntEnum`, or an enum with any other value, is not."""
    return (
        isinstance(tp, type)
        and issubclass(tp, enum.Enum)
        and len(tp) > 0
        and all(isinstance(member.value, str) for member in cast(Iterable[enum.Enum], tp))
    )


def _value_type(
    tp: Any, enum_type: "Callable[[type[enum.Enum]], Any] | None" = None, *, result: bool = False
) -> Any:
    """The GraphQL type (as a Strawberry annotation) of a non-model value; JSON when nothing fits. `enum_type` (the
    schema builder's `_Builder.enum_type`) types an enum of strings (`_string_enum`); without it one is `JSON`.
    A `result`'s list items are nullable whenever their type allows `None` (`_may_be_null`), an argument's only when
    it is `X | None`."""
    marker = api_marker(tp)
    if marker is not None and marker.kind == "bigint":
        return BigIntScalar
    if marker is not None and marker.kind == "string":  # `AsString`: the decimal (or base-10) string as it is
        return str
    if marker is not None and marker.kind == "id":  # `Id`: a string that is an identifier
        return strawberry.ID
    if tp is bool or tp is int or tp is float or tp is str:
        return tp
    if getattr(tp, "__bast_record_ref__", False):  # an id naming a record (`bast.models.ids.record_ref`)
        return strawberry.ID if tp.takes_public_id() else int
    if tp is UUID:
        return str
    if tp is Decimal:
        return DecimalScalar
    if tp is datetime:
        return DateTimeScalar
    if tp is date:
        return DateScalar
    if get_origin(tp) is Literal and all(isinstance(value, str) for value in get_args(tp)):
        return str
    if enum_type is not None and _string_enum(tp):
        return enum_type(tp)
    if get_origin(tp) is list:
        args = get_args(tp)
        if len(args) == 1:
            inner, nullable = _unwrap_optional(args[0])
            item = _value_type(inner, enum_type, result=result)
            nullable = nullable or (result and _may_be_null(args[0]))
            return list[Optional[item]] if nullable else list[item]  # noqa: UP045
    return JSON


def _nullable(tp: Any, nullable: bool) -> Any:
    return Optional[tp] if nullable else tp  # noqa: UP045  (Strawberry needs a runtime type here)


def _valid_name(name: str) -> bool:
    return bool(_NAME_RE.fullmatch(name)) and not name.startswith("__")


@dataclass(frozen=True)
class _InputField:
    """One field of an input object class: where it lives on the Strawberry instance and the key
    REST accepts for it (the key the resolver writes into the plain dict)."""

    attr: str
    key: str
    graphql_name: str
    annotation: Any
    optional: bool
    description: str | None


def _is_object_input(tp: Any) -> bool:
    """Whether `tp` gets a generated input object type: a Pydantic model that is not a Bast model
    (nor a `RootModel`, whose REST shape is not an object), or a TypedDict."""
    if _is_typeddict(tp):
        return True
    from pydantic import BaseModel, RootModel

    return isinstance(tp, type) and issubclass(tp, BaseModel) and not issubclass(tp, RootModel) and not is_model_class(tp)


def _resolve_references(model: "type[BaseModel]") -> None:
    """Rebuild an incomplete `model` (`_model_fields`); one that cannot be is left as it is."""
    if model.__pydantic_complete__:
        return
    try:
        # `_types_namespace` is private, but the only way to rebuild without Pydantic adding
        # the calling frame's locals (this function's) to the names it resolves. Should a
        # release drop it, the call raises and the fields stay `JSON`: never retried without it.
        model.model_rebuild(raise_errors=False, _types_namespace={})
    except Exception:  # noqa: BLE001  (any error evaluating an annotation: e.g. `NotGeneric[int]`)
        logger.debug("Could not resolve the forward references of %s", model.__qualname__, exc_info=True)


def _model_fields(model: "type[BaseModel]") -> "dict[str, FieldInfo]":
    """`model.model_fields`, with the string forward references of an object input model resolved
    as Pydantic resolves them when it first validates the model: an incomplete model is rebuilt
    (`model_rebuild`) against its module and the namespace it was defined in, never this module's.

    Building the schema never fails because of a rebuild. A rebuild that fails, however, leaves
    the model incomplete and its fields as Pydantic left them: a missing name keeps every
    forward reference Pydantic had not resolved yet a `ForwardRef` (it resolves them all at once);
    a name that resolves but cannot be validated (a plain class) is swapped in as that type; either
    way the field has no GraphQL shape, so it is `JSON`. Pydantic cannot validate such a model
    either, so an app refuses to start on an action that takes one (`actions.ensure_input_complete`);
    the `JSON` fallback remains for a schema built directly."""
    if _is_object_input(model):
        _resolve_references(model)
    return model.model_fields


_NO_KEY: Final = object()


def _rest_key(name: str, info: Any, by_alias: bool) -> Any:
    """The key REST sends for a field with Pydantic `FieldInfo` `info` (None: no alias given):
    the string `validation_alias`, else the `alias`, else the name (the name when the class does
    not validate by alias; an `AliasChoices`' first string choice). `_NO_KEY` for an `AliasPath`,
    which has no flat key."""
    from pydantic import AliasChoices

    if info is None or not by_alias:
        return name
    validation_alias = info.validation_alias
    if validation_alias is None:
        return info.alias or name
    if isinstance(validation_alias, str):
        return validation_alias
    if isinstance(validation_alias, AliasChoices) and isinstance(validation_alias.choices[0], str):
        return validation_alias.choices[0]
    return _NO_KEY


def _typeddict_rest_keys(cls: type) -> dict[str, str] | None:
    """Key name -> the key REST sends for it, read from the schema Pydantic itself validates the
    TypedDict with (so `Annotated` aliases, alias generators and the class's config all apply);
    None when a key has no flat string key (an `AliasPath`) or the schema is not the expected shape.
    """
    from pydantic import PydanticUserError, TypeAdapter

    try:
        schema: Mapping[str, Any] | None = cast(Mapping[str, Any], TypeAdapter(cls).core_schema)
    except PydanticUserError:  # Pydantic cannot validate it: neither can the action's input model
        return None
    definitions: dict[str, Mapping[str, Any]] = {}
    while schema is not None and schema.get("type") in ("definitions", "definition-ref"):
        if schema["type"] == "definitions":
            definitions.update((item["ref"], item) for item in schema["definitions"] if "ref" in item)
            schema = schema["schema"]
        else:
            schema = definitions.get(schema["schema_ref"])
    if schema is None or schema.get("type") != "typed-dict":
        return None
    by_alias = schema.get("config", {}).get("validate_by_alias", True) is not False
    keys: dict[str, str] = {}
    for name, field in cast(Mapping[str, Mapping[str, Any]], schema["fields"]).items():
        alias: Any = field.get("validation_alias") if by_alias else None
        if alias is None:
            keys[name] = name
        elif isinstance(alias, str):
            keys[name] = alias
        else:
            # A path is [key, ...]; choices are [[key, ...], ...]: only a one-key path, or choices
            # whose first is one, is a flat key REST sends.
            first: Any = alias[0] if alias and isinstance(alias[0], list) else alias
            if not (isinstance(first, list) and len(first) == 1 and isinstance(first[0], str)):  # pyright: ignore[reportUnknownArgumentType]
                return None
            keys[name] = first[0]
    return keys


def _typeddict_field_info(annotation: Any) -> Any:
    """The Pydantic `FieldInfo` given to a TypedDict key through `Annotated` (merged as Pydantic
    merges them), looking through `Required` / `NotRequired` / `ReadOnly`; None when there is none.
    Only its description is read: keys come from `_typeddict_rest_keys`."""
    from pydantic.fields import FieldInfo

    tp = annotation
    while getattr(get_origin(tp), "_name", None) in ("Required", "NotRequired", "ReadOnly"):
        tp = get_args(tp)[0]
    if get_origin(tp) is not Annotated or not any(isinstance(item, FieldInfo) for item in getattr(tp, "__metadata__", ())):
        return None
    return FieldInfo.from_annotation(tp)


def _holds_id(tp: Any) -> bool:
    """Whether an annotation holds an `Id`: itself, or inside an `Annotated`, a union, a list or another container.
    It never raises (`api_marker` refuses two markers): it is asked of keys whose markers nothing else reads."""
    metadata = getattr(tp, "__metadata__", ()) if get_origin(tp) is Annotated else ()
    return any(isinstance(item, ApiMarker) and item.kind == "id" for item in metadata) or any(
        _holds_id(arg) for arg in get_args(tp)
    )


def _input_fields(cls: type) -> list[_InputField] | None:
    """The fields of an object input class, or None when they cannot be described (JSON then)."""
    fields: list[_InputField] = []
    if _is_typeddict(cls):
        try:
            hints = get_type_hints(cls)
            extras = get_type_hints(cls, include_extras=True)
            keys = _typeddict_rest_keys(cls)
        except (NameError, TypeError):  # an unresolvable forward reference: leave the value to the action
            return None
        if keys is None or set(keys) != set(hints):
            return None
        required = typeddict_required_keys(cls, extras)
        for index, (name, annotation) in enumerate(hints.items()):
            info = _typeddict_field_info(extras.get(name))
            if _holds_id(extras.get(name)):  # `hints` has no `Annotated`, so no `Id` marker
                annotation = strip_qualifiers(extras[name])
            description = None if info is None else info.description
            fields.append(_InputField(f"f{index}", keys[name], camel(name), annotation, name not in required, description))
    else:
        from pydantic import BaseModel

        model = cast(type[BaseModel], cls)
        by_alias = model.model_config.get("validate_by_alias", True) is not False
        for index, (name, info) in enumerate(_model_fields(model).items()):
            key = _rest_key(name, info, by_alias)
            if key is _NO_KEY:
                return None
            fields.append(_InputField(f"f{index}", key, camel(name), _marked(info.annotation, info), not info.is_required(), info.description))
    names = [field.graphql_name for field in fields]
    if not names or not all(_valid_name(name) for name in names) or len(set(names)) < len(names):
        return None  # (GraphQL has no object type without fields: a class with none stays `JSON`)
    return fields


def _aliasing_differs(config: Mapping[str, Any]) -> bool:
    """Whether a Pydantic config changes which keys a field is validated under."""
    return (
        config.get("alias_generator") is not None
        or config.get("validate_by_alias", True) is False
        or bool(config.get("validate_by_name"))
        or bool(config.get("populate_by_name"))
    )


def _own_config(cls: type) -> Mapping[str, Any] | None:
    """The config a TypedDict or dataclass brings itself (None: Pydantic validates it with the
    enclosing one). A TypedDict's comes from it or a TypedDict base, as Pydantic reads it."""
    if _is_typeddict(cls):
        pending: list[Any] = [cls]
        while pending:
            current = pending.pop(0)
            config = vars(current).get("__pydantic_config__") if isinstance(current, type) else None
            if config is not None:
                return cast(Mapping[str, Any], config)
            pending.extend(getattr(current, "__orig_bases__", ()))
        return None
    return cast(Mapping[str, Any] | None, getattr(cls, "__pydantic_config__", None))


def _nested_types(tp: Any) -> list[Any]:
    """The annotations Pydantic builds inside `tp` when it validates a value of it."""
    from pydantic import BaseModel

    if isinstance(tp, TypeAliasType):
        return [tp.__value__]
    if isinstance(tp, type):
        if issubclass(tp, BaseModel):
            return [info.annotation for info in _model_fields(tp).values()]
        cls = cast(object, tp)
        if _is_typeddict(cls) or dataclasses.is_dataclass(cls) or (issubclass(tp, tuple) and hasattr(cls, "_fields")):
            try:
                return list(get_type_hints(cls).values())
            except (NameError, TypeError):
                return []
        return []
    return list(get_args(tp))


def _inheriting_typeddicts(config: Mapping[str, Any], annotations: Iterable[Any]) -> frozenset[type]:
    """The TypedDicts without a config of their own that Pydantic may validate under an aliasing
    config other than the default inside one schema (a model's, with `config`, holding
    `annotations`), so whose keys are not the ones `_typeddict_rest_keys` reads.

    Such a TypedDict takes the config of what encloses it (a model, a TypedDict or dataclass with a
    config; one with none passes on its own enclosing one). Pydantic builds it once per schema and
    shares that definition with every use, nested models included (their definitions are merged
    into the enclosing schema), so a single path to it under a differing config makes every use
    of it in the schema suspect."""
    from pydantic import BaseModel

    found: set[type] = set()
    seen: set[tuple[int, bool]] = set()
    pending: list[tuple[Any, bool]] = [(tp, _aliasing_differs(config)) for tp in annotations]
    while pending:
        tp, differs = pending.pop()
        if isinstance(tp, type | TypeAliasType):
            if (id(tp), differs) in seen:
                continue
            seen.add((id(tp), differs))
        if isinstance(tp, type) and issubclass(tp, BaseModel):
            differs = _aliasing_differs(tp.model_config)
        elif isinstance(tp, type) and (_is_typeddict(tp) or dataclasses.is_dataclass(tp)):
            own = _own_config(tp)
            if own is not None:
                differs = _aliasing_differs(own)
            elif differs and _is_typeddict(tp):
                found.add(tp)
        pending.extend((inner, differs) for inner in _nested_types(tp))
    return frozenset(found)


@dataclass(frozen=True)
class _OutputField:
    """One field of an object output class: its Python name (where its value is read, and the attribute
    of the presented object), the key REST renders for it, its GraphQL name, its annotation, whether it
    may be missing (a `NotRequired` key) and its description."""

    name: str
    key: str
    graphql_name: str
    annotation: Any
    optional: bool
    description: str | None
    whole: bool = False  # `JSON`, presented as REST dumps it (`SerializeAsAny` somewhere in the annotation)


def _custom_serializer(tp: Any) -> bool:
    """Whether a `PlainSerializer` or `WrapSerializer` sits anywhere inside the annotation `tp`."""
    if get_origin(tp) is Annotated and any(has_serializer(item) for item in tp.__metadata__):
        return True
    return any(_custom_serializer(arg) for arg in get_args(tp))


def _serializes_as_any(tp: Any) -> bool:
    """Whether `SerializeAsAny` (or another marker that dumps a value by its own class) sits anywhere inside the
    annotation `tp`: what REST sends there is the value's own fields, which no static GraphQL type follows."""
    if get_origin(tp) is Annotated and any(reshapes(item) for item in tp.__metadata__):
        return True
    return any(_serializes_as_any(arg) for arg in get_args(tp))


def _strip_qualifiers(tp: Any) -> Any:
    """`tp` without `Required` / `NotRequired` / `ReadOnly`."""
    while getattr(get_origin(tp), "_name", None) in ("Required", "NotRequired", "ReadOnly"):
        tp = get_args(tp)[0]
    return tp


def _output_fields(cls: type) -> list[_OutputField] | None:
    """The fields of an object output class, or None when GraphQL cannot follow what REST renders for
    it (the value stays `JSON`, dumped as REST dumps it): no field at all (an empty acknowledgement, or
    `SerializeAsAny[BaseModel]`, whose type is the empty `BaseModel`), a custom serializer (`model_serializer`,
    `field_serializer`, a `PlainSerializer` or `WrapSerializer` on a field), a field name that is not a
    GraphQL name or that clashes after camelCase, a dataclass or TypedDict whose annotations cannot be
    resolved, or one that renames a field (an alias, an alias generator), whose rendered key Pydantic
    takes from the class's config or the enclosing one.

    A field left out per value (`exclude_if`, on a model, dataclass or TypedDict field or a computed field)
    keeps the whole class `JSON` too: it is then dumped as REST dumps it, the field present exactly when REST
    sends it.

    A Pydantic model's fields are its `model_fields` (not `exclude=True`) then its computed fields,
    each rendered under its serialization alias when the model serializes by alias, else its name.
    A dataclass's are its fields, a TypedDict's its keys, neither `exclude=True` (`Field(exclude=True)` as a
    dataclass default or in `Annotated`); a key that is not required (`NotRequired`, or every key with
    `total=False`, read from the resolved annotations: `output_types.typeddict_required_keys`) may be
    missing."""
    from pydantic import BaseModel

    if serializes_itself(cls):
        return None
    fields: list[_OutputField] = []
    if issubclass(cls, BaseModel):
        by_alias = cls.model_config.get("serialize_by_alias") is True
        for name, info in _model_fields(cls).items():
            if info.exclude is True:
                continue
            if getattr(info, "exclude_if", None) is not None:  # left out per value: no static field can follow
                return None
            if any(has_serializer(item) for item in info.metadata):
                return None
            if _custom_serializer(info.annotation):
                return None
            key = (info.serialization_alias or info.alias or name) if by_alias else name
            annotation: Any = info.annotation
            whole = any(reshapes(item) for item in info.metadata)
            if whole:  # the marker Pydantic moved into the field's metadata goes back on, for REST's dump
                annotation = Annotated[annotation, *info.metadata]
            else:
                annotation = _marked(annotation, info)
            whole = whole or _serializes_as_any(annotation)
            fields.append(_OutputField(name, key, camel(name), annotation, False, info.description, whole))
        for name, computed in cls.model_computed_fields.items():
            if getattr(computed, "exclude_if", None) is not None:
                return None
            key = (computed.alias or name) if by_alias else name
            fields.append(_OutputField(name, key, camel(name), computed.return_type, False, computed.description))
    else:
        plain = cast(type[object], cls)
        config = _own_config(plain) or {}
        if config.get("alias_generator") is not None:
            return None
        found = object_fields(plain)
        if found is None:  # an unresolvable forward reference: GraphQL cannot type it
            return None
        for item in found:
            if item.excluded:  # `Field(exclude=True)`, as a default or in `Annotated`: REST never sends it
                continue
            if item.exclude_if is not None:
                return None
            info = item.info
            if _custom_serializer(item.annotation) or (info is not None and (info.serialization_alias or info.alias) not in (None, item.name)):
                return None
            description = None if info is None else info.description
            fields.append(
                _OutputField(
                    item.name, item.name, camel(item.name), _strip_qualifiers(item.annotation), item.may_be_missing, description,
                    _serializes_as_any(item.annotation),
                )
            )
    names = [field.graphql_name for field in fields]
    if not names or not all(_valid_name(name) for name in names) or len(set(names)) < len(names):
        return None  # (GraphQL has no object type without fields: a class with none stays `JSON`)
    return fields


def _own_doc(cls: type) -> str | None:
    """The class's own docstring, cleaned; None without one (a dataclass's generated signature is none)."""
    doc = cls.__dict__.get("__doc__")
    if not isinstance(doc, str) or not doc.strip():
        return None
    if dataclasses.is_dataclass(cls) and doc.startswith(f"{cls.__name__}("):
        return None
    return inspect.cleandoc(doc)


# --- runtime values -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Caller:
    actor: Actor
    organization_id: int | None


class _EventLoads:
    """The relation loads of one subscription event, shared by every subscription it reaches: one publication's
    record re-read for one receiver group (one caller) is one `_Row`, queued to each subscription of the group,
    and this cache (on that row, and on every row a relation of it loads) holds each relation's result by
    (parent row, relation), so the second and later subscriptions await the first one's load instead of
    reading again. It lives as long as the group's rows of that one publication: no result outlives the event
    (relation loaders keep no cache across requests for the same reason, `_LoadContext.relation_loader`), and
    it only ever serves `caller`'s rows (`_Row.loads`). It also holds the group's executions of the event
    (`executions`: `bast._graphql_subscriptions.SharedEventExecutor`), so subscriptions of the group with one
    document, variables and operation name run the selection once."""

    __slots__ = ("caller", "executions", "results")

    def __init__(self, caller: _Caller) -> None:
        self.caller = caller
        self.results: dict[tuple[int, str], tuple[_Row, asyncio.Future[Any]]] = {}
        """Each load by (id of the parent row, relation name), with the row (kept, so the id stays its own)."""
        self.executions: dict[Hashable, asyncio.Future[Any]] = {}
        """Each execution of the event's selection for `caller`, by (caller, document key)."""


type _Present = Callable[[Any, _Caller], Any]
"""Turns one non-null value of a declared output type into what GraphQL reads (`_Builder.output_type`)."""


def _retrieved(future: "asyncio.Future[Any]") -> None:
    if not future.cancelled():
        future.exception()


class _Row:
    """A model instance as GraphQL reads it: its output fields in their JSON spelling (read by
    `_read_field`), plus the record and caller its relation fields load with, and, for a subscription event,
    the loads its relation fields share (`_EventLoads`)."""

    __slots__ = ("record", "caller", "values", "loads")

    def __init__(self, record: "Model", caller: _Caller, loads: _EventLoads | None = None) -> None:
        assert loads is None or loads.caller == caller  # a receiver group's loads never serve another caller
        self.record = record
        self.caller = caller
        self.values = cast(dict[str, Any], to_jsonable(record))
        self.loads = loads


def _read_field(root: Any, name: str) -> object:
    """Strawberry's default resolver: a `_Row`'s fields come from its values, never its attributes."""
    if isinstance(root, _Row):
        return root.values[name]
    return getattr(root, name)


@dataclass(frozen=True)
class _PageRow:
    items: list[Any]
    """Each a `_Row`, or a result class's row as its presenter gives it."""

    next_cursor: str | None


@dataclass(frozen=True)
class _OffsetPageRow:
    items: list[Any]
    total_count: int
    page: int
    page_size: int
    has_next_page: bool


def _plain_leaf(tp: type) -> _Present:
    """The presenter of a `str`, `int`, `bool` or `float` leaf: what Pydantic's serializer for `tp` takes
    without a warning, as REST's adapter (`warnings="error"`) takes it, spelled as REST spells it. So a
    `str` takes a `str` (a subclass too), an `int` an `int` (a `bool` too: REST sends it as `1` or `0`),
    a `float` an `int` or a `float` (sent as a float), a `bool` a `bool`; anything else is refused
    (`ResultMismatch`) rather than coerced by GraphQL, which REST would not do."""
    accepted: tuple[type, ...] = (int, float) if tp is float else (tp,)

    def present(value: Any, caller: _Caller) -> Any:
        if not isinstance(value, accepted):
            raise _mismatch(tp, value)
        return value if tp is str or tp is bool else tp(value)

    return present


def _mismatch(declared: type, value: object) -> ResultMismatch:
    return ResultMismatch(
        f"The result does not match its declared type: expected {declared.__qualname__}, got {type(value).__qualname__}"
    )


def _row_presenter(model: "type[Model]") -> _Present:
    """The presenter of a record nested in a typed result: a `_Row` with the caller; anything but an
    instance of `model` is refused (`ResultMismatch`), never shown through `to_jsonable`."""

    def present(value: Any, caller: _Caller) -> Any:
        if not isinstance(value, model):
            raise _mismatch(model, value)
        return _Row(value, caller)

    return present


def _leaf(tp: Any) -> _Present:
    """The presenter of a value GraphQL shows as a scalar (`JSON` included): its JSON spelling as REST
    renders it, by a `TypeAdapter` of its annotation built once, dumped in Python mode and turned into JSON values
    as REST turns its dump (`serialization.json_values`: a datetime by `serialization._datetime`, so a naive one
    is UTC with `Z`), `str`, `int`, `bool` and `float` by `_plain_leaf`. An annotation Pydantic builds no adapter for alone (an arbitrary class, which the
    enclosing model allows with `arbitrary_types_allowed`) is built with arbitrary types allowed, as
    REST's adapter of the enclosing class builds it; one it cannot build even so refuses every value. A
    value that does not match the annotation is refused (`ResultMismatch`, naming types only), as REST
    refuses it."""
    if tp == Id:  # a `str` like any other: only its GraphQL type differs
        tp = str
    if tp is str or tp is int or tp is bool or tp is float:
        return _plain_leaf(tp)
    if _bigint_in_json(tp):  # each `BigInt` the base-10 string its declared type writes, as REST writes it
        return _declared_values(tp)
    from pydantic import ConfigDict, TypeAdapter

    try:
        adapter: Any = TypeAdapter(tp)
    except Exception:  # noqa: BLE001  (any annotation Pydantic cannot build alone)
        try:
            adapter = TypeAdapter(tp, config=ConfigDict(arbitrary_types_allowed=True))
        except Exception:  # noqa: BLE001  (REST cannot render it either: refuse rather than guess a spelling)
            logger.debug("No TypeAdapter for %r: every value is refused", tp, exc_info=True)

            def refuse(value: Any, caller: _Caller) -> Any:
                raise ResultMismatch(f"The result has a value of a type with no serializer: {type(value).__qualname__}")

            return refuse

    def present(value: Any, caller: _Caller) -> Any:
        try:
            return json_values(adapter.dump_python(value, mode="python", warnings="error"))
        except PydanticSerializationError:
            raise result_mismatch(tp, value) from None
        except UnicodeDecodeError:  # (its message names the byte, and it holds the value)
            raise not_utf8(tp) from None

    return present


def _bigint_in_json(tp: Any) -> bool:
    """Whether `tp` holds a `BigInt` GraphQL types `JSON` (in a union, a dict, a tuple), not as its `BigInt` scalar,
    which writes the string itself."""
    if not holds_bigint(tp):
        return False
    shown = _value_type(bare(tp))
    while get_origin(shown) is list:
        shown = _unwrap_optional(get_args(shown)[0])[0]
    return shown is JSON


def _declared_values(tp: Any) -> _Present:
    """The presenter of a value whose annotation holds a `BigInt` (`serialization.holds_bigint`): REST's JSON values of
    it (`JsonRenderer.values`), so a `BigInt` in a union or a dict GraphQL types `JSON` is a string, not a number."""
    values = JsonRenderer(tp).values

    def present(value: Any, caller: _Caller) -> Any:
        return values(value)

    return present


_PRESENTING: Final[ContextVar[set[int] | None]] = ContextVar("bast_graphql_presenting", default=None)
"""The ids of the objects of a typed result being presented, from the root to the one at hand."""


def _object_presenter(cls: type, fields: list[tuple[str, _Present]]) -> _Present:
    """The presenter of the object output class `cls`, whose fields (Python name, presenter) are
    `fields` (filled after it is made, so recursive classes can use it): a `SimpleNamespace` by Python
    name, which Strawberry reads with `getattr`. A TypedDict's value must be a `dict`, read with
    `.get` (a missing key is null, an undeclared one never read); a Pydantic model's or dataclass's an
    instance of `cls` (a subclass shows the declared fields only), read with `getattr`. Anything else
    is refused (`ResultMismatch`), as REST refuses it, and so is a value holding itself (a cycle, which
    REST's dump refuses too), found by the ids of the objects being presented (`_PRESENTING`)."""
    mapping_class = _is_typeddict(cls)

    def present(value: Any, caller: _Caller) -> Any:
        if not (isinstance(value, dict) if mapping_class else isinstance(value, cls)):
            raise _mismatch(cls, value)
        path = _PRESENTING.get()
        token = None
        if path is None:
            path = set[int]()
            token = _PRESENTING.set(path)
        if id(value) in path:
            raise ResultMismatch(f"The result holds itself: a {type(value).__qualname__} inside itself")
        path.add(id(value))
        try:
            if mapping_class:
                mapping = cast(dict[str, Any], value)
                items = ((name, show, mapping.get(name)) for name, show in fields)
            else:
                items = ((name, show, getattr(value, name)) for name, show in fields)
            return types.SimpleNamespace(**{name: None if item is None else show(item, caller) for name, show, item in items})
        finally:
            path.discard(id(value))
            if token is not None:
                _PRESENTING.reset(token)

    return present


def _list_presenter(item: _Present) -> _Present:
    """The presenter of a `list[...]`: a `list` only, as Pydantic's list serializer takes it on REST (a `str`,
    `dict`, `tuple` or generator is refused, never iterated)."""

    def present(value: Any, caller: _Caller) -> Any:
        if not isinstance(value, list):
            raise _mismatch(list, value)
        return [None if each is None else item(each, caller) for each in cast(list[Any], value)]

    return present


def _page_row(page: "Page[Any]", items: list[Any]) -> _PageRow:
    return _PageRow(items, page.next_cursor)


def _offset_page_row(page: "OffsetPage[Any]", items: list[Any]) -> _OffsetPageRow:
    return _OffsetPageRow(items, page.total_count, page.page, page.page_size, page.has_next_page)


def _page_presenter(page: type, item: _Present) -> _Present:
    """The presenter of a page of a result class (`page`: `Page` or `OffsetPage`), each row by `item`; any other value
    is refused (`ResultMismatch`), as REST refuses it."""
    items = _list_presenter(item)
    row: Callable[[Any, list[Any]], Any] = _offset_page_row if page is offset_page_class() else _page_row

    def present(value: Any, caller: _Caller) -> Any:
        if not isinstance(value, page):
            raise _mismatch(page, value)
        return row(value, items(value.items, caller))

    return present


@dataclass(frozen=True)
class _Output:
    """How an action's result becomes a GraphQL value (`typed`: through `presenter`, compiled from the
    declared type)."""

    kind: Literal["model", "page", "offset_page", "models", "none", "value", "typed"]
    presenter: _Present | None = None

    def present(self, value: Any, caller: _Caller) -> Any:
        if self.kind == "none":
            return True
        if value is None:
            return None
        if self.kind == "typed":
            assert self.presenter is not None
            return self.presenter(value, caller)
        if self.kind == "model":
            return _Row(cast("Model", value), caller)
        if self.kind == "page":
            page = cast("Page[Model]", value)
            return _page_row(page, [_Row(item, caller) for item in page.items])
        if self.kind == "offset_page":
            numbered = cast("OffsetPage[Model]", value)
            return _offset_page_row(numbered, [_Row(item, caller) for item in numbered.items])
        if self.kind == "models":
            return [_Row(item, caller) for item in cast("list[Model]", value)]
        return to_jsonable(_enum_values(value))


def _enum_values(value: Any) -> Any:
    """`value` with each enum member (also in a dict or list) as its value: a GraphQL enum type shows that
    value by its member's name, typed JSON shows it as REST spells it."""
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, dict):
        return {key: _enum_values(item) for key, item in cast(dict[Any, Any], value).items()}
    if isinstance(value, list | tuple):
        return [_enum_values(item) for item in cast(list[Any] | tuple[Any, ...], value)]
    return value


# --- a mutation's answer, checked before the commit ------------------------------------------------


type _At = tuple["_At | None", str | int]
"""Where a value sits in the response: the place holding it, and its key or index there."""
type _Check = Callable[[Any, _At], None]
"""Raises the located `GraphQLError` for the first value GraphQL cannot send, of one presented value at a place."""


def _located(exc: Exception, nodes: list[FieldNode], at: _At) -> GraphQLError:
    path: list[str | int] = []
    place: _At | None = at
    while place is not None:
        place, key = place
        path.append(key)
    return located_error(exc, nodes, path[::-1])


def _included(info: GraphQLResolveInfo[Any], node: FieldNode | FragmentSpreadNode | InlineFragmentNode) -> bool:
    """Whether the client's `@skip` and `@include` leave `node` in its request."""
    if not node.directives:
        return True
    values: Any = info.variable_values  # Strawberry gives its resolvers the plain dict of them
    if not isinstance(values, VariableValues):
        values = VariableValues({}, values)
    skip = get_directive_values(GraphQLSkipDirective, node, values)
    include = get_directive_values(GraphQLIncludeDirective, node, values)
    return not (skip and skip["if"]) and not (include and not include["if"])


def _selected(info: GraphQLResolveInfo[Any], nodes: list[FieldNode]) -> dict[str, list[FieldNode]]:
    """The fields selected of the object the fields `nodes` answer, by response key, through fragments, each with
    every node that selects it. Bast's schema has no interface or union, so a fragment always applies."""
    found: dict[str, list[FieldNode]] = {}
    spread: set[str] = set()

    def collect(selections: SelectionSetNode) -> None:
        for node in selections.selections:
            if isinstance(node, FieldNode):
                if _included(info, node):
                    found.setdefault((node.alias or node.name).value, []).append(node)
            elif isinstance(node, InlineFragmentNode):
                if _included(info, node):
                    collect(node.selection_set)
            elif isinstance(node, FragmentSpreadNode) and node.name.value not in spread and _included(info, node):
                spread.add(node.name.value)
                collect(info.fragments[node.name.value].selection_set)

    for node in nodes:
        if node.selection_set is not None:
            collect(node.selection_set)
    return found


def _refuse_null_directives(info: GraphQLResolveInfo[Any]) -> None:
    """Refuse a mutation whose selection, at any depth and through its fragments, has an `@skip` or `@include` with a
    null variable, before its action runs. `$yes: Boolean = true` may be null and a directive's `if` may not;
    graphql-core notices only at an object that is there, so the client could undo some of the action's outcomes and
    keep others: a refused sign-in's record, not the accepted one's. Refused whatever the action would answer."""
    values: Any = info.variable_values
    if isinstance(values, VariableValues):
        values = values.coerced
    spread: set[str] = set()

    def read(selections: SelectionSetNode | None) -> None:
        for node in () if selections is None else selections.selections:
            for directive in node.directives or ():
                if directive.name.value not in ("skip", "include"):
                    continue
                for argument in directive.arguments or ():
                    given = argument.value
                    if isinstance(given, VariableNode) and values.get(given.name.value) is None:
                        raise GraphQLError(
                            _placed(f"Variable '${given.name.value}'", [], "must not be null"),
                            extensions={"code": public_code("bad_request")},
                        )
            if isinstance(node, FieldNode | InlineFragmentNode):
                read(node.selection_set)
            elif isinstance(node, FragmentSpreadNode) and node.name.value not in spread:
                spread.add(node.name.value)
                read(info.fragments[node.name.value].selection_set)

    for node in info.field_nodes:
        read(node.selection_set)


def _answer_check(info: GraphQLResolveInfo[Any], returns: Any, nodes: list[FieldNode], field: str) -> _Check:
    """The check of a presented value of the GraphQL type `returns`, answered at the fields `nodes` (`field` is their
    schema coordinate): null only where the type allows it, and each selected leaf through its own type's
    `coerce_output_value`, which is what sends it. So it refuses exactly what graphql-core would, with the same
    error at the same place, and stops at the first. A relation field (the one kind with a resolver) loads after
    the commit and is not checked. An object's selection is read once, however many rows the value has
    (its directives' variables have values: `_refuse_null_directives`)."""
    if is_non_null_type(returns):
        inner = _answer_check(info, cast(Any, returns).of_type, nodes, field)

        def present_value(value: Any, at: _At) -> None:
            if value is None:
                raise _located(TypeError(f"Cannot return null for non-nullable field {field}."), nodes, at)
            inner(value, at)

        return present_value
    if is_list_type(returns):
        item = _answer_check(info, cast(Any, returns).of_type, nodes, field)

        def each_item(value: Any, at: _At) -> None:
            if value is not None:
                if not is_iterable(value):  # graphql-core's own rule: a text, bytes or a mapping is no list
                    raise _located(GraphQLError(f"Expected Iterable, but did not find one for field '{field}'."), nodes, at)
                for index, each in enumerate(cast(Iterable[Any], value)):
                    item(each, (at, index))

        return each_item
    if is_leaf_type(returns):
        coerce = returns.coerce_output_value

        def leaf(value: Any, at: _At) -> None:
            if value is not None:
                try:
                    coerce(value)
                except Exception as exc:  # noqa: BLE001  (whatever a type raises, graphql-core answers as this error)
                    raise _located(exc, nodes, at) from None

        return leaf
    fields: list[tuple[str, str, list[FieldNode], _Check]] = []
    for key, selected in _selected(info, nodes).items():
        name = selected[0].name.value
        if name == "__typename":
            continue
        definition = returns.fields[name]
        declared: Any = definition.extensions[GraphQLCoreConverter.DEFINITION_BACKREF]
        if declared.base_resolver is None:
            check = _answer_check(info, definition.type, selected, f"{returns.name}.{name}")
            fields.append((key, declared.python_name, selected, check))

    def each_field(value: Any, at: _At) -> None:
        if value is None:
            return
        for key, name, selected, check in fields:
            place = (at, key)
            try:
                child = _read_field(value, name)
            except Exception as exc:  # noqa: BLE001  (as above)
                raise _located(exc, selected, place) from None
            check(child, place)

    return each_field


class _Answer:
    """A mutation's answer, built and checked before its action commits: the `render` the resolver gives
    `run_served`, as REST gives its JSON writer. It presents the result (`shown`: sent once the action has
    committed) and checks what the client selected of it (`_answer_check`); a value GraphQL cannot send fails the
    action as a `ResultMismatch` (`refused`), so nothing it wrote is saved, and the resolver answers `error`. It
    returns the action's own result, which is what action middleware sees."""

    __slots__ = ("caller", "error", "info", "output", "refused", "shown")

    def __init__(self, output: _Output, caller: _Caller, info: GraphQLResolveInfo[Any]) -> None:
        self.output = output
        self.caller = caller
        self.info = info
        self.shown: Any = None
        self.error: GraphQLError | None = None
        self.refused: ResultMismatch | None = None

    def __call__(self, result: Any) -> Any:
        info = self.info
        shown = self.output.present(result, self.caller)
        returns = cast(Any, info).return_type
        check = _answer_check(info, returns, info.field_nodes, f"{info.parent_type}.{info.field_name}")
        try:
            check(shown, (None, info.path.key))
        except GraphQLError as error:
            self.error = error
            self.refused = ResultMismatch("GraphQL cannot send a value of the result")  # (never the value)
        if self.refused is not None:
            raise self.refused
        self.shown = shown
        return result


# --- errors ---------------------------------------------------------------------------------------


def _client_error(exc: BastError) -> GraphQLError:
    extensions: dict[str, Any] = {"code": public_code(exc.code)}
    if isinstance(exc, InvalidInput):
        extensions["details"] = error_details(exc)
    wait = retry_after(exc)
    if wait is not None:
        extensions["retryAfter"] = wait
    return GraphQLError(exc.message, extensions=extensions)


def _internal_error() -> GraphQLError:
    return GraphQLError(_INTERNAL_MESSAGE, extensions={"code": public_code("internal_error")})


def _as_graphql_error(exc: Exception, where: str) -> GraphQLError:
    """A resolver's exception as the error the client may see (logging what it may not)."""
    if isinstance(exc, BastError) and (exc.status < 500 or isinstance(exc, Busy)):
        return _client_error(exc)  # Busy: retryable, code "busy", no traceback
    logger.error("Unhandled error in %s", where, exc_info=exc)
    return _internal_error()


def _database_busy(exc: Exception) -> Busy | None:
    """The retryable `Busy` that `exc` stands for, if the session provider says it is one (`translate_error`, as the
    pipeline asks it of an action's error): a statement the database stopped at its context's bound
    (`open_context(statement_timeout=...)`) or a lock wait that timed out. Else None: any other translation (an
    `InvalidInput` for a constraint violation, which a read-only load cannot cause) stays `internal_error`, and so
    does `exc` if the provider fails to translate it. The door never inspects a database exception itself."""
    provider = get_hooks().session
    try:
        translated = None if provider is None else provider.translate_error(exc)
    except Exception as failure:
        # No traceback: it would chain `exc`, whose text holds the statement's bound values.
        logger.error(
            "The session provider could not translate an error in a relation load (%s)", type(failure).__name__
        )
        return None
    return translated if isinstance(translated, Busy) else None


def _copy_error(error: GraphQLError) -> GraphQLError:
    """A fresh error with `error`'s message and extensions: one per key of a batch sharing a cause."""
    return GraphQLError(error.message, extensions=dict(error.extensions or {}))


_CLOSERS: Final = frozenset({TokenKind.BRACE_R, TokenKind.BRACKET_R})
_OPENERS: Final = frozenset({TokenKind.BRACE_L, TokenKind.BRACKET_L})


def _input_holding(node: Node) -> str | None:
    """`Argument '<name>'` or `Variable '$<name>'` (a default value) holding a value node, read from the tokens
    before it: the key of each container the walk leaves, up to the argument list (or the variable definition)."""
    if node.loc is None:
        return None
    token = node.loc.start_token.prev
    depth = 0  # containers closed before the node and not yet reopened
    keyed = False  # the key of the value the walk is in has been read
    name: str | None = None
    while token is not None:
        kind = token.kind
        if kind in _CLOSERS:
            depth += 1
        elif kind in _OPENERS:
            if depth:
                depth -= 1
            else:  # out of a container: the next key at this level is the container's
                keyed = False
        elif depth == 0 and kind == TokenKind.COLON and not keyed:
            keyed = True
            name = None if token.prev is None else token.prev.value
        elif depth == 0 and kind == TokenKind.EQUALS and not keyed:  # a variable's default value
            while token is not None and token.kind != TokenKind.DOLLAR:
                token = token.prev
            following = None if token is None else token.next
            return None if following is None else f"Variable '${following.value}'"
        elif depth == 0 and kind == TokenKind.PAREN_L:
            return None if name is None else f"Argument '{name}'"
        token = token.prev
    return None


_NAME_PATTERN: Final = r"[_A-Za-z][_0-9A-Za-z]*"
_TYPE_PATTERN: Final = r"[\[\]!_0-9A-Za-z]+"
_LOOSE_INVALID: Final = re.compile(
    rf"(?P<where>Variable (?P<q>['\"])\${_NAME_PATTERN}(?P=q)|Argument (?P<a>['\"]){_NAME_PATTERN}(?P=a))\W.*\binvalid\b",
    re.IGNORECASE | re.DOTALL,
)
"""A refusal of a variable's or an argument's value in words `_HAS_INVALID` does not know: answered "not a valid
value", so a graphql-core rewording never lets its text (and the value in it) through."""

_HAS_INVALID: Final = re.compile(
    rf"(?P<where>Variable '\${_NAME_PATTERN}'(?: defined by fragment '{_NAME_PATTERN}')?|Argument '{_NAME_PATTERN}')"
    rf" has invalid (?:default )?value(?: at (?P<path>(?:\.{_NAME_PATTERN}|\[\d+\])+))?: "
)
"""graphql-core's prefix for a variable's (or, at execution, an argument's) value it refused: where the value came, and
the path inside it, which holds only the schema's field names and list indexes (`execution.values`). The rest of the
message is the refusal, read by `_value_rule` and never passed on."""
_PATH_PART: Final = re.compile(rf"\.({_NAME_PATTERN})|\[(\d+)\]")

_BUILTIN_RULES: Final = {
    "Boolean": "a Boolean is true or false",
    "String": "a String is a string",
    "Float": "a Float is a number",
    "ID": "an ID is a string or an integer",
}
"""The rule of each of graphql-core's own scalars but `Int` (`_INT_RULE`), whose refusals begin "<name> cannot
represent" and then repeat the value."""
_BUILTIN_REFUSED: Final = re.compile(r"(Boolean|String|Float|ID) cannot represent ")
_NOT_AN_OBJECT: Final = re.compile(rf"Expected value of type '({_NAME_PATTERN})' to be an object,")
_REQUIRED_FIELD: Final = re.compile(
    rf"Expected value of type '({_NAME_PATTERN})' to include required field '({_NAME_PATTERN})',"
)
_UNKNOWN_FIELD: Final = re.compile(rf"Expected value of type '({_NAME_PATTERN})' not to include unknown field ")
_NOT_NULL: Final = re.compile(rf"Expected value of non-null type '{_TYPE_PATTERN}' not to be None\.")
_NOT_PROVIDED: Final = re.compile(rf"Expected a value of non-null type '{_TYPE_PATTERN}' to be provided\.")
_ONE_OF: Final = re.compile(
    rf"Within OneOf Input Object type '{_NAME_PATTERN}', exactly one field must be specified, and the value for that"
    r" field must be non-null\."
)
_NOT_VALID: Final = re.compile(rf"Expected value of type '({_TYPE_PATTERN})'[,.]")
"""graphql-core's wordings `_value_rule` reads (`utilities.validate_input_value`; a test calling graphql-core pins
each): only a type name, a schema field name, or a whole fixed message is taken from them."""


def _article(name: str) -> str:
    return f"an {name}" if name[:1] in "AEIOU" else f"a {name}"


def _innermost(error: GraphQLError) -> BaseException | None:
    """The first exception under `error`'s chain of `GraphQLError`s, if any."""
    cause: BaseException | None = error.original_error
    while isinstance(cause, GraphQLError):
        cause = cause.original_error
    return cause


def _value_rule(refusal: GraphQLError, key: str | None) -> str | None:
    """The rule a value broke, from graphql-core's refusal of it (the inner error of a variable's, or a literal's own
    error), or None when `refusal` is not about a value. `key` is the unknown field to name, when it may be named
    (`shown_name`). Nothing of graphql-core's text is kept but a type or schema field name: an unrecognised refusal is
    "not a valid value"."""
    message = refusal.message
    if isinstance(cause := _innermost(refusal), ScalarRefused):
        return cause.reason
    if _int_refused(refusal):
        return _INT_RULE
    if (builtin := _BUILTIN_REFUSED.match(message)) is not None:
        return _BUILTIN_RULES[builtin[1]]
    if (found := _NOT_AN_OBJECT.match(message)) is not None:
        return f"{_article(found[1])} is an object"
    if (found := _REQUIRED_FIELD.match(message)) is not None:
        return f"{found[1]} needs the field '{found[2]}'"
    if (found := _UNKNOWN_FIELD.match(message)) is not None:
        return f"{found[1]} has no such field" if key is None else f"{found[1]} has no field '{key}'"
    if _NOT_NULL.match(message) is not None:
        return "must not be null"
    if _NOT_PROVIDED.match(message) is not None:
        return "a value is required"
    if _ONE_OF.fullmatch(message) is not None:
        return message
    if (found := _NOT_VALID.match(message)) is not None:
        return f"not a valid {found[1]}"
    return None


def _unknown_field(refusal: GraphQLError) -> str | None:
    """The input type `refusal` says has no such field, when it is that refusal."""
    found = _UNKNOWN_FIELD.match(refusal.message)
    return None if found is None else found[1]


def _placed(where: str | None, path: "Sequence[str | int]", rule: str) -> str:
    """`<where>[ at <path>]: <rule>`, the path as REST spells it (`items.0.qty`); the rule alone, capitalised, when
    where the value came is not known."""
    if where is None:
        return rule[:1].upper() + rule[1:]
    return f"{where} at {'.'.join(str(part) for part in path)}: {rule}" if path else f"{where}: {rule}"


def _value_message(
    error: GraphQLError, *, unknown_key: "Callable[[str, list[str], str], str | None] | None" = None
) -> str | None:
    """Bast's message for a value the client sent that GraphQL refused, else None: where it came, the input field path
    inside it and the rule it broke, never the value (`_value_rule`). A variable's refusal is graphql-core's
    `_HAS_INVALID` prefix around the inner refusal. A literal's (or a variable default's) is reported by
    `_ValuesOfCorrectType` already; one met here (an unexpected path) is the refusal itself on its value node, its
    argument or variable read from the tokens before it (`_input_holding`). `unknown_key(where, path, type)` gives
    an unknown field's key when it may be named; without it, none is."""
    if error.path is not None:  # a result's, or a resolver's: not a value the client sent
        return None
    if (prefix := _HAS_INVALID.match(error.message)) is not None:
        refusal = error.original_error if isinstance(error.original_error, GraphQLError) else error
        if refusal is error:  # graphql-core always chains the inner refusal: without it nothing is read
            return _placed(prefix["where"], [], "not a valid value")
        path = [name or index for name, index in _PATH_PART.findall(prefix["path"] or "")]  # an index stays digits
        type_name = _unknown_field(refusal)
        key = None if type_name is None or unknown_key is None else unknown_key(prefix["where"], path, type_name)
        return _placed(prefix["where"], path, _value_rule(refusal, key) or "not a valid value")
    if (loose := _LOOSE_INVALID.match(error.message)) is not None:  # graphql-core reworded its prefix: fail closed
        return _placed(loose["where"].replace("\"", "'"), [], "not a valid value")
    rule_key: str | None = None
    node = error.nodes[0] if error.nodes else None
    if isinstance(node, ObjectFieldNode) and _unknown_field(error) is not None:
        rule_key = node.name.value if shown_name(node.name.value) else None
    rule = _value_rule(error, rule_key)
    if rule is None:
        return None
    if isinstance(node, VariableDefinitionNode):
        return _placed(f"Variable '${node.variable.name.value}'", [], rule)
    return _placed(None if node is None else _input_holding(node), [], rule)


def _unknown_key(
    schema: Any, variables: object, name: str, path: "Sequence[str]", type_name: str, index: int
) -> str | None:
    """The `index`-th key of the object at `path` in variable `name` that input type `type_name` has no field for (in
    the order graphql-core refuses them), when it may be named (`shown_name`), else None. A part of `path` that is
    digits is a list index (a GraphQL name never starts with one)."""
    here: object = cast("dict[object, object]", variables).get(name) if isinstance(variables, dict) else None
    for part in path:
        if isinstance(here, dict) and not part.isdigit():
            here = cast("dict[object, object]", here).get(part)
        elif isinstance(here, list) and part.isdigit():
            here = next((item for at, item in enumerate(cast("list[object]", here)) if str(at) == part), None)
        else:
            return None
    target = schema.get_type(type_name)
    if not isinstance(here, dict) or not isinstance(target, GraphQLInputObjectType):
        return None
    unknown = [key for key in cast("dict[object, object]", here) if key not in target.fields]
    key = unknown[index] if index < len(unknown) else None
    return key if isinstance(key, str) and shown_name(key) else None


class _ValuesOfCorrectType(ValuesOfCorrectTypeRule):
    """graphql-core's rule for a literal's (or a variable default's) type, in its place (`_ValueLiterals`): each
    refusal is reported with Bast's message (where, the path inside the value, the rule; `_value_rule`), marked
    `bad_request`, never graphql-core's text, which repeats the literal. graphql-core hands this rule the path inside
    the value; a copy of an object or list literal it refuses has no location, so the value node is reported."""

    _where: str | None = None

    def enter_argument(self, node: ArgumentNode, *_args: Any) -> None:
        self._where = f"Argument '{node.name.value}'"

    def leave_argument(self, *_args: Any) -> None:
        self._where = None

    def enter_variable_definition(self, node: VariableDefinitionNode, *_args: Any) -> None:
        self._where = f"Variable '${node.variable.name.value}'"

    def leave_variable_definition(self, *_args: Any) -> None:
        self._where = None

    def is_valid_value_node(self, node: ValueNode, input_type: Any) -> VisitorAction:  # graphql-core's GraphQLInputType
        if input_type:
            where = self._where

            def on_error(error: GraphQLError, path: list[str | int]) -> None:
                target = error.nodes[0] if error.nodes else None
                key = None
                if isinstance(target, ObjectFieldNode) and _unknown_field(error) is not None:
                    key = target.name.value if shown_name(target.name.value) else None
                rule = _value_rule(error, key) or "not a valid value"
                nodes = error.nodes if target is not None and target.loc is not None else [node]
                self.report_error(
                    GraphQLError(_placed(where, path, rule), nodes, extensions={"code": public_code("bad_request")})
                )

            validate_input_literal(node, input_type, on_error, None, None, self.context.hide_suggestions)
        return SKIP


class _ValueLiterals(SchemaExtension):
    """Puts `_ValuesOfCorrectType` in place of graphql-core's `ValuesOfCorrectTypeRule` in the rules the request is
    validated with (`bast._graphql_shape.ShapeLimiter` runs them)."""

    def on_operation(self) -> Iterator[None]:
        context = self.execution_context
        context.validation_rules = tuple(
            _ValuesOfCorrectType if rule is ValuesOfCorrectTypeRule else rule for rule in context.validation_rules
        )
        yield


_SYNTAX_ERROR: Final = "Syntax Error: "
_QUOTED: Final = re.compile(r"""['"]|U\+[0-9A-Fa-f]""")
_DANGLING: Final = re.compile(r"(?:[\s:,(]|\bbut got|\bfound)+$")
_PUNCTUATOR: Final = re.compile(r"'(?:\.\.\.|[!$&():=@\[\]{|}])'")
"""A quoted punctuator graphql-core names (`Expected ':'`): the document's syntax, never a value, so kept."""

_NAMES_A_PUNCTUATOR: Final = re.compile(r"(?:\bExpected|\bUnexpected|\bfound) $")
"""What graphql-core writes just before a punctuator it quotes. A quote after a token kind (`found String '...'`) is
a value, even one that starts like a punctuator, and is cut."""


def _syntax_message(message: str) -> str:
    """graphql-core's syntax error up to the first quote or code point it prints (a string, a number, an escape or a
    character of the document; a quoted punctuator is kept), so none of the document's values is repeated: `Syntax Error: Expected Name, found
    String.` The location still says where."""
    at = 0
    while (
        (cut := _QUOTED.search(message, at)) is not None
        and _NAMES_A_PUNCTUATOR.search(message, 0, cut.start()) is not None
        and (punctuator := _PUNCTUATOR.match(message, cut.start())) is not None
    ):
        at = punctuator.end()
    if cut is None:
        return message
    kept = _DANGLING.sub("", message[: cut.start()]).removesuffix(".")
    return f"{kept}."


def _format_error(error: GraphQLError) -> dict[str, Any]:
    formatted = dict(error.formatted)
    code = (error.extensions or {}).get("code")
    if code is not None:
        return formatted
    refused = _value_message(error)
    if refused is not None:
        formatted["message"] = refused
        formatted["extensions"] = {"code": public_code("bad_request")}
        return formatted
    if error.path is None:
        # The request itself is wrong (syntax, validation, variables): GraphQL's message is about
        # the query, never about the server.
        if error.message.startswith(_SYNTAX_ERROR):
            formatted["message"] = _syntax_message(error.message)
        formatted["extensions"] = {"code": public_code("bad_request")}
        return formatted
    formatted["message"] = _INTERNAL_MESSAGE
    formatted["extensions"] = {"code": public_code("internal_error")}
    return formatted


class _RequestTooLarge(BastError):
    """The request asks for more work than one GraphQL request may do."""

    code = "bad_request"
    status = 400
    default_message = "This request loads too many relations"


_OPERATION_NAME_REQUIRED: Final = "This document has more than one operation: `operationName` must name the one to run"


class _OperationNameRequired(CannotGetOperationTypeError):
    """A document of more than one operation sent without `operationName`. Raised as Strawberry's own "which
    operation?" error, which both doors already answer `bad_request` before anything runs: 400 on HTTP
    (`GraphQLApp.execute_single`), `error` on the WebSocket (Strawberry's stream, `bast.realtime.graphql_ws`)."""

    def __init__(self) -> None:
        super().__init__(None)

    def as_http_error_reason(self) -> str:
        return _OPERATION_NAME_REQUIRED


class _OneOperation(SchemaExtension):
    """Refuses a document of more than one operation sent without `operationName` (`_OperationNameRequired`),
    from the document the request's one parse made and before Strawberry picks the operation: it would run the
    first (`ExecutionContext.operation_name`), where GraphQL over HTTP asks for a request error. So nothing is
    validated, no policy is checked and no action runs. A document of one operation needs no name."""

    def on_parse(self) -> Iterator[None]:
        yield
        context = self.execution_context
        document = context.graphql_document
        # The name the client gave: `operation_name` itself falls back to the first operation's.
        if document is None or context._provided_operation_name is not None:  # pyright: ignore[reportPrivateUsage]
            return
        operations = (node for node in document.definitions if isinstance(node, OperationDefinitionNode))
        if next(operations, None) is not None and next(operations, None) is not None:
            raise _OperationNameRequired


def _root_field_limit(max_root_fields: int) -> type[ValidationRule]:
    """A validation rule refusing operations with more than `max_root_fields` root fields.

    Every root selection counts, aliases included (`a: ping b: ping` is two), and fragments at the
    root are expanded, so the limit cannot be dodged. Runs before execution: nothing is resolved.
    """

    class RootFieldLimit(ValidationRule):
        def enter_operation_definition(self, node: OperationDefinitionNode, *_args: Any) -> None:
            count = self._count(node.selection_set, set())
            if count > max_root_fields:
                self.report_error(
                    GraphQLError(
                        f"This operation selects {count} root fields; at most {max_root_fields} are allowed",
                        node,
                    )
                )

        def _count(self, selection_set: SelectionSetNode, seen: set[str]) -> int:
            total = 0
            for selection in selection_set.selections:
                if isinstance(selection, FieldNode):
                    total += 1
                elif isinstance(selection, InlineFragmentNode):
                    total += self._count(selection.selection_set, seen)
                elif isinstance(selection, FragmentSpreadNode) and selection.name.value not in seen:
                    seen.add(selection.name.value)  # a cycle is reported by GraphQL's own rules
                    fragment = self.context.get_fragment(selection.name.value)
                    if fragment is not None:
                        total += self._count(fragment.selection_set, seen)
            return total

    return RootFieldLimit


def _unfit_scalar(error: GraphQLError) -> str | None:
    """The type a field's result does not fit (`Int`, `BigInt` or an enum), if that is what `error` is, else None."""
    if error.path is None:
        return None
    if isinstance(error.original_error, ScalarUnfit):
        return error.original_error.scalar
    return "Int" if _int_refused(error) else None


class _Schema(strawberry.Schema):
    def process_errors(self, errors: list[GraphQLError], execution_context: ExecutionContext | None = None) -> None:
        """Log only errors that escaped every resolver (the resolvers log their own). A result a scalar cannot
        represent (`_unfit_scalar`) becomes an internal error naming the field's schema coordinate, logged as a
        warning with the coordinate only: once per coordinate for the whole result, with how many values failed.
        The coordinates of every such error are found in one walk of the document (`_coordinates`), so a
        response of many refused values costs the same for each (this runs for each subscription event too)."""
        unfit = [(error, scalar) for error in errors if (scalar := _unfit_scalar(error)) is not None]
        if unfit:
            coordinates = self._coordinates([error for error, _ in unfit], execution_context)
            counts: dict[tuple[str, str], int] = {}
            code = public_code("internal_error")
            for error, scalar in unfit:
                target = error.nodes[0] if error.nodes else None
                where = coordinates.get(id(target), "this field")
                error.message = f"The value of {where} does not fit {scalar}"
                error.extensions = {"code": code}  # `_internal_error`'s, without a `GraphQLError` made for each
                counts[where, scalar] = counts.get((where, scalar), 0) + 1
            for (where, scalar), count in counts.items():
                if count == 1:
                    logger.warning("The value of %s does not fit %s", where, scalar)
                else:
                    logger.warning("The value of %s does not fit %s (%d values)", where, scalar, count)
        self._value_errors(errors, execution_context)
        named = {id(error) for error, _ in unfit}
        for error in errors:
            original = error.original_error
            if id(error) in named or error.path is None or original is None or isinstance(original, GraphQLError):
                continue
            logger.error("Unhandled error at %s", ".".join(str(key) for key in error.path), exc_info=original)

    def _value_errors(self, errors: list[GraphQLError], execution_context: ExecutionContext | None) -> None:
        """Give each refusal of a value the client sent Bast's message (`_value_message`), before the errors are
        answered on any door: where it came, the path inside it, the rule, and an unknown field's key only when the
        raw variables show it and it may be named (`shown_name`). Marked `bad_request`, so `_format_error` passes them
        on as they are."""
        requested = [error for error in errors if error.path is None and not (error.extensions or {}).get("code")]
        if not requested:
            return
        raw: object = None if execution_context is None else execution_context.variables
        seen: dict[tuple[str, tuple[str, ...], str], int] = {}

        def unknown_key(where: str, path: list[str], type_name: str) -> str | None:
            if not where.startswith("Variable '$") or " defined by fragment " in where:
                return None
            at = (where, tuple(path), type_name)
            index = seen.get(at, 0)
            seen[at] = index + 1
            return _unknown_key(self._schema, raw, where[len("Variable '$") : -1], path, type_name, index)

        code = public_code("bad_request")
        for error in requested:
            message = _value_message(error, unknown_key=unknown_key)
            if message is not None:
                error.message = message
                error.extensions = {"code": code}

    def _coordinates(self, errors: list[GraphQLError], execution_context: ExecutionContext | None) -> dict[int, str]:
        """`Type.field` of the field node each of `errors` is on, by the node's id: one walk of the document with
        the schema's types, however many errors there are."""
        document = None if execution_context is None else execution_context.graphql_document
        targets = {id(node) for error in errors for node in (error.nodes or ())[:1] if isinstance(node, FieldNode)}
        if document is None or not targets:
            return {}
        info = TypeInfo(self._schema)
        finder = _FieldCoordinates(info, targets)
        visit(document, TypeInfoVisitor(info, finder))
        return finder.found


class _FieldCoordinates(Visitor):
    """Finds the schema coordinate (`Type.field`) of some field nodes of a document, by the nodes' ids."""

    def __init__(self, info: TypeInfo, targets: set[int]) -> None:
        super().__init__()
        self.info = info
        self.targets = targets
        self.found: dict[int, str] = {}

    def enter_field(self, node: FieldNode, *_args: Any) -> object:
        if id(node) in self.targets:
            parent = self.info.get_parent_type()
            if parent is not None:
                self.found[id(node)] = f"{parent.name}.{node.name.value}"
            if len(self.found) == len(self.targets):
                return BREAK
        return None


def _root_key(path: Any) -> str:
    """The response key (alias or name) of the root field a resolver's `info.path` is under."""
    while path.prev is not None:
        path = path.prev
    return str(path.key)


# --- the request ----------------------------------------------------------------------------------


class _LoadContext:
    """What relation fields need of whatever runs them: a request (`_RequestContext`) or one subscription
    (`bast._graphql_subscriptions.SubscriptionContext`). Relation resolvers use only these members, so the
    same generated object types serve queries, mutations and subscription events."""

    multipart: bool = False
    """A multipart request (uploads on): its arguments may hold files (`_upload_input`)."""
    via: Via = "graphql"
    """The door relation loads open their context as: "graphql" for a request, "websocket" for a subscription
    (whose events arrive through, and are re-read as, the WebSocket door)."""
    unit: str = "request"
    """What the relation-load limit counts per, in its refusal: "request", or "event" for a subscription."""
    statement_timeout: float | None = None
    """Seconds the database may take over any one statement of a relation load (`open_context(statement_timeout=
    ...)`): None for a request, `Realtime.statement_timeout` for a subscription, whose loads are shared by its
    receiver group and shielded, so its event bound cannot stop them."""

    def __init__(self, slots: asyncio.Semaphore, max_relation_loads: int) -> None:
        self.slots = slots
        """A turn to use the database: each root field's work and each relation batch takes one. Order:
        `nested_lock`, then a slot, then anything else the owner locks; nothing waits for `nested_lock` while
        holding a slot, so turns never wait on each other in a cycle."""
        self.nested_lock = asyncio.Lock()
        """Relation fields load one batch at a time (each batch also takes a slot)."""
        self.relation_loads = 0
        """Relation fields resolved so far, counted by `count_relation_load` (a subscription resets it before
        each event, so the limit is per event)."""
        self._max_relation_loads = max_relation_loads
        self._relation_loaders: dict[tuple[str, type[Model], str], DataLoader[_Row, Any]] = {}

    def relation_loader(
        self, key: "tuple[str, type[Model], str]", factory: Callable[[], DataLoader[_Row, Any]]
    ) -> DataLoader[_Row, Any]:
        """The loader for `key` (root field response key, owning model, relation name), made by
        `factory` on first use. Keying by root field decides what batches together (and so under
        which caller); what prevents stale reads is that loaders keep no cache (`cache=False`), so
        every load reads the database at the time it runs."""
        loader = self._relation_loaders.get(key)
        if loader is None:
            loader = self._relation_loaders[key] = factory()
        return loader

    def count_relation_load(self) -> None:
        """Count one relation load; past `Settings.graphql_max_relation_loads` the load is refused."""
        self.relation_loads += 1
        limit = self._max_relation_loads
        if self.relation_loads > limit:
            raise _RequestTooLarge(f"This {self.unit} loads more than {limit} relations; ask for fewer records or levels")


class _RequestContext(_LoadContext):
    """Per-request state: the caller, resolved at most once per request for each kind of field.

    The caller depends on the field's action only through whether it is "public" (a public action
    resolves without the organization header and runs in no organization, ruling R14) and, for an action
    taking its organization from an argument (`ActionSpec.organization_argument`), on that argument, so it
    is cached by those: a request mixing public and other fields resolves at most twice, plus once for each
    organization its arguments name, and no field reuses a caller resolved for another kind.

    Its `slots` are the request's own, `Settings.graphql_max_connections` of them: a request holds at most
    that many connections at once, however many root fields run concurrently (`_resolve_lock` is taken
    after a slot).
    """

    def __init__(self, request: Request, settings: Settings) -> None:
        super().__init__(asyncio.Semaphore(settings.graphql_max_connections), settings.graphql_max_relation_loads)
        self.request = request
        self.multipart = _is_multipart(request)
        self._settings = settings
        self._resolved: dict[tuple[bool, str | None, int | None], Caller | BastError] = {}
        self._resolve_lock = asyncio.Lock()

    async def caller(self, spec: ActionSpec, raw: Mapping[str, Any]) -> Caller:
        """The caller of the root field of `spec` whose input is `raw`, as the pipeline is given it (with the
        app's credential id, `Caller.credential_id`, which `_Caller`, a grouping key, leaves out)."""
        headers = self.request.headers
        # Everything of the spec and the input that resolving the caller reads: whether the action is public,
        # and for one taking its organization from an argument, that argument's name (its refusal names it)
        # and value (None: missing or invalid).
        argument = spec.organization_argument
        key = (is_public(spec), argument, None if argument is None else argument_organization(spec, raw))
        async with self._resolve_lock:
            if key not in self._resolved:
                try:
                    self._resolved[key] = await resolve_caller(spec, headers, self._settings, raw_input=raw)
                except BastError as exc:
                    self._resolved[key] = exc
            outcome = self._resolved[key]
        if isinstance(outcome, BastError):
            # Each refused root field is its own attempt, so each is audited (mutations only).
            await audit_refused_caller(spec, headers, self._settings, outcome, "graphql", raw_input=raw,
                client=self.request.client.host if self.request.client else None,
            )
            raise outcome
        return Caller(outcome.actor, outcome.organization_id, credential_id=outcome.credential_id)


_OVER_HTTP: Final = "Subscriptions are served over WebSocket at /graphql."


def _over_http() -> ExecutionResult:
    """The answer to a subscription sent over HTTP: the error shape of any other bad request."""
    error = GraphQLError(_OVER_HTTP, extensions={"code": public_code("bad_request")})
    return ExecutionResult(data=None, errors=[error])


def _unparsed(message: str) -> ExecutionResult:
    """The answer to a document refused before it is parsed: over `GRAPHQL_MAX_DOCUMENT_BYTES` or
    `GRAPHQL_MAX_DOCUMENT_LINES`."""
    return ExecutionResult(data=None, errors=[GraphQLError(message, extensions={"code": public_code("bad_request")})])


_BAD_MAP: Final = "The multipart request's map must give each file at most one path, under `variables.`"
_NOT_A_FILE: Final = "The multipart request's map names a part that is not a file"


def _is_multipart(request: Request) -> bool:
    return media_type(request.headers.get("content-type", "")).startswith("multipart/")


def subscription_fields(schema: strawberry.Schema) -> list[str]:
    """The names of `schema`'s `Subscription` fields, sorted (none without a `Subscription` type)."""
    from graphql import build_schema as parse_sdl

    root = parse_sdl(schema.as_str()).subscription_type  # graphql-core's public view of the printed schema
    return sorted(root.fields) if root is not None else []


def uploads_served(specs: Iterable[ActionSpec], features: Iterable[str]) -> bool:
    """Whether GraphQL takes multipart requests (the GraphQL multipart request spec): with the
    `storage` feature on and at least one served action taking an `Upload`."""
    return "storage" in features and any(spec.upload_params for spec in served(specs))


_PERSIST_HEADERS: Final = re.compile(r"shouldPersistHeaders\s*:\s*\w+")
_HEAD_END: Final = "</head>"
_STORAGE_SCRIPT: Final = """    <script>
      // Bast: GraphiQL writes the headers of each query (where the credential goes) to localStorage with its
      // history, favourites and tabs, whatever shouldPersistHeaders says. This storage drops them before
      // anything is written, and cleans what an earlier page saved (snapshots before 2.0.0a1 kept them). It is made
      // once, here, before GraphiQL reads anything (a value in GraphiQL's props would be made on every render).
      function bastStorageWithoutHeaders() {
        // The keys that hold headers inside them, and what each header value becomes there.
        const withHeaders = { "graphiql:queries": undefined, "graphiql:favorites": undefined, "graphiql:tabState": null };
        let storage;
        try {
          storage = window.localStorage;
        } catch (error) {
          return undefined;
        }
        // What to write for `key`, or null to write nothing (and remove what is there).
        function withoutHeaders(key, value) {
          if (key === "graphiql:headers") return null;
          if (!Object.prototype.hasOwnProperty.call(withHeaders, key)) return value;
          let saved;
          try {
            saved = JSON.parse(value);
          } catch (error) {
            return null;
          }
          return JSON.stringify(saved, (name, item) => (name === "headers" ? withHeaders[key] : item));
        }
        function setItem(key, value) {
          const kept = withoutHeaders(String(key), String(value));
          if (kept === null) storage.removeItem(key);
          else storage.setItem(key, kept);
        }
        // A key it cannot clean is removed; whatever fails here, GraphiQL still gets this storage, never its own.
        for (const key of ["graphiql:headers", ...Object.keys(withHeaders)]) {
          try {
            const saved = storage.getItem(key);
            if (saved !== null) setItem(key, saved);
          } catch (error) {
            try {
              storage.removeItem(key);
            } catch (removeError) {
              // Nothing more can be done with this key; later writes still go through setItem.
            }
          }
        }
        // As GraphiQL's own wrapper: "Clear data", the count and the index reach only GraphiQL's keys.
        const graphiqlKeys = () => Object.keys(storage).filter((key) => key.startsWith("graphiql:"));
        function clear() {
          for (const key of graphiqlKeys()) storage.removeItem(key);
        }
        return new Proxy(storage, {
          get(target, name) {
            if (name === "setItem") return setItem;
            if (name === "clear") return clear;
            if (name === "length") return graphiqlKeys().length;
            if (name === "key") return (index) => graphiqlKeys()[index] ?? null;
            const found = Reflect.get(target, name);
            return typeof found === "function" ? found.bind(target) : found;
          },
        });
      }
      const bastStorage = bastStorageWithoutHeaders();
    </script>
"""


def _headers_not_kept(page: str) -> str:
    """Strawberry's GraphiQL page, with nothing from its headers editor (where the credential goes) written to
    the browser's `localStorage`: `shouldPersistHeaders: false` (GraphiQL's own default, which also hides its
    toggle; Strawberry's template says `true`), and a `storage` that drops the headers GraphiQL writes with each
    query in its history and favourites, which `shouldPersistHeaders` does not cover, and removes the headers an
    earlier page saved (`_STORAGE_SCRIPT`). Its "Clear data" and count reach GraphiQL's keys only.

    Raises `ConfigurationError` when the template no longer has the GraphiQL props or the `</head>` this
    changes (a Strawberry upgrade), rather than serve a page that keeps the credential."""
    if len(_PERSIST_HEADERS.findall(page)) != 1 or page.count(_HEAD_END) != 1:
        raise ConfigurationError(
            "Strawberry's GraphiQL page changed: Bast cannot keep the headers editor out of localStorage. "
            "Set GRAPHQL_IDE=false, or use a strawberry-graphql version Bast supports."
        )
    page = _PERSIST_HEADERS.sub("shouldPersistHeaders: false,\n          storage: bastStorage", page)
    return page.replace(_HEAD_END, _STORAGE_SCRIPT + "  " + _HEAD_END)


class GraphQLApp(GraphQL[_RequestContext, None]):
    """Strawberry's ASGI view with Bast's transport rules and error format.

    `uploads` (see `uploads_served`: the `storage` feature and an action taking an `Upload`) turns
    on multipart requests; the `Upload` scalar itself is in the schema whenever an action takes an
    `Upload`, storage or not. Multipart requests: each is capped at
    `REQUEST_UPLOAD_MAX_BYTES` (on its `Content-Length`, then counted as it is received) before
    Strawberry reads it, and its files are closed when the request ends, whatever the outcome."""

    def __init__(self, schema: strawberry.Schema, settings: Settings, *, uploads: bool = False) -> None:
        super().__init__(
            schema,
            graphql_ide="graphiql" if settings.graphql_ide_enabled else None,
            allow_queries_via_get=False,
            multipart_uploads_enabled=uploads,
        )
        self._settings = settings
        # Built once, so a template Bast cannot change fails the app's construction, not the first page view.
        self._ide_html = _headers_not_kept(super().graphql_ide_html) if settings.graphql_ide_enabled else ""

    @property
    @override
    def graphql_ide_html(self) -> str:
        """The GraphiQL page, keeping nothing from its headers editor in `localStorage` (`_headers_not_kept`)."""
        return self._ide_html

    async def get_context(self, request: Any, response: Any) -> _RequestContext:
        return _RequestContext(cast(Request, request), self._settings)

    async def execute_operation(  # noqa: PLR0917
        self,
        request: Any,
        request_adapter: AsyncHTTPRequestAdapter,
        request_data: GraphQLRequestData | list[GraphQLRequestData],
        context: _RequestContext,
        root_value: None,
        sub_response: Any,
    ) -> Any:
        """Strawberry's, except that one operation always runs as `execute_single`, whatever the `Accept`:
        Strawberry would stream a subscription over `multipart/mixed` or `text/event-stream`, and subscriptions
        are served over WebSocket only. (A batch, which Bast does not turn on, is Strawberry's.)"""
        if isinstance(request_data, list):
            return await super().execute_operation(
                request, request_adapter, request_data, context, root_value, sub_response
            )
        return await self.execute_single(request, request_adapter, sub_response, context, root_value, request_data)

    async def execute_single(  # noqa: PLR0917
        self,
        request: Any,
        request_adapter: AsyncHTTPRequestAdapter,
        sub_response: Any,
        context: _RequestContext,
        root_value: None,
        request_data: GraphQLRequestData,
    ) -> ExecutionResult:
        """Strawberry's, except that a document over `GRAPHQL_MAX_DOCUMENT_BYTES` or `GRAPHQL_MAX_DOCUMENT_LINES`
        is answered `bad_request` before the schema is given it, so nothing parses it (`_unparsed`), and that a
        subscription is not an allowed operation: Strawberry finds the operation's type from its one parse, before
        validation, and it is answered `bad_request` (`_over_http`). The document is parsed once, by Strawberry, with the token cap (`bast._graphql_shape`)."""
        query = request_data.query
        cap = self._settings.graphql_max_document_bytes
        if isinstance(query, str):  # pyright: ignore[reportUnnecessaryIsInstance]  # Strawberry refuses other types
            if len(query.encode(errors="surrogatepass")) > cap:  # a lone surrogate is the parser's to refuse
                return _unparsed(f"A GraphQL document may be at most {cap} bytes")
            error = lines_error(query, self._settings.graphql_max_document_lines)
            if error is not None:
                return _unparsed(error)
        allowed = OperationType.from_http(request_adapter.method) - {OperationType.SUBSCRIPTION}
        if not self.allow_queries_via_get and request_adapter.method == "GET":
            allowed -= {OperationType.QUERY}
        try:
            return await self.schema.execute(
                query,
                root_value=root_value,
                variable_values=request_data.variables,
                context_value=context,
                operation_name=request_data.operation_name,
                allowed_operation_types=allowed,
                operation_extensions=request_data.extensions,
            )
        except CannotGetOperationTypeError as exc:
            raise StrawberryHTTPException(400, exc.as_http_error_reason()) from exc
        except InvalidOperationTypeError as exc:
            if exc.operation_type == OperationType.SUBSCRIPTION:
                return _over_http()
            raise StrawberryHTTPException(400, exc.as_http_error_reason(request_adapter.method)) from exc
        except MissingQueryError as exc:
            raise StrawberryHTTPException(400, "No GraphQL query found in the request") from exc

    def decode_json(self, data: str | bytes) -> object:
        """Strawberry's (the standard library's `json`), except that JSON nested past `REQUEST_MAX_JSON_DEPTH`
        is refused (400 `bad_request`) before it is decoded: `json` would recurse on it, and past some thousand
        levels raise `RecursionError` (a 500). Every JSON the HTTP door reads comes here: a JSON body, and a
        multipart request's `operations` and `map`. Bytes are decoded as strict UTF-8 first (RFC 8259), and
        measured as text: `json` would also take UTF-16 and UTF-32, whose bytes the depth scan does not read."""
        max_depth = self._settings.request_max_json_depth
        if isinstance(data, bytes):
            text = _utf8(data)
            if text is None:  # refused outside the `except`, so the error has no __context__ (the body)
                raise StrawberryHTTPException(400, _NOT_JSON)
            data = text
        if too_deep(data, max_depth):
            raise StrawberryHTTPException(400, too_deep_message(max_depth))
        return super().decode_json(data)

    async def process_result(self, request: Request, result: ExecutionResult) -> GraphQLHTTPResponse:
        response: GraphQLHTTPResponse = {"data": result.data}
        if result.errors:
            response["errors"] = [_format_error(error) for error in result.errors]
            waits = [
                wait for error in result.errors if isinstance(wait := (error.extensions or {}).get("retryAfter"), int)
            ]
            if waits:
                request.state.retry_after = max(waits)  # `__call__` turns it into the `Retry-After` header
        return response

    async def parse_multipart(self, request: AsyncHTTPRequestAdapter) -> dict[str, str]:
        """Strawberry's parse, refusing (400) a `map` that is not an object of files to one path
        each under `variables.` (so a file never lands in `query` or `operationName`, whose errors
        would echo it), and a `map` that does not fit the `operations`, rather than failing the
        request (500). One variable can still be the argument of several fields: each gets its own
        `Upload` over the one spool, and they share the spool's lock (`_parse_upload`)."""
        try:
            form = await request.get_form_data()  # parsed once: Starlette keeps the form for the parse below
        except ValueError:
            raise StrawberryHTTPException(400, "Unable to parse the multipart body") from None
        raw_map = form.form.get("map", "{}")
        try:
            files_map: object = self.parse_json(raw_map) if isinstance(raw_map, str | bytes) else raw_map
        except StrawberryHTTPException:
            raise StrawberryHTTPException(400, _BAD_MAP) from None
        if not isinstance(files_map, dict) or not all(
            isinstance(paths, list)
            and len(cast(list[object], paths)) <= 1
            and all(isinstance(path, str) and path.startswith("variables.") for path in cast(list[object], paths))
            for paths in cast(dict[object, object], files_map).values()
        ):
            raise StrawberryHTTPException(400, _BAD_MAP)
        if any(isinstance(form.form.get(key), str) for key in cast(dict[str, object], files_map)):
            # A text part (one named only by `filename*`, which the parser ignores, say): its
            # bytes would be taken as a reference.
            raise StrawberryHTTPException(400, _NOT_A_FILE)
        try:
            data = await super().parse_multipart(request)
        except (LookupError, TypeError, AttributeError, ValueError):
            raise StrawberryHTTPException(400, "The multipart request's map does not fit its operations") from None
        if not isinstance(cast(object, data), dict | list):
            raise StrawberryHTTPException(400, "The multipart request's operations are not a JSON object")
        return data

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # no subscriptions: nothing is served over websockets
            return
        from bast.rest import error_body, error_response, json_response

        response: Response
        request = Request(scope, receive)
        multipart = self.multipart_uploads_enabled and _is_multipart(request)
        try:
            if multipart:
                # The app's body cap (`bast.body_limit`): REQUEST_UPLOAD_MAX_BYTES for this request, on its
                # Content-Length before a byte is read, then counted as it arrives. Anything else keeps
                # REQUEST_MAX_BYTES.
                allow_body(scope, self._settings.request_upload_max_bytes)
            response = await self.run(request)
            wait = getattr(request.state, "retry_after", None)
            if wait is not None:
                response.headers["Retry-After"] = str(wait)
        except StrawberryHTTPException as exc:
            code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "bad_request")
            response = json_response(error_body(code, exc.reason), exc.status_code)
        except TooLarge as exc:
            response = error_response(exc)
        except StarletteHTTPException:  # Starlette's form parser refused the multipart body
            if not multipart:
                raise
            response = json_response(error_body("bad_request", NOT_MULTIPART), 400)
        except ClientDisconnect:
            if not multipart:
                raise
            # The client left while sending its body: nobody reads the answer, and it is no error.
            logger.debug("GraphQL: the client disconnected before its multipart body was complete")
            response = json_response(error_body("bad_request", INCOMPLETE_BODY), 400)
        finally:
            if multipart:
                await request.close()  # every file of the form: nothing spooled outlives the request
        await response(scope, receive, send)


_NOT_JSON: Final = "Unable to parse request body as JSON"
"""Strawberry's own answer to a body it cannot decode."""


def _utf8(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# --- building the schema --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Arg:
    param: str  # the resolver's Python parameter
    field: str  # the action input field
    graphql_name: str
    annotation: Any
    optional: bool


def _check_name(name: str, what: str) -> str:
    if not _NAME_RE.fullmatch(name) or name.startswith("__"):
        raise ConfigurationError(f"GraphQL: {what} {name!r} is not a valid GraphQL name")
    return name


@dataclass(frozen=True)
class RootField:
    """Where an action sits in the GraphQL schema: its root type, field name and argument names."""

    root: Literal["query", "mutation"]
    name: str
    arguments: dict[str, str]
    """Input field name to GraphQL argument name, in input order."""


def root_field(spec: ActionSpec) -> RootField:
    """The root field serving `spec`: the one rule the schema builder and the test client share."""
    if spec.crud_op == "list" and spec.resource is not None:
        name = camel(spec.resource.__bast__.plural)
    elif spec.crud_op == "get" and spec.resource is not None:
        name = camel(snake_case(spec.resource.__name__))
    else:
        name = spec.graphql_name or camel(spec.name)
    name = _check_name(name, f"field name of action {spec.name}")
    first = next(iter(spec.record_params), None)
    id_field = f"{first}_id" if first is not None and spec.crud_op in ("get", "update", "delete") else None
    arguments: dict[str, str] = {}
    seen: dict[str, str] = {}
    for field in spec.input_model.model_fields:
        graphql_name = _check_name("id" if field == id_field else camel(field), f"argument of {spec.name}")
        if graphql_name in seen:
            raise ConfigurationError(
                f"GraphQL argument name clash on {spec.name}: {graphql_name} ({field} and {seen[graphql_name]})"
            )
        seen[graphql_name] = field
        arguments[field] = graphql_name
    return RootField("mutation" if spec.mutates else "query", name, arguments)


def _strongly_connected_components(nodes: list[type], successors: Mapping[type, list[type]]) -> list[list[type]]:
    """Tarjan's algorithm, iterative: the strongly connected components of a graph, visiting
    `nodes` and each node's `successors` in the order given (so the result never depends on hashing)."""
    index: dict[type, int] = {}
    low: dict[type, int] = {}
    stack: list[type] = []
    on_stack: set[type] = set()
    components: list[list[type]] = []
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[type, Iterator[type]]] = [(root, iter(successors[root]))]
        while work:
            node, pending = work[-1]
            target = next(pending, None)
            if target is not None:
                if target not in index:
                    index[target] = low[target] = len(index)
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(successors[target])))
                elif target in on_stack:
                    low[node] = min(low[node], index[target])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component: list[type] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member is node:
                        break
                components.append(component)
    return components


def _page_fields(cls: Any, item: Any, numbered: bool) -> None:
    """Give the page type `cls` its fields, for Strawberry to read: `items` of `item`, and an offset page's (`numbered`)
    or a cursor page's."""
    if numbered:
        cls.__annotations__ = {"items": list[item], "total_count": int, "page": int, "page_size": int, "has_next_page": bool}
        cls.total_count = strawberry.field(name="totalCount")
        cls.page_size = strawberry.field(name="pageSize")
        cls.has_next_page = strawberry.field(name="hasNextPage")
    else:
        cls.__annotations__ = {"items": list[item], "next_cursor": Optional[str]}  # noqa: UP045
        cls.next_cursor = strawberry.field(name="nextCursor")


class _Builder:
    def __init__(self, specs: tuple[ActionSpec, ...], warn_int: bool = True) -> None:
        self.specs = specs
        self.warn_int = warn_int  # the app serves the GraphQL door, so a plain `int` field is worth a warning
        self.get_specs: dict[type["Model"], ActionSpec] = {}
        self.list_specs: dict[type["Model"], ActionSpec] = {}
        for spec in specs:
            if spec.resource is not None and spec.crud_op == "get":
                self.get_specs[spec.resource] = spec
            elif spec.resource is not None and spec.crud_op == "list":
                self.list_specs[spec.resource] = spec
        self.object_classes: dict[type["Model"], type] = {}
        self.page_classes: dict[type["Model"], type] = {}
        self.offset_page_classes: dict[type["Model"], type] = {}
        self.typed_page_classes: dict[tuple[type, type], type] = {}
        """(`Page` or `OffsetPage`, the class of its rows) -> the object type of such a page."""
        self.input_classes: dict[type, type | None] = {}
        """Object input class -> its generated input type (None: it stays `JSON`)."""
        self.input_fields: dict[type, list[_InputField]] = {}
        """Generated input type -> its fields."""
        self.input_sources: dict[type, type] = {}
        """Generated input type -> the class it describes."""
        self.input_children: dict[type, set[type]] = {}
        """Generated input type -> the generated input types its fields use."""
        self.output_classes: dict[type, type | None] = {}
        """Object output class -> its generated object type (None: it stays `JSON`)."""
        self.output_presenters: dict[type, _Present] = {}
        """Object output class with a generated type -> its presenter."""
        self.type_names: dict[str, str] = {}
        self.enum_types: dict[type[enum.Enum], type[enum.Enum]] = {}
        """An app's enum of strings -> the enum Strawberry is given for it (`enum_type`)."""
        if any(spec.upload_params for spec in specs):
            # The Upload scalar is in the schema whenever a served action takes an Upload, with the
            # storage feature on or not; only the multipart transport needs storage (`uploads_served`).
            self.type_names[UPLOAD_TYPE_NAME] = "the Upload scalar"

    # types

    def _claim_type_name(self, name: str, owner: str) -> str:
        _check_name(name, "type name")
        if name in _RESERVED_TYPE_NAMES or name in self.type_names:
            other = self.type_names.get(name, "GraphQL itself")
            raise ConfigurationError(f"GraphQL type name clash: {name} ({owner} and {other})")
        self.type_names[name] = owner
        return name

    def enum_type(self, cls: type[enum.Enum]) -> type[enum.Enum]:
        """The GraphQL enum of an app's enum of strings (`_string_enum`), one per class: a fresh `Enum` mirroring it
        (member name -> value) that Strawberry decorates, so the app's class is never changed. Its GraphQL values are
        the members' names; each stands for the member's value, which the input model then validates (`plain`) and
        which a result is shown by (`_leaf`, REST's spelling). It is named after the class, or the name
        `bast.graphql_name` gave the class itself; its description is the class's own docstring. A type name taken
        twice, or a member name that is not a GraphQL enum value, is a `ConfigurationError`."""
        mirror = self.enum_types.get(cls)
        if mirror is not None:
            return mirror
        where = f"the enum {cls.__module__}.{cls.__qualname__}"
        own = cls.__dict__.get("__bast_graphql_name__")  # (`graphql_name` takes only a GraphQL name)
        name = own if isinstance(own, str) else cls.__name__
        members = {member.name: member.value for member in cast(Iterable[enum.Enum], cls)}
        for member in members:
            if not _valid_name(member) or member in _NOT_ENUM_VALUES:
                raise ConfigurationError(
                    f"The member {member!r} of {where} is not a GraphQL enum value "
                    "(letters, digits and underscores, not starting with a digit nor '__', not true, false or null)"
                )
        self._claim_type_name(name, where)
        mirror = cast(type[enum.Enum], enum.Enum(name, members))
        mirror = strawberry.enum(mirror, name=name, description=_own_doc(cls))
        self.enum_types[cls] = mirror
        return mirror

    def object_class(self, model: "type[Model]") -> type:
        cls = self.object_classes.get(model)
        if cls is None:
            name = self._claim_type_name(model.__name__, f"model {model.__name__}")
            cls = type(name, (), {"__doc__": f"A {model.__name__} record."})
            self.object_classes[model] = cls
        return cls

    def page_class(self, model: "type[Model]") -> type:
        cls = self.page_classes.get(model)
        if cls is None:
            name = self._claim_type_name(f"{model.__name__}Page", f"the page of {model.__name__}")
            cls = type(name, (), {"__doc__": f"One page of {model.__name__} records; pass `nextCursor` as `after` for the next."})
            self.page_classes[model] = cls
        return cls

    def offset_page_class(self, model: "type[Model]") -> type:
        cls = self.offset_page_classes.get(model)
        if cls is None:
            name = self._claim_type_name(f"{model.__name__}OffsetPage", f"the offset page of {model.__name__}")
            doc = f"One numbered page of {model.__name__} records, with the total; ask for `page` + 1 for the next."
            cls = type(name, (), {"__doc__": doc})
            self.offset_page_classes[model] = cls
        return cls

    def typed_page_type(self, found: TypedPage) -> tuple[Any, _Present] | None:
        """(object type, presenter) of a page of a result class, or None when it has no GraphQL name (the page stays
        `JSON`). It is named as `bast.graphql_name(page=, offset_page=)` says on the row class itself (never a base),
        else after the row's GraphQL name; a row class GraphQL cannot follow makes its items `JSON`."""
        numbered = found.page is offset_page_class()
        own = found.item.__dict__
        row_name = own.get("__bast_graphql_name__") or found.item.__name__
        chosen = own.get("__bast_graphql_offset_page_name__" if numbered else "__bast_graphql_page_name__")
        name = chosen or f"{row_name}{'OffsetPage' if numbered else 'Page'}"
        if not _valid_name(name):
            return None
        item_type, item = self.output_type(found.item)
        cls = self.typed_page_classes.get((found.page, found.item))
        if cls is None:
            kind = "offset page" if numbered else "page"
            self._claim_type_name(name, f"the {kind} of {found.item.__module__}.{found.item.__qualname__}")
            doc = (
                f"One numbered page of {row_name} results, with the total."
                if numbered
                else f"One page of {row_name} results; `nextCursor` gives the next page."
            )
            cls = type(name, (), {"__doc__": doc})
            _page_fields(cls, item_type, numbered)
            self.typed_page_classes[found.page, found.item] = cls
        return cls, _page_presenter(found.page, item)

    def input_class(self, cls: type) -> type | None:
        """The `<Name>Input` type of an object input class, or None when it cannot have one (its
        name or a field name is not a valid GraphQL name: the value stays `JSON`).

        The type is registered before its fields are built, so self-referencing and mutually
        recursive classes terminate; `finish_types` hands it to Strawberry."""
        if cls in self.input_classes:
            return self.input_classes[cls]
        name = f"{cls.__name__}Input"
        fields = _input_fields(cls)
        if fields is None or not _valid_name(name):
            self.input_classes[cls] = None
            return None
        self._claim_type_name(name, f"the input class {cls.__module__}.{cls.__qualname__}")
        own_doc = cls.__dict__.get("__doc__")
        doc = inspect.cleandoc(own_doc) if isinstance(own_doc, str) and own_doc.strip() else f"Input for {cls.__name__}."
        input_cls = type(name, (), {"__doc__": doc})
        self.input_classes[cls] = input_cls
        self.input_fields[input_cls] = fields
        self.input_sources[input_cls] = cls
        children: set[type] = set()
        self.input_children[input_cls] = children
        # The class's own config (a model's, or a TypedDict's own; one without is described with
        # the default keys, and every use under another config leaves it JSON: `input_type`).
        config = getattr(cls, "model_config", None) if not _is_typeddict(cls) else _own_config(cls)
        inheriting = _inheriting_typeddicts(config or {}, (field.annotation for field in fields))
        annotations: dict[str, Any] = {}
        for field in fields:
            tp, nullable = _unwrap_optional(field.annotation)
            annotations[field.attr] = _nullable(self.input_type(tp, inheriting, children), nullable or field.optional)
            default = strawberry.UNSET if nullable or field.optional else dataclasses.MISSING
            setattr(
                input_cls,
                field.attr,
                strawberry.field(
                    name=field.graphql_name, default=default, description=field.description, metadata={INPUT_KEY: field.key}
                ),
            )
        input_cls.__annotations__ = annotations
        return input_cls

    def input_type(self, tp: Any, inheriting: frozenset[type] = frozenset(), used: set[type] | None = None) -> Any:
        """The GraphQL input type (as a Strawberry annotation) of a non-optional input annotation:
        object classes (and lists of them, at any depth) are input objects, the rest `_value_type`.

        `inheriting` are the TypedDicts the enclosing schema may validate under a differing
        aliasing config (`_inheriting_typeddicts`): an input type that would describe one of them
        (itself or through its fields) stays `JSON` here, so one input type per class always
        means the keys it was built with. Input types used are added to `used`."""
        tp = _strip_annotated(tp)
        if _is_object_input(tp):
            cls = self.input_class(tp)
            if cls is None or not inheriting.isdisjoint(self._described_typeddicts(cls)):
                return JSON
            if used is not None:
                used.add(cls)
            return cls
        args = get_args(tp)
        if get_origin(tp) is list and len(args) == 1:
            inner, nullable = _unwrap_optional(args[0])
            return list[_nullable(self.input_type(inner, inheriting, used), nullable)]
        return _value_type(tp, self.enum_type)

    def _described_typeddicts(self, input_cls: type) -> set[type]:
        """The TypedDicts an input type describes with typed fields: its own class if it is one,
        and those of every input type its fields use, at any depth."""
        found: set[type] = set()
        seen: set[type] = set()
        pending = [input_cls]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if _is_typeddict(self.input_sources[current]):
                found.add(self.input_sources[current])
            pending.extend(self.input_children[current])
        return found

    def plain(self, value: Any) -> Any:
        """An argument value as REST would have sent it: input objects become dicts keyed by the
        names REST accepts, fields the client omitted left out, an enum value the member's value (`enum_type`),
        through nested objects and lists."""
        if isinstance(value, enum.Enum):  # only the mirrors `enum_type` builds reach a resolver
            return value.value
        fields = self.input_fields.get(type(cast(object, value)))
        if fields is not None:
            values = ((field.key, getattr(value, field.attr)) for field in fields)
            return {key: self.plain(item) for key, item in values if item is not strawberry.UNSET}
        if isinstance(value, list):
            return [self.plain(item) for item in cast(list[Any], value)]
        return value

    def output_class(self, cls: type) -> type | None:
        """The object type of an object output class, or None when it cannot have one (`_output_fields`,
        or a type name that is not a GraphQL name: the value stays `JSON`). It is named after the class,
        or the name `bast.graphql_name` gave the class itself (never a base's); its description is the
        class's own docstring.

        The type is registered before its fields are built, so self-referencing and mutually recursive
        classes terminate; `finish_types` hands it to Strawberry."""
        if cls in self.output_classes:
            return self.output_classes[cls]
        own = cls.__dict__.get("__bast_graphql_name__")
        if own is not None and not (isinstance(own, str) and valid_graphql_name(own)):
            raise ConfigurationError(
                f"The output class {cls.__module__}.{cls.__qualname__} asks for the GraphQL type name {own!r}, "
                "which is not a GraphQL name (letters, digits and underscores, not starting with a digit nor '__')"
            )
        name = own if isinstance(own, str) else cls.__name__
        fields = _output_fields(cls)
        if fields is None or not _valid_name(name):
            self.output_classes[cls] = None
            return None
        self._claim_type_name(name, f"the output class {cls.__module__}.{cls.__qualname__}")
        output_cls = type(name, (), {"__doc__": _own_doc(cls), "__bast_output__": True})
        self.output_classes[cls] = output_cls
        presenters: list[tuple[str, _Present]] = []
        self.output_presenters[cls] = _object_presenter(cls, presenters)
        annotations: dict[str, Any] = {}
        for field in fields:
            tp, nullable = _unwrap_output_optional(field.annotation)
            if field.whole:  # dumped by each value's own class: JSON, as REST dumps it
                graphql_type, present = JSON, _leaf(field.annotation)
                nullable = _unwrap_output_optional(bare(field.annotation))[1]
            elif isinstance(tp, str | ForwardRef):  # a reference Pydantic could not resolve: JSON, nullable
                graphql_type, present, nullable = JSON, _leaf(field.annotation), True
            else:
                graphql_type, present = self.output_type(tp)
            annotations[field.name] = _nullable(graphql_type, nullable or field.optional)
            setattr(
                output_cls,
                field.name,
                strawberry.field(name=field.graphql_name, description=field.description, metadata={OUTPUT_KEY: field.key}),
            )
            presenters.append((field.name, present))
        output_cls.__annotations__ = annotations
        return output_cls

    def output_type(self, tp: Any) -> tuple[Any, _Present]:
        """(GraphQL type, presenter) of a non-optional output annotation: an object output class is its
        object type, a Bast model its object type (presented as a `_Row` with the caller, so its public
        ids and relations work as at the top level), a `list` a list, anything else `_value_type`,
        presented in REST's JSON spelling (`_leaf`). A list item that may be `None` is nullable. A plain type alias is typed as its value (`_output_alias`)."""
        bare = _output_alias(tp)
        if is_model_class(bare):
            return self.object_class(bare), _row_presenter(bare)
        if is_object_output(bare):
            cls = self.output_class(bare)
            if cls is None:
                return JSON, _leaf(tp)
            return cls, self.output_presenters[bare]
        args = get_args(bare)
        if get_origin(bare) is list and len(args) == 1:
            inner, nullable = _unwrap_output_optional(args[0])
            item_type, item = self.output_type(inner)
            return list[_nullable(item_type, nullable)], _list_presenter(item)
        return _value_type(bare, self.enum_type), _leaf(tp)

    def output(self, annotation: Any) -> tuple[Any, _Output]:
        """(GraphQL type, presenter) for an action's return annotation."""
        if annotation is None or annotation is type(None):
            return bool, _Output("none")
        tp, nullable = _unwrap_output_optional(annotation)
        if is_model_class(tp):
            return _nullable(self.object_class(tp), nullable), _Output("model")
        args = get_args(tp)
        origin = get_origin(tp)
        if origin is not None and origin is page_class() and len(args) == 1 and is_model_class(args[0]):
            return _nullable(self.page_class(args[0]), nullable), _Output("page")
        if origin is not None and origin is offset_page_class() and len(args) == 1 and is_model_class(args[0]):
            return _nullable(self.offset_page_class(args[0]), nullable), _Output("offset_page")
        if origin is list and len(args) == 1 and is_model_class(args[0]):
            return _nullable(list[self.object_class(args[0])], nullable), _Output("models")
        found = typed_page(annotation)
        if found is not None:
            typed = self.typed_page_type(found) or (JSON, _declared_values(tp))
            return _nullable(typed[0], nullable), _Output("typed", typed[1])
        if contains_object_output(tp):
            graphql_type, present = self.output_type(tp)
            return _nullable(graphql_type, nullable), _Output("typed", present)
        if _bigint_in_json(tp):  # `BigInt | str`, `dict[str, BigInt]`: REST's values, each BigInt its string
            return _nullable(_value_type(tp, result=True), nullable), _Output("typed", _declared_values(tp))
        return _nullable(_value_type(tp, self.enum_type, result=True), nullable), _Output("value")

    def finish_types(self) -> None:
        """Give every object and page class its fields, then hand them to Strawberry. The pages go first: a model that
        only a page shows gets its object class there, and needs its fields too."""
        for model, cls in self.page_classes.items():
            _page_fields(cls, self.object_class(model), numbered=False)
        for model, cls in self.offset_page_classes.items():
            _page_fields(cls, self.object_class(model), numbered=True)
        for model in list(self.object_classes):
            self._model_fields(model)
        outputs = [cls for cls in self.output_classes.values() if cls is not None]
        pages = [*self.page_classes.values(), *self.offset_page_classes.values(), *self.typed_page_classes.values()]
        for cls in [*self.object_classes.values(), *pages, *outputs]:
            strawberry.type(cls, name=cls.__name__, description=cls.__doc__)
        self._close_required_cycles()
        for cls in self.input_fields:
            strawberry.input(cls, name=cls.__name__, description=cls.__doc__)

    def _close_required_cycles(self) -> None:
        """Make `JSON` (still non-null) each input field that closes a cycle of non-null input
        object fields, which GraphQL refuses: no finite value fills such a type. Only a field typed
        exactly `XInput!` is a link (graphql-core's rule: a list can be empty, a nullable field
        null), so a cycle with any other link stays typed.

        The cycles are the strongly connected components of the links (several types, or one
        linking to itself). Each is walked depth-first on its own links only, from its member with
        the smallest type name (then any member not yet reached, by name), following fields in
        declaration order; a link back to a type still on the walk's path is the closing field.
        So the choice depends only on the classes in the cycle: not on hashing, nor on which
        actions use them, in what order, nor on other types pointing into the cycle (`AInput.b:
        BInput!` and `BInput.a: JSON!` for an `A`/`B` cycle)."""

        def by_name(cls: type) -> str:
            return cls.__name__

        links: dict[type, list[tuple[_InputField, type]]] = {}
        for cls in sorted(self.input_fields, key=by_name):
            annotations = cls.__annotations__
            links[cls] = [
                (field, target)
                for field in self.input_fields[cls]
                if isinstance(target := annotations[field.attr], type) and target in self.input_fields
            ]
        successors = {cls: [target for _, target in cls_links] for cls, cls_links in links.items()}
        for component in _strongly_connected_components(list(links), successors):
            members = set(component)
            if len(component) == 1 and component[0] not in successors[component[0]]:
                continue  # no cycle through it
            finished: set[type] = set()
            on_path: set[type] = set()
            for start in sorted(component, key=by_name):
                if start in finished:
                    continue
                on_path.add(start)
                walk: list[tuple[type, Iterator[tuple[_InputField, type]]]] = [(start, iter(links[start]))]
                while walk:
                    current, pending = walk[-1]
                    link = next(pending, None)
                    if link is None:
                        walk.pop()
                        on_path.discard(current)
                        finished.add(current)
                        continue
                    field, target = link
                    if target not in members or target in finished:
                        continue
                    if target in on_path:
                        current.__annotations__[field.attr] = JSON
                        continue
                    on_path.add(target)
                    walk.append((target, iter(links[target])))

    def _model_fields(self, model: "type[Model]") -> None:
        from bast.models.fields import is_json_dict  # a model exists, so the model layer is loaded

        cls = self.object_classes[model]
        annotations: dict[str, Any] = {}
        names: dict[str, str] = {}

        def claim(graphql_name: str, python_name: str) -> None:
            _check_name(graphql_name, f"field of {model.__name__}")
            if graphql_name in names:
                raise ConfigurationError(
                    f"GraphQL field name clash on {model.__name__}: {graphql_name} ({python_name} and {names[graphql_name]})"
                )
            names[graphql_name] = python_name

        # With a public id (`bast.models.ids`) the output's `id` and its references' `<name>_id` are public ids: `ID`.
        public_ids = {*model.__bast__.public_references, *(("id",) if model.__bast__.public_id is not None else ())}
        for name, info in model.output_model().model_fields.items():
            tp, nullable = _unwrap_optional(_marked(info.annotation, info))
            graphql_name = camel(name)
            claim(graphql_name, name)
            value_type = strawberry.ID if name in public_ids else _value_type(tp) if not is_json_dict(tp) else JSON
            annotations[name] = _nullable(value_type, nullable)
            setattr(cls, name, strawberry.field(name=graphql_name))
            spec = model.__bast__.fields.get(name)
            if self.warn_int and value_type is int and name not in public_ids and spec is not None and spec.api_type is None and spec.relation is None:
                _warn_plain_int(model, name)
        for relation in model.__bast__.relations.values():
            target = relation.target
            if target is None or (target not in self.get_specs and target not in self.list_specs):
                continue
            graphql_name = camel(relation.name)
            claim(graphql_name, relation.name)
            setattr(cls, relation.name, self._relation_field(relation, target, graphql_name))
        cls.__annotations__ = annotations

    def _relation_field(self, relation: "Relation", target: "type[Model]", graphql_name: str) -> StrawberryField:
        target_cls = self.object_class(target)
        get_spec = self.get_specs.get(target)
        list_spec = self.list_specs.get(target)
        many = relation.kind == "has_many"

        where = f"relation {relation.name}"

        async def authorize(actor: Actor, loaded: list[Any]) -> list[Exception | None]:
            """Each loaded value's refusal, if any, as `authorize` checked one row before batching:
            a policy that takes no record is checked once for the batch and applies to every key."""
            outcomes: list[Exception | None] = [None] * len(loaded)
            present = [index for index, value in enumerate(loaded) if value is not None]
            if (many and list_spec is not None) or (not many and get_spec is None):
                assert list_spec is not None
                if present:
                    try:
                        await policies.check(list_spec.policy, actor, None)
                    except Exception as exc:
                        for index in present:
                            outcomes[index] = exc
                return outcomes
            assert get_spec is not None
            for index in present:
                try:
                    for record in cast("list[Model]", loaded[index]) if many else [loaded[index]]:
                        await policies.check(get_spec.policy, actor, record)
                except Exception as exc:
                    outcomes[index] = exc
            return outcomes

        def present(caller: _Caller, value: Any, loads: _EventLoads | None) -> Any:
            if value is None:
                return None
            if many:
                return [_Row(record, caller, loads) for record in cast("list[Model]", value)]
            return _Row(cast("Model", value), caller, loads)

        async def load_batch(request: _LoadContext, rows: list[_Row], caller: _Caller) -> list[Any]:
            from bast.models.persistence import load_related  # a model exists, so the model layer is loaded

            try:
                async with request.nested_lock, request.slots:  # this order: see `_LoadContext.slots`
                    # The parents' context is closed: read in a new one for the same actor and
                    # organization, so org scoping and policy scopes apply as at the top level.
                    async with open_context(
                        actor=caller.actor,
                        org=caller.organization_id,
                        via=request.via,
                        label=where,
                        defer_events=False,
                        read_only=True,
                        audit_writes=True,
                        statement_timeout=request.statement_timeout,
                    ):
                        loaded = await load_related([row.record for row in rows], relation.name)
                        refusals = await authorize(caller.actor, loaded)
                        # A list policy's refusal is one exception shared by every key: convert
                        # (and log) it once, then give each key its own copy.
                        converted: dict[int, GraphQLError] = {}
                        results: list[Any] = []
                        for row, value, refusal in zip(rows, loaded, refusals, strict=True):
                            if refusal is None:
                                results.append(present(caller, value, row.loads))  # nested levels share too
                                continue
                            if id(refusal) not in converted:
                                converted[id(refusal)] = _as_graphql_error(refusal, where)
                            results.append(_copy_error(converted[id(refusal)]))
                        return results
            except Exception as exc:
                busy = _database_busy(exc)
                if busy is not None:
                    # The database stopped it (a subscription's shared load, past its event bound) or a lock
                    # wait timed out: retryable. `busy.database` names the refusal, never a value.
                    logger.warning(
                        "A relation load in %s was refused by the database as busy (%s)", where, busy.database
                    )
                    exc = busy
                error = _as_graphql_error(exc, where)  # logged once for the whole batch
                return [_copy_error(error) for _ in rows]

        def make_loader(request: _LoadContext) -> DataLoader[_Row, Any]:
            async def load(rows: list[_Row]) -> list[Any]:
                # One root field has one caller; grouping by it anyway keeps a batch from ever
                # reading with another row's actor or organization.
                groups: dict[int, list[int]] = {}
                for index, row in enumerate(rows):
                    groups.setdefault(id(row.caller), []).append(index)
                results: list[Any] = [None] * len(rows)
                for indexes in groups.values():
                    group = [rows[index] for index in indexes]
                    for index, value in zip(indexes, await load_batch(request, group, group[0].caller), strict=True):
                        results[index] = value
                return results

            # No cache: each row loads each relation once, and rows are not hashable by value.
            return DataLoader(load_fn=load, cache=False)

        async def resolve(root: Any, info: strawberry.Info) -> Any:
            row = cast(_Row, root)
            request = cast(_LoadContext, info.context)
            try:
                request.count_relation_load()  # refused fields never join a batch
            except Exception as exc:
                raise _as_graphql_error(exc, where) from None
            key = (_root_key(info.path), type(row.record), relation.name)
            loads = row.loads
            if loads is None:  # a query or mutation: its own loads
                # No await before `load`: sibling rows must all join the batch before it dispatches.
                return await request.relation_loader(key, lambda: make_loader(request)).load(row)
            # A subscription event: the first subscription of the receiver group to reach this row's relation
            # loads it (batched with its siblings, as above); the others await that load.
            shared = loads.results.get((id(row), relation.name))
            if shared is None:
                # `load` gives a future (`ensure_future` hands it back as it is), so no await before it either.
                future = asyncio.ensure_future(request.relation_loader(key, lambda: make_loader(request)).load(row))
                loads.results[(id(row), relation.name)] = (row, future)
                future.add_done_callback(_retrieved)  # read by whoever awaits it; never "never retrieved"
                # Shielded: a subscription ended (or timed out) meanwhile must not cancel the others' result.
                return await asyncio.shield(future)
            try:
                return await asyncio.shield(shared[1])
            except GraphQLError as error:
                raise _copy_error(error) from None  # each subscription's error its own

        returns: Any = Optional[list[target_cls] if many else target_cls]  # noqa: UP045
        resolve.__annotations__ = {"root": Any, "info": strawberry.Info, "return": returns}
        return strawberry.field(resolver=resolve, name=graphql_name)

    # root fields

    def arguments(self, spec: ActionSpec) -> list[_Arg]:
        names = root_field(spec).arguments
        args: list[_Arg] = []
        fields = spec.input_model.model_fields
        inheriting = _inheriting_typeddicts(spec.input_model.model_config, (info.annotation for info in fields.values()))
        for index, (name, info) in enumerate(fields.items()):
            graphql_name = names[name]
            tp, nullable = _unwrap_optional(_marked(info.annotation, info))
            optional = nullable or not info.is_required()
            upload = spec.upload_params.get(name)
            if upload is not None:  # `Upload!`, `Upload` (optional) or `[Upload!]!`
                annotation = list[UploadScalar] if upload.many else _nullable(UploadScalar, optional)
            else:
                annotation = _nullable(self.input_type(tp, inheriting), optional)
            args.append(_Arg(f"arg{index}", name, graphql_name, annotation, optional))
        return args

    def action_field(self, spec: ActionSpec) -> StrawberryField:
        returns, output = self.output(spec.output_type)
        # Every root field is nullable: one failing field leaves its siblings' data (and a
        # committed mutation's result) in the response.
        returns = _nullable(returns, True)
        args = self.arguments(spec)

        async def resolve(info: strawberry.Info, **kwargs: Any) -> Any:
            raw = {arg.field: self.plain(kwargs[arg.param]) for arg in args if arg.param in kwargs}
            request = cast(_RequestContext, info.context)
            answer: _Answer | None = None
            if spec.mutates:
                _refuse_null_directives(cast(Any, info)._raw_info)
            try:
                async with request.slots:  # the caller lookup, a refusal's audit entry and the action
                    served = await request.caller(spec, raw)
                    caller = _Caller(served.actor, served.organization_id)
                    if request.multipart:
                        raw = _upload_input(spec, raw)
                    http = request.request
                    if spec.mutates:  # a read has nothing to roll back
                        raw_info = cast(Any, info)._raw_info  # graphql-core's: Strawberry's has no fragments
                        answer = _Answer(output, caller, raw_info)
                    result = await run_served(
                        spec, raw, served,
                        via="graphql", headers=http.headers,
                        client=http.client.host if http.client else None,
                        render=answer,
                    )
                return output.present(result, caller) if answer is None else answer.shown
            except Exception as exc:
                if answer is not None and answer.error is not None and exc is answer.refused:
                    raise answer.error from None
                raise _as_graphql_error(exc, f"action {spec.name}") from None

        params = [inspect.Parameter("info", inspect.Parameter.KEYWORD_ONLY, annotation=strawberry.Info)]
        for arg in args:
            params.append(
                inspect.Parameter(
                    arg.param,
                    inspect.Parameter.KEYWORD_ONLY,
                    default=strawberry.UNSET if arg.optional else inspect.Parameter.empty,
                    annotation=Annotated[arg.annotation, strawberry.argument(name=arg.graphql_name)],
                )
            )
        resolve.__signature__ = inspect.Signature(params, return_annotation=returns)  # pyright: ignore[reportFunctionMemberAccess]
        resolve.__annotations__ = {p.name: p.annotation for p in params} | {"return": returns}
        return strawberry.field(resolver=resolve, name=root_field(spec).name, description=spec.description)


def _holds_file(value: object) -> bool:
    """Whether a multipart file was mapped anywhere inside an argument value."""
    if isinstance(value, SpooledPart | UploadFile):
        return True
    if isinstance(value, dict):
        return any(_holds_file(item) for item in cast(dict[Any, Any], value).values())
    if isinstance(value, list):
        return any(_holds_file(item) for item in cast(list[Any], value))
    return False


_NOT_SENT: Final = object()


def _upload_file(name: str, value: Any) -> Any:
    """An `Upload` argument's value with REST's multipart rules: a file whose content type is not
    valid, or whose filename is too long, is refused, an empty file input is `_NOT_SENT`; anything
    else is left to the input model."""
    if not isinstance(value, SpooledPart):
        return value
    if not_sent(value):
        return _NOT_SENT
    if value.filename is not None:
        part_filename(name, value.filename)
    return dataclasses.replace(value, content_type=part_content_type(name, value.content_type))


def _upload_input(spec: ActionSpec, raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` from a multipart request, its files checked as REST checks multipart file parts
    (`bast.uploads.multipart`): a file only in an `Upload` argument, a valid content type, and an
    empty file input counting as not sent (the argument left out; dropped from a list)."""
    checked: dict[str, Any] = {}
    for name, value in raw.items():
        param = spec.upload_params.get(name)
        if param is None:
            if _holds_file(value):
                raise not_upload_field(name)
            checked[name] = value
        elif param.many and isinstance(value, list):
            items = [_upload_file(name, item) for item in cast(list[Any], value)]
            checked[name] = [item for item in items if item is not _NOT_SENT]
        elif (file := _upload_file(name, value)) is not _NOT_SENT:
            checked[name] = file
    return checked


def _root_type(name: str, fields: Mapping[str, StrawberryField]) -> type:
    namespace: dict[str, Any] = {"__annotations__": {}}
    namespace.update({f"field_{index}": field for index, field in enumerate(fields.values())})
    return strawberry.type(type(name, (), namespace), name=name)


def _health() -> str:
    return "ok"


def build_schema(
    specs: Iterable[ActionSpec],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_root_fields: int = DEFAULT_MAX_ROOT_FIELDS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_selections: int = DEFAULT_MAX_SELECTIONS,
    max_overlaps: int = DEFAULT_MAX_OVERLAPS,
    suggestions: bool = False,
    subscriptions: bool = False,
    warn_int: bool = True,
) -> strawberry.Schema:
    """The GraphQL schema serving `specs` (internal actions excluded); see the module docstring.

    `subscriptions` (the app has the `realtime` feature, which delivers them) adds the `Subscription` root type
    when anything can be subscribed to (`bast._graphql_subscriptions.subscription_fields`); the depth and
    root-field limits apply to subscription documents as to any other. `warn_int` False (the app does not serve the
    GraphQL door) leaves out the start-up warning about plain `int` fields shown as `Int` (`_warn_plain_int`)."""
    exposed = served(specs)
    builder = _Builder(exposed, warn_int)
    for model in [*builder.get_specs, *builder.list_specs]:
        builder.object_class(model)  # every served model has a type, so relations can point at it
    roots: dict[str, dict[str, StrawberryField]] = {"Query": {}, "Mutation": {}}
    owners: dict[tuple[str, str], ActionSpec] = {}
    for spec in exposed:
        root = root_field(spec).root.capitalize()
        field = builder.action_field(spec)
        name = cast(str, field.graphql_name)
        if (owner := owners.get((root, name))) is not None:
            raise ConfigurationError(
                f"GraphQL field name clash: {root}.{name} ({spec.name} and {owner.name}){switch_hint(owner, spec)}"
            )
        owners[(root, name)] = spec
        roots[root][name] = field
    if subscriptions:
        # Imported here: the module (and what it imports) only matters to an app delivering subscriptions.
        from bast._graphql_subscriptions import subscription_fields

        roots["Subscription"] = {name: field for name, (_, field) in subscription_fields(builder, exposed).items()}
    builder.finish_types()
    if not roots["Query"]:  # GraphQL requires a query type
        roots["Query"]["health"] = cast(StrawberryField, strawberry.field(resolver=_health, name="health"))
    query = _root_type("Query", roots["Query"])
    root_limit = _root_field_limit(max_root_fields)
    mutation = _root_type("Mutation", roots["Mutation"]) if roots["Mutation"] else None
    subscription_root = _root_type("Subscription", roots["Subscription"]) if roots.get("Subscription") else None
    executor = None
    if subscription_root is not None:
        from bast._graphql_subscriptions import SharedEventExecutor

        executor = SharedEventExecutor  # one run of an event per receiver group and document
    schema = _Schema(
        query=query,
        mutation=mutation,
        subscription=subscription_root,
        config=StrawberryConfig(scalar_map=_SCALARS, default_resolver=_read_field),
        extensions=[  # a fresh one per request
            # First: a document over the shape bounds is refused before any validation runs (bast._graphql_shape).
            lambda: ShapeLimiter(
                max_tokens=max_tokens, max_selections=max_selections, max_overlaps=max_overlaps,
                suggestions=suggestions,
            ),
            lambda: _OneOperation(),  # before the operation is picked: a document of several must name one
            lambda: QueryDepthLimiter(max_depth=max_depth),
            lambda: AddValidationRules([root_limit]),
            lambda: _ValueLiterals(),  # a literal's refusal never repeats it
        ],
        execution_context_class=executor,
    )
    # Strawberry's own enum type (private: `_schema.type_map`, `wrapped_cls`) is swapped for ours, so a
    # bad value is refused without its echo. Strawberry is pinned in pyproject.toml; a change that
    # stops the swap fails tests/test_graphql_enums.py (`test_the_enum_types_are_bast_s`, the refusals).
    mirrors: set[object] = set(builder.enum_types.values())
    for graphql_type in schema._schema.type_map.values():  # pyright: ignore[reportPrivateUsage]  # the graphql-core schema
        if isinstance(graphql_type, CustomGraphQLEnumType) and graphql_type.wrapped_cls in mirrors:
            graphql_type.__class__ = _BastEnumType  # refusals that never repeat the value
            mirrors.discard(graphql_type.wrapped_cls)
    if mirrors:  # never serve an enum whose refusals would repeat the value
        names = ", ".join(sorted(cast(type, mirror).__name__ for mirror in mirrors))
        raise RuntimeError(f"Bast could not take over the GraphQL enum types {names}: is Strawberry a version Bast supports?")
    return schema


def build_app(specs: Iterable[ActionSpec], settings: Settings, features: Iterable[str] = ()) -> GraphQLApp:
    """The ASGI app serving `build_schema(specs)` (mount it at `PATH`), taking multipart requests
    when `uploads_served(specs, features)`; with the `realtime` feature the schema has its subscriptions."""
    specs = tuple(specs)
    features = frozenset(features)
    schema = build_schema(
        specs,
        max_depth=settings.graphql_max_depth,
        max_root_fields=settings.graphql_max_root_fields,
        max_tokens=settings.graphql_max_tokens,
        max_selections=settings.graphql_max_selections,
        max_overlaps=settings.graphql_max_overlaps,
        suggestions=settings.debug,
        subscriptions="realtime" in features,
    )
    return GraphQLApp(schema, settings, uploads=uploads_served(specs, features))


__all__: list[str] = [
    "INPUT_KEY", "OUTPUT_KEY", "PATH", "GraphQLApp", "RootField", "build_app", "build_schema", "camel", "root_field", "subscription", "uploads_served",
]
