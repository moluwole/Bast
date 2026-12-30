"""Action results cached behind the policy: what the pipeline runs instead of `handle` for an action declared
`cached` (see `bast.cache.Cached`).

The pipeline has already validated the input, loaded the record parameters in the context's organization and
checked the policy: a cached answer never skips either. The entry is keyed by the action, a digest of its
validated input, the organization and the caller (actor type, id and roles):

    o:{org}:c:{caller}:r:{action}:{input digest}:{form}

What is cached is what the door gets, so a hit and a miss answer alike:

- `sent`, for a door that renders with `bast.serialization.dumps` or a `JsonRenderer` (REST, MCP): the rendered
  bytes;
- `exact`, for a door that renders nothing (GraphQL, `run_action` from code) when the result holds no
  records. A typed result (see `bast.serialization.renderer_for`) is checked as every door checks it, then stored as
  Pydantic's JSON of its declared type, only when that JSON reads back identical to it (`bast.cache.exact`): the caller
  gets the same value cached or not. So is any other result whose type builds a class or runs a validator when it is
  read back (a generic dataclass, a NamedTuple, a RootModel). The rest (`Any`, `dict`) is stored as its JSON form
  (`to_jsonable`) and comes back as that. GraphQL builds a record's relation fields from the live record, so a result typed with a Model, a
  Page or an OffsetPage is not cached there, nor one whose object classes (Pydantic models, dataclasses, TypedDicts)
  hold one anywhere in their fields: the action simply runs.

The input digest covers every input field as it was given, a secret's clear value and a field excluded from
dumps included (only its keyed digest reaches the store), so two calls share an entry only when their input
is the same.

Any other `render` runs the action uncached, and so does an action that audits its reads and returns a
record it takes no record parameter for (its audit entry names the record, read from the result). Only a result is
cached, never an error. A result typed to hold a secret runs uncached in the `exact` form (its JSON masks the secret),
and so does one that does not read back identical, or that JSON cannot hold: answered each time, with one warning per
action saying why, and without its calls waiting for each other (`CacheRuntime.remember`'s `action`). An entry that
does not read back is a miss (logged), so the action is computed rather than failing.
"""

import logging
import types
import typing
from collections.abc import Awaitable, Callable
from decimal import Decimal
from enum import Enum
from typing import Any, Final

from pydantic import BaseModel, SecretBytes, SecretStr, TypeAdapter

from bast import _json
from bast._context import Context
from bast._lazy import is_model_class
from bast.actions import ActionSpec
from bast.cache.api import encode_value
from bast.cache.exact import ExactReader, rebuilds, schema_of
from bast.cache.runtime import CacheRuntime, Where
from bast.output_types import is_object_output, object_field_types, object_fields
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


def _say_uncacheable(spec: ActionSpec, why: str) -> None:
    """One warning per action and process: `why` names classes and fields, never a value."""
    if _uncacheable_logged.add_once(spec.name):
        logger.warning(
            "Action %s: its result cannot be cached for GraphQL or calls from code, so it runs every time: %s", spec.name, why
        )


_holds_records: dict[int, tuple[ActionSpec, bool]] = {}
_holds_secrets: dict[int, tuple[ActionSpec, str | None]] = {}
_adapters: dict[int, tuple[ActionSpec, TypeAdapter[Any]]] = {}
_readers: dict[int, tuple[ActionSpec, ExactReader | None]] = {}


def _adapter(spec: ActionSpec) -> TypeAdapter[Any]:
    """A validator for the action's return type (built once per spec)."""
    known = _adapters.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    adapter: TypeAdapter[Any] = TypeAdapter(spec.output_type if spec.output_type is not None else Any)
    _adapters[id(spec)] = (spec, adapter)
    return adapter


def _reader(spec: ActionSpec, adapter: TypeAdapter[Any], typed: bool) -> ExactReader | None:
    """What reads an action's stored results back exactly (built once per spec). None for a type whose JSON reads back
    as plain values: `Any`, `dict`, `list[int]`."""
    known = _readers.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    reader = ExactReader(adapter) if typed or rebuilds(schema_of(adapter)) else None
    _readers[id(spec)] = (spec, reader)
    return reader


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
    """Whether the action's return type mentions a Model or a Page (computed once per spec)."""
    known = _holds_records.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    found = _mentions_records(spec.output_type, set())
    _holds_records[id(spec)] = (spec, found)
    return found


def secret_in(spec: ActionSpec) -> str | None:
    """Where the action's return type can hold a secret, `Class.field` or "the result", or None (computed once per
    spec): its JSON form masks it, so a hit could never give it back."""
    known = _holds_secrets.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    found = _secret_in(spec.output_type, "the result", set())
    _holds_secrets[id(spec)] = (spec, found)
    return found


def holds_secrets(spec: ActionSpec) -> bool:
    """Whether the action's return type can hold a secret (see `secret_in`)."""
    return secret_in(spec) is not None


def _secret_in(tp: Any, where: str, seen: set[int]) -> str | None:
    if id(tp) in seen:
        return None
    seen.add(id(tp))
    if isinstance(tp, type) and issubclass(tp, SecretStr | SecretBytes):
        return where
    parts: list[tuple[Any, str]]
    if isinstance(tp, typing.TypeAliasType):  # a PEP 695 type alias: what it names
        parts = [(tp.__value__, where)]
    elif isinstance(origin := typing.get_origin(tp), typing.TypeAliasType):  # a generic one, subscripted: and its arguments
        parts = [(part, where) for part in (origin.__value__, *typing.get_args(tp))]
    elif isinstance(tp, type) and (issubclass(tp, BaseModel) or is_object_output(tp)):
        fields = object_fields(tp)
        if fields is None:  # its annotations cannot be resolved: assume one
            return tp.__name__
        parts = [(field.annotation, f"{tp.__name__}.{field.name}") for field in fields]
    else:
        parts = [(arg, where) for arg in typing.get_args(tp)]
    return next((found for part, at in parts if (found := _secret_in(part, at, seen)) is not None), None)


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
"""The page classes of `bast.models.query`: a result typed with one holds records."""
FORM_JSON: Final = "sent"
"""Not `json` nor `body`, its names before more forms of a result were written by their declared type: an entry stored then
may hold a value that the type hides or masks, and is never read."""
FORM_VALUE: Final = "exact"
"""Not `value`, its name before results were checked: an entry stored then may be wrong, and is never read."""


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
    if render is not None or holds_records(spec):
        return None
    secret = secret_in(spec)
    if secret is not None:
        _say_uncacheable(spec, f"{secret} may hold a secret, which its JSON masks")
        return None
    return FORM_VALUE


async def run_cached(
    runtime: CacheRuntime,
    spec: ActionSpec,
    ctx: Context,
    validated: BaseModel,
    form: str,
    call: Produce,
    render: Callable[[Any], Any] | None,
) -> Any:
    """The action's cached answer, or `call()`'s (rendered for the `body` form), cached."""
    cached = spec.cached
    assert cached is not None
    name, store = runtime.store(cached.store)
    org = runtime.org_segment(ctx.organization_id)
    # A door's call that names no organization never shares the empty answer code outside one computed.
    caller = "c" if ctx.missing_organization is None or not ctx.missing_organization.refuses else "m"
    where = Where(name, store, f"o:{org}:{caller}:{runtime.caller_digest(ctx.actor)}:", org)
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

    declared = renderer_of(spec)
    checked = declared if isinstance(declared, JsonRenderer) else None
    adapter = _adapter(spec) if checked is None else checked.adapter
    reader = _reader(spec, adapter, typed=checked is not None)
    if reader is not None:

        async def produce_exact() -> tuple[bytes | None, Any]:
            result = await call()
            if checked is not None:
                # Checked against its declared type before anything is stored (a refused miss raises, so it never becomes
                # a hit). As the pipeline does before it checks, pending rows are written.
                if ctx.has_session:
                    await ctx.session.flush()
                checked.verify(result)
            # Pydantic's JSON of the declared type, not the doors' bytes: it is never sent, only read back, and a naive
            # datetime stays naive in it (the doors write it with `Z`). It leaves out what the type hides, so never holds
            # a hidden value.
            try:
                payload = adapter.dump_json(result, warnings="error")
            except Exception as exc:  # noqa: BLE001  (not its declared type, text that is not UTF-8, the app's own code)
                _say_uncacheable(spec, f"JSON cannot hold it ({type(exc).__name__})")
                return None, result
            if not runtime.fits(payload):  # not worth comparing, so not given to the callers waiting on this one either
                return None, result
            refused = reader.refusal(payload, result)
            if refused is not None:
                _say_uncacheable(spec, refused)
                return None, result
            return payload, result

        return await runtime.remember(where, key, tag_keys, cached.ttl, produce_exact, reader.read, action=spec.name)

    async def produce_untyped() -> tuple[bytes | None, Any]:
        result = await call()
        try:
            payload = _untyped_payload(adapter, result)
        except TypeError as exc:  # a secret, or a value JSON cannot hold: answered, never stored
            _say_uncacheable(spec, f"JSON cannot hold it ({type(exc).__name__})")
            return None, result
        return payload, result  # this caller gets the result itself; the others, and hits, rebuild it

    return await runtime.remember(where, key, tag_keys, cached.ttl, produce_untyped, adapter.validate_json, action=spec.name)


def _untyped_payload(adapter: TypeAdapter[Any], result: Any) -> bytes:
    """An untyped result's JSON form. A `Decimal` in it keeps `str`'s spelling, which gives a declared `Decimal` back
    exactly, unless a door would then send another spelling than it sends for `result` itself (one held in a `dict` or
    an `Any` comes back as that string): then the doors' own."""
    payload, plain = encode_value(result)
    sent = to_jsonable(result)
    if plain == sent:
        return payload
    try:
        same = to_jsonable(adapter.validate_json(payload)) == sent
    except Exception:  # noqa: BLE001  (it does not read back at all: a miss each time, as `remember` logs)
        return payload
    return payload if same else _json.dumps(sent)
