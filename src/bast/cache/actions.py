"""Action results cached behind the policy: what the pipeline runs instead of `handle` for an action declared
`cached` (see `bast.cache.Cached`).

The pipeline has already validated the input, loaded the record parameters in the context's organization and
checked the policy: a cached answer never skips either. The entry is keyed by the action, a digest of its
validated input, the organization and the caller (actor type, id and roles):

    o:{org}:c:{caller}:r:{action}:{input digest}:{form}

What is cached is what the door gets, so a hit and a miss answer alike:

- `json`, for a door that renders with `bast.serialization.dumps` (REST, MCP): the rendered bytes;
- `value`, for a door that renders nothing (GraphQL, `run_action` from code) when the result holds no
  records: its JSON form (`to_jsonable`). GraphQL builds a record's relation fields from the live record, so a
  result typed with a Model or Page is not cached there: the action simply runs.

Any other `render` runs the action uncached. Only a result is cached, never an error.
"""

import typing
from collections.abc import Awaitable, Callable
from typing import Any, Final

import orjson
from pydantic import BaseModel

from bast._context import Context
from bast._lazy import is_model_class
from bast.actions import ActionSpec
from bast.cache.api import encode_value
from bast.cache.runtime import CacheRuntime, Where
from bast.serialization import dumps

type Produce = Callable[[], Awaitable[Any]]

_holds_records: dict[int, tuple[ActionSpec, bool]] = {}


def holds_records(spec: ActionSpec) -> bool:
    """Whether the action's return type mentions a Model or a Page (computed once per spec)."""
    known = _holds_records.get(id(spec))
    if known is not None and known[0] is spec:
        return known[1]
    found = _mentions_records(spec.output_type, set())
    _holds_records[id(spec)] = (spec, found)
    return found


def _mentions_records(tp: Any, seen: set[int]) -> bool:
    if id(tp) in seen:
        return False
    seen.add(id(tp))
    if is_model_class(tp):
        return True
    origin = typing.get_origin(tp)
    if origin is not None and getattr(origin, "__name__", "") == "Page" and origin.__module__ == "bast.models.query":
        return True
    if isinstance(tp, type) and tp.__name__ == "Page" and tp.__module__ == "bast.models.query":
        return True
    return any(_mentions_records(arg, seen) for arg in typing.get_args(tp))


FORM_JSON: Final = "json"
FORM_VALUE: Final = "value"


def form_for(spec: ActionSpec, render: Callable[[Any], Any] | None) -> str | None:
    """Which form of the result to cache for this call, or None to run it uncached."""
    if render is dumps:
        return FORM_JSON
    if render is None and not holds_records(spec):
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
    inputs = orjson.dumps(validated.model_dump(mode="json"), option=orjson.OPT_SORT_KEYS).decode()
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

    async def produce_value() -> tuple[bytes, Any]:
        return encode_value(await call())

    return await runtime.remember(where, key, tag_keys, cached.ttl, produce_value, orjson.loads)
