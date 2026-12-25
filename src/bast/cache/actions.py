"""Action results cached behind the policy: what the pipeline runs instead of `handle` for an action declared
`cached` (see `bast.cache.Cached`).

The pipeline has already validated the input, loaded the record parameters in the context's organization and
checked the policy: a cached answer never skips either. The entry is keyed by the action, a digest of its
validated input, the organization and the caller (actor type, id and roles):

    o:{org}:c:{caller}:r:{action}:{input digest}:{form}

What is cached is what the door gets, so a hit and a miss answer alike:

- `json`, for a door that renders with `bast.serialization.dumps` or a `JsonRenderer` (REST, MCP): the rendered
  bytes;
- `value`, for a door that renders nothing (GraphQL, `run_action` from code) when the result holds no
  records: its JSON form (`to_jsonable`; a typed result's, Pydantic's JSON of its declared type, checked as
  every door checks it, so a result that does not match is refused and never stored), validated back into the
  action's declared return type on a hit, so the caller gets the same value cached or not (a `Decimal` stays a
  `Decimal`, a naive datetime naive, a model stays that model; a
  result typed `Any` or `dict` comes back as its JSON). GraphQL builds a record's relation fields from the
  live record, so a result typed with a Model, or a page of anything but object classes, is not cached there, nor one whose object classes
  (Pydantic models, dataclasses, TypedDicts) hold one anywhere in their fields: the action simply runs.

The input digest covers every input field as it was given, a secret's clear value and a field excluded from
dumps included (only its keyed digest reaches the store), so two calls share an entry only when their input
is the same.

Any other `render` runs the action uncached, and so does an action that audits its reads and returns a
record it takes no record parameter for (its audit entry names the record, read from the result). Only a result is cached, never an error. A result typed to hold a
secret runs uncached in the `value` form (its JSON masks the secret), and so does one whose JSON could never
validate back into its type (a required field excluded from the dump: `reads_back`), so it never misses and logs
on every call; any other result the cache cannot hold
is answered uncached, with one warning per action; an entry that does not read
back as the return type is a miss (logged), so the action is computed rather than failing.
"""

import dataclasses
import logging
import types
import typing
from collections.abc import Awaitable, Callable
from decimal import Decimal
from enum import Enum
from typing import Any, Final, cast

from pydantic import BaseModel, Secret, SecretBytes, SecretStr, SerializeAsAny, TypeAdapter

from bast import _json
from bast._context import Context
from bast._lazy import is_model_class
from bast.actions import ActionSpec
from bast.cache.api import encode_value
from bast.cache.runtime import CacheRuntime, Where
from bast.output_types import is_object_output, object_field_types, object_fields, typed_page
from bast.serialization import JsonRenderer, dumps, renderer_of, to_jsonable

type Produce = Callable[[], Awaitable[Any]]

logger = logging.getLogger("bast.cache")


class _Once:
    """Names already logged (one warning per action and process)."""

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def add_once(self, name: str) -> bool:
        if name in self._seen:
            return False
        self._seen.add(name)
        return True


_uncacheable_logged = _Once()

_holds_records: dict[int, tuple[ActionSpec, bool]] = {}
_holds_secrets: dict[int, tuple[ActionSpec, bool]] = {}
_reads_back: dict[int, tuple[ActionSpec, bool]] = {}
_adapters: dict[int, tuple[ActionSpec, TypeAdapter[Any]]] = {}


def _adapter(spec: ActionSpec) -> TypeAdapter[Any]:
    """A validator for the action's return type (built once per spec)."""
    known = _adapters.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    adapter: TypeAdapter[Any] = TypeAdapter(spec.output_type if spec.output_type is not None else Any)
    _adapters[id(spec)] = (spec, adapter)
    return adapter


def _input_part(value: Any) -> Any:
    """The `default` of the input digest's canonical form (`_json.canonical`): nothing masked, nothing left out."""
    if isinstance(value, SecretStr):
        return {"secret": value.get_secret_value()}
    if isinstance(value, SecretBytes):
        return {"secret_bytes": value.get_secret_value().hex()}
    if isinstance(value, BaseModel):
        return {name: getattr(value, name) for name in type(value).model_fields}
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, set | frozenset):
        return sorted(_json.dumps(_json.canonical(item, _input_part)) for item in value)  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, bytes):
        return value.hex()
    try:
        return to_jsonable(value)
    except TypeError:  # a type JSON has no form for (a URL, a duration): its text, under its type's name
        return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "text": str(value)}


def input_digest_source(validated: BaseModel) -> str:
    """The validated input as canonical JSON, every field included (see the module docstring)."""
    return _json.dumps(_json.canonical(validated, _input_part), sort_keys=True).decode()


def holds_records(spec: ActionSpec) -> bool:
    """Whether the action's return type mentions a Model or a Page (computed once per spec). A page of a result class
    (`typed_page`) holds what its rows hold; any other page, records."""
    known = _holds_records.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    page = typed_page(spec.output_type)
    found = _mentions_records(spec.output_type if page is None else page.item, set())
    _holds_records[id(spec)] = (spec, found)
    return found


def holds_secrets(spec: ActionSpec) -> bool:
    """Whether the action's return type can hold a secret (computed once per spec): its JSON form masks it, so a
    hit could never give it back."""
    known = _holds_secrets.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    found = _mentions_secrets(spec.output_type, set())
    _holds_secrets[id(spec)] = (spec, found)
    return found


def reads_back(spec: ActionSpec) -> bool:
    """Whether the JSON form of the action's result validates back into its declared type (computed once per
    spec), so a `value` entry can ever be a hit. It cannot when a required field is left out of every dump
    (`exclude=True`) or of some (`exclude_if`), at any depth, or when a model that forbids extra fields dumps a
    computed field: such an action runs uncached in the `value` form, rather than missing (and logging) on every
    call. A page of a result class must also be given back whole (`_whole`)."""
    known = _reads_back.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    page = typed_page(spec.output_type)
    found = _readable(spec.output_type, set()) and (page is None or _whole(page.item, set()))
    _reads_back[id(spec)] = (spec, found)
    return found


def _readable(tp: Any, seen: set[int]) -> bool:  # noqa: C901  (one branch per kind of class)
    while typing.get_origin(tp) is typing.Annotated:
        tp = typing.get_args(tp)[0]
    if id(tp) in seen:
        return True
    seen.add(id(tp))
    if isinstance(tp, typing.TypeAliasType):
        return _readable(tp.__value__, seen)
    if not (isinstance(tp, type) and is_object_output(tp)):
        return all(_readable(arg, seen) for arg in typing.get_args(tp))
    found = object_fields(tp)
    if found is None:
        return False
    required = _required_fields(tp)
    for field in found:
        if (field.excluded or field.exclude_if is not None) and field.name in required:
            return False
        if not _readable(field.annotation, seen):
            return False
    if issubclass(tp, BaseModel) and tp.model_config.get("extra") == "forbid" and tp.model_computed_fields:
        return False
    return True


def _whole(tp: Any, seen: set[int]) -> bool:
    """Whether the JSON of a page's rows holds all of each row, so a hit is the row that was stored: no field is left out
    of the dump (`exclude=True`, `exclude_if`), set after `__init__` (a dataclass's `field(init=False)`), dumped by its
    value's own class (`SerializeAsAny`) or masked (`Secret`), at any depth. Read back, such a field would be its default
    or its mask, and nothing would say so. Asked of pages only: a list of rows is 17tnw2bwg0h."""
    if typing.get_origin(tp) is typing.Annotated:
        held, *metadata = typing.get_args(tp)
        return not any(isinstance(entry, _AS_ANY) for entry in metadata) and _whole(held, seen)
    if id(tp) in seen:
        return True
    seen.add(id(tp))
    origin = typing.get_origin(tp)
    if isinstance(tp, typing.TypeAliasType):
        return _whole(tp.__value__, seen)
    if isinstance(origin, typing.TypeAliasType) and not _whole(origin.__value__, seen):
        return False
    if any(isinstance(cls, type) and issubclass(cls, Secret) for cls in (tp, origin)):
        return False
    if not (isinstance(tp, type) and is_object_output(tp)):
        return all(_whole(arg, seen) for arg in typing.get_args(tp))
    plain = cast(Any, tp)
    if dataclasses.is_dataclass(plain) and not all(item.init for item in dataclasses.fields(plain)):
        return False
    return all(
        not field.excluded
        and field.exclude_if is None
        and not any(isinstance(entry, _AS_ANY) for entry in cast(list[Any], getattr(field.info, "metadata", None) or []))
        and _whole(field.annotation, seen)
        for field in object_fields(tp) or []
    )


_AS_ANY: Final = cast(type, SerializeAsAny)


def _required_fields(cls: type) -> set[str]:
    """The fields of an object class that validating its JSON needs (no default, not `NotRequired`)."""
    from pydantic.fields import FieldInfo

    if issubclass(cls, BaseModel):
        return {name for name, info in cls.model_fields.items() if info.is_required()}
    plain = cast(Any, cls)
    if dataclasses.is_dataclass(plain):
        required: set[str] = set()
        known = cast(dict[str, Any], getattr(plain, "__pydantic_fields__", None) or {})
        for item in dataclasses.fields(plain):
            default = item.default
            if item.name in known:
                if cast(FieldInfo, known[item.name]).is_required():
                    required.add(item.name)
            elif isinstance(default, FieldInfo):
                if default.is_required():
                    required.add(item.name)
            elif default is dataclasses.MISSING and item.default_factory is dataclasses.MISSING:
                required.add(item.name)
        return required
    found = object_fields(cls) or []
    return {field.name for field in found if not field.may_be_missing}


def _mentions_secrets(tp: Any, seen: set[int]) -> bool:
    if id(tp) in seen:
        return False
    seen.add(id(tp))
    if isinstance(tp, typing.TypeAliasType):  # a PEP 695 type alias: what it names
        return _mentions_secrets(tp.__value__, seen)
    if isinstance(typing.get_origin(tp), typing.TypeAliasType):  # a generic one, subscripted: its value and its arguments
        return _mentions_secrets(typing.get_origin(tp).__value__, seen) or any(_mentions_secrets(arg, seen) for arg in typing.get_args(tp))
    if isinstance(tp, type) and issubclass(tp, SecretStr | SecretBytes):
        return True
    if isinstance(tp, type) and (issubclass(tp, BaseModel) or is_object_output(tp)):
        held = object_field_types(tp)
        return held is None or any(_mentions_secrets(field, seen) for field in held)  # unresolvable: assume one
    return any(_mentions_secrets(arg, seen) for arg in typing.get_args(tp))


def _mentions_records(tp: Any, seen: set[int]) -> bool:
    if id(tp) in seen:
        return False
    seen.add(id(tp))
    if isinstance(tp, typing.TypeAliasType):  # a PEP 695 type alias: what it names
        return _mentions_records(tp.__value__, seen)
    if isinstance(typing.get_origin(tp), typing.TypeAliasType):  # a generic one, subscripted: its value and its arguments
        return _mentions_records(typing.get_origin(tp).__value__, seen) or any(_mentions_records(arg, seen) for arg in typing.get_args(tp))
    if is_model_class(tp):
        return True
    origin = typing.get_origin(tp)
    if origin is not None and getattr(origin, "__name__", "") in _PAGES and origin.__module__ == "bast.models.query":
        return True
    if isinstance(tp, type) and tp.__name__ in _PAGES and tp.__module__ == "bast.models.query":
        return True
    if is_object_output(tp):
        held = object_field_types(tp)
        return held is None or any(_mentions_records(field, seen) for field in held)  # unresolvable: assume one
    return any(_mentions_records(arg, seen) for arg in typing.get_args(tp))


_PAGES: Final = frozenset({"Page", "OffsetPage"})
"""The page classes of `bast.models.query`: a result typed with one holds records, unless it is a page of a
result class (`holds_records`)."""
FORM_JSON: Final = "json"
FORM_VALUE: Final = "value"


def _returns_a_record(spec: ActionSpec) -> bool:
    """Whether the action returns a record itself (or None): its audit entry names it, from the result."""
    output = spec.output_type
    if is_model_class(output):
        return True
    if typing.get_origin(output) in (typing.Union, types.UnionType):  # `Order | None`; not a `Page[Order]`
        return any(is_model_class(arg) for arg in typing.get_args(output))
    return False


def form_for(spec: ActionSpec, render: Callable[[Any], Any] | None) -> str | None:
    """Which form of the result to cache for this call, or None to run it uncached."""
    if spec.audit_reads and not spec.record_params and _returns_a_record(spec):
        return None  # the audit entry's record id comes from the result, which a hit does not have
    if render is dumps or isinstance(render, JsonRenderer):
        return FORM_JSON
    if render is None and not holds_records(spec) and not holds_secrets(spec) and reads_back(spec):
        return FORM_VALUE
    return None


async def run_cached(
    runtime: CacheRuntime,
    spec: ActionSpec,
    ctx: Context,
    validated: BaseModel,
    form: str,
    call: Produce,
    render: Callable[[Any], Any] | None,
) -> Any:
    """The action's cached answer, or `call()`'s (rendered for the `json` form), cached."""
    cached = spec.cached
    assert cached is not None
    name, store = runtime.store(cached.store)
    org = runtime.org_segment(ctx.organization_id)
    where = Where(name, store, f"o:{org}:c:{runtime.caller_digest(ctx.actor)}:", org)
    inputs = input_digest_source(validated)
    key = f"{where.scope}r:{spec.name}:{runtime.digest('inputs', spec.name, inputs)}:{form}"
    tag_keys = runtime.tag_keys(where, cached.tags or ())

    if form == FORM_JSON:
        assert render is not None

        async def produce_json() -> tuple[bytes, Any]:
            result = await call()
            if ctx.has_session:
                await ctx.session.flush()  # as the pipeline does before it renders
            body: bytes = render(result)
            return body, body

        return await runtime.remember(where, key, tag_keys, cached.ttl, produce_json, lambda payload: payload)

    adapter = _adapter(spec)
    declared = renderer_of(spec)

    async def produce_value() -> tuple[bytes | None, Any]:
        result = await call()
        if isinstance(declared, JsonRenderer):
            # A typed result: checked against its declared type before anything is stored (a refused miss
            # raises, so it never becomes a hit), and stored in the declared shape only, never an undeclared
            # key or a subclass's extra field. As the pipeline does before it checks, pending rows are written.
            if ctx.has_session:
                await ctx.session.flush()
            # Stored as Pydantic's JSON of the declared type, not the doors' bytes: it is never sent, only read
            # back, and it reads back as it was (a naive datetime stays naive; the doors write it with `Z`).
            # JSON-only serializers are refused at start, so this dump and the doors' agree on everything else.
            declared.verify(result)
            return declared.adapter.dump_json(result, warnings="error"), result
        try:
            payload, _ = encode_value(result)
        except TypeError as exc:  # a secret, or a value JSON cannot hold: answered, never stored
            if _uncacheable_logged.add_once(spec.name):
                logger.warning(
                    "Action %s: its result cannot be cached (%s); it is answered uncached", spec.name, type(exc).__name__
                )
            return None, result
        return payload, result  # this caller gets the result itself; the others, and hits, rebuild it

    return await runtime.remember(where, key, tag_keys, cached.ttl, produce_value, adapter.validate_json)
