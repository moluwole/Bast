"""The REST door: routes generated from ActionSpecs.

Routing (everything under `/api`; `{id}` is the record id):

    list    GET    /api/{plural}                (query parameters are the input)
    get     GET    /api/{plural}/{id}
    create  POST   /api/{plural}                -> 201
    update  PATCH  /api/{plural}/{id}
    delete  DELETE /api/{plural}/{id}           -> 204, empty body
    action with a record parameter   POST /api/{plural}/{id}/{verb}
    action with `path`               POST /api{path}
    any other action                 POST /api/{name}

`{plural}` and `{name}` are kebab-cased (`order_items` -> `order-items`). `{id}` fills the first
record parameter (`<param>_id`); it must be a non-negative integer of at most 18 digits, or for a model
with a public id (`bast.models.ids`) that public id (an integer then names nothing); anything else is
`not_found` (a route never reveals what an id looks like). POST and PATCH take a JSON
object body (an empty body is `{}`); GET and DELETE take query parameters, each at most once. The
URL's id may not also be sent as input.

An action taking an `Upload` (see `bast.uploads`) caps its body at `REQUEST_UPLOAD_MAX_BYTES`
(413 `too_large`, on the `Content-Length` and while reading) and, with the `storage` feature, also
takes `multipart/form-data` (`bast.uploads.multipart`): its file parts are spooled and closed when
the request ends, whatever the outcome. Any content type but JSON (or none) and multipart is 415
`unsupported_media_type` there, and multipart is 415 on every other route. The 413 comes before the
caller is resolved (the body cannot be read past the cap); the 415, like any refused input, after it,
so a refused caller is refused first.

Every handler: `resolve_caller` (the installed caller steps) -> `run_served(..., via="rest")` (`run_action`
inside the action middleware, see `bast.middleware`), whose result is written as JSON inside the action's context (before its commit), all on one database session with the `database` feature (the caller lookup and the action in one
transaction, the audit entry in a second). For actions whose
policy is "public" the organization header is ignored (ruling R14): credentials are still
resolved, but the action runs in no organization. A `BastError` becomes the standard error body
and status; anything else is logged on the `bast.rest` logger and answered with a generic 500. With the
`cache` feature on, a `get` or `list` answer carries an ETag and Cache-Control and may be a 304
(`bast.cache.http`).
"""

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from types import NoneType, UnionType
from typing import Any, Final, Union, cast, get_args, get_origin

from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route

from bast import _json
from bast.actions import ActionSpec
from bast.body_limit import allow_body
from bast.doors import (
    audit_refused_caller,
    error_details,
    refuse_after_credentials,
    resolve_caller,
    retry_after,
    run_served,
    served,
    switch_hint,
)
from bast.errors import (
    AiUnavailable,
    BastError,
    Busy,
    ConfigurationError,
    FieldError,
    InvalidInput,
    RateLimitUnavailable,
    TooLarge,
    ROOT_FIELD,
    UnsupportedMediaType,
    logged,
    public_code,
    shown_name,
)
from bast.hooks import get_hooks
from bast.json_depth import too_deep, too_deep_message
from bast.serialization import renderer_of
from bast.settings import Settings
from bast.types import api_marker
from bast.uploads.multipart import INCOMPLETE_BODY, close_spools, parse_multipart
from bast.uploads.upload import SpooledPart, media_type

logger = logging.getLogger("bast.rest")

PREFIX: Final = "/api"
_BODY_METHODS: Final = frozenset({"POST", "PATCH"})
_INTERNAL_MESSAGE: Final = "Internal server error"


@dataclass(frozen=True)
class RestRoute:
    """Where one action is served."""

    method: str
    path: str
    spec: ActionSpec
    id_field: str | None
    """The input field the URL's `{id}` fills, when the path has one."""
    status: int = 200
    render: Callable[[object], bytes] | None = field(init=False, repr=False, compare=False)
    """How the result becomes the body: the declared return type's JSON (see `renderer_of`), built once
    per action; None for a 204, which has no body (the pipeline still checks a typed result)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "render", None if self.status == 204 else renderer_of(self.spec))


# --- planning -------------------------------------------------------------------------------------


def plan_routes(specs: Iterable[ActionSpec]) -> list[RestRoute]:
    """The route of every served (non-internal) spec; `ConfigurationError` if two of them could match
    the same request."""
    planned: list[RestRoute] = []
    for spec in served(specs):
        route = _route_for(spec)
        for other in planned:
            if other.method == route.method and _overlap(other.path, route.path):
                raise ConfigurationError(
                    f"REST route clash: {route.method} {route.path} ({route.spec.name}) and "
                    f"{other.method} {other.path} ({other.spec.name}){switch_hint(other.spec, route.spec)}"
                )
        planned.append(route)
    return planned


def _kebab(name: str) -> str:
    return name.replace("_", "-")


def _route_for(spec: ActionSpec) -> RestRoute:
    first = next(iter(spec.record_params), None)
    id_field = None if first is None else f"{first}_id"
    if spec.crud_op is not None:
        if spec.resource is None:
            raise ConfigurationError(f"CRUD action {spec.name} has no resource model")
        base = f"{PREFIX}/{_kebab(spec.resource.__bast__.plural)}"
        if spec.crud_op == "list":
            return RestRoute("GET", base, spec, None)
        if spec.crud_op == "create":
            return RestRoute("POST", base, spec, None, status=201)
        if id_field is None:
            raise ConfigurationError(f"CRUD action {spec.name} has no record parameter for its id")
        method, status = {"get": ("GET", 200), "update": ("PATCH", 200), "delete": ("DELETE", 204)}[spec.crud_op]
        return RestRoute(method, f"{base}/{{id}}", spec, id_field, status=status)
    if spec.path is not None:
        path = spec.path
        if not path.startswith("/") or path == "/" or "{" in path or "}" in path or "//" in path:
            raise ConfigurationError(
                f"Action {spec.name}: `path` must be a literal path like '/auth/login', got {path!r}"
            )
        return RestRoute("POST", f"{PREFIX}{path.rstrip('/')}", spec, None)
    if first is not None:
        model = spec.record_params[first]
        return RestRoute("POST", f"{PREFIX}/{_kebab(model.__bast__.plural)}/{{id}}/{spec.verb}", spec, id_field)
    return RestRoute("POST", f"{PREFIX}/{_kebab(spec.name)}", spec, None)


def _overlap(a: str, b: str) -> bool:
    """Could one request path match both templates? (`{id}` matches any one segment.)"""
    left, right = a.split("/"), b.split("/")
    return len(left) == len(right) and all(
        x == y or x.startswith("{") or y.startswith("{") for x, y in zip(left, right)
    )


# --- serving --------------------------------------------------------------------------------------


type Endpoint = Callable[[Request], Awaitable[Response]]


def build_routes(specs: Iterable[ActionSpec], settings: Settings) -> list[Route]:
    """Starlette routes for `specs`: one route per path, dispatching on the method."""
    by_path: dict[str, dict[str, RestRoute]] = {}
    for route in plan_routes(specs):
        by_path.setdefault(route.path, {})[route.method] = route
    return [
        Route(path, _endpoint(methods, settings), methods=sorted(methods)) for path, methods in by_path.items()
    ]


def _endpoint(methods: dict[str, RestRoute], settings: Settings) -> Endpoint:
    async def endpoint(request: Request) -> Response:
        method: str = request.scope["method"]  # `request.method`, without a property call per use
        return await handle(methods["GET" if method == "HEAD" else method], request, settings)

    return endpoint


async def handle(route: RestRoute, request: Request, settings: Settings) -> Response:
    """Run `route`'s action for `request` and answer with its JSON result or the error body.

    With the `database` feature the whole request runs in one request session (see
    `bast.hooks.SessionProvider.request`), closed before the response is returned.
    """
    provider = get_hooks().session
    body = _NO_BODY
    try:
        try:
            if request.scope["method"] in _BODY_METHODS:
                # Read before the request session takes a connection (ruling R1): a client that
                # sends its body slowly never holds one. Its input is refused only after the
                # caller, as before, so a refused caller is still refused before its input is
                # looked at, a content type the action does not take included; only a body over
                # the cap is refused here, since it cannot be read.
                body = await _read_body(route, request, settings)
            if provider is None:  # no database: no request session to open
                return await _handle(route, request, settings, body)
            async with provider.request(read_only=not route.spec.mutates):
                return await _handle(route, request, settings, body)
        except BastError as exc:
            return error_response(exc, action=route.spec.name)
        except ClientDisconnect:
            # The client left while sending its body: nobody reads the answer, and it is no error.
            logger.debug("Action %s: the client disconnected before its body was complete", route.spec.name)
            return json_response(error_body("bad_request", INCOMPLETE_BODY), 400)
        except Exception as exc:
            logger.exception(
                "Unhandled error in action %s", route.spec.name, extra=logged(exc, via="rest", action=route.spec.name)
            )
            return internal_error_response()
    finally:
        if body.spools:
            close_spools(body.spools)  # whatever the outcome: nothing spooled outlives the request


@dataclass
class _Body:
    """A POST or PATCH body, read before the request session opens."""

    raw: dict[str, Any] | None = None
    """The input of a multipart body (its file parts as `SpooledPart`s)."""
    data: bytes = b""
    """Any other body, parsed as a JSON object after the caller is resolved."""
    refused: BastError | None = None
    """Why the body was refused (invalid multipart, or a content type the action does not take),
    raised after the caller is resolved."""
    spools: list[SpooledPart] = field(default_factory=lambda: [])
    """Every spool made for the body: closed when the request ends."""


_NO_BODY: Final = _Body()
"""The body of a request that has none (GET, DELETE): shared, never changed."""


async def _read_body(route: RestRoute, request: Request, settings: Settings) -> _Body:
    """The body of `request`, capped (TooLarge) by the app's body cap (`bast.body_limit`): at
    `REQUEST_MAX_BYTES`, or for a multipart body on a route whose action takes an `Upload` at
    `REQUEST_UPLOAD_MAX_BYTES` (a JSON body there names its files by reference, so keeps the default).
    On an upload route it is JSON (or empty), or multipart with the `storage` feature on; elsewhere
    it is anything but multipart. A content type the route does not take is refused from the headers,
    the body never read (UnsupportedMediaType, raised after the caller is resolved)."""
    params = route.spec.upload_params
    content_type = request.headers.get("content-type", "")
    if not params:  # the common route: no media-type parse unless the body may be multipart
        if content_type.lstrip()[:10].lower() == "multipart/":
            return _Body(refused=UnsupportedMediaType())
        return _Body(data=await _receive_body(request))
    media = media_type(content_type)
    if media.startswith("multipart/") and "storage" in get_hooks().features:
        allow_body(request.scope, settings.request_upload_max_bytes)  # file bytes travel in this body
        try:
            raw, spools = await parse_multipart(
                request,
                max_bytes=settings.request_upload_max_bytes,
                max_json_depth=settings.request_max_json_depth,
                exact=route.spec.input_model if route.spec.takes_decimal else None,
                file_fields=frozenset(params),
                many=frozenset(name for name, param in params.items() if param.many),
                text_fields=_text_fields(route.spec),
            )
        except InvalidInput as exc:
            return _Body(refused=exc)
        return _Body(raw=raw, spools=spools)
    if media not in ("", "application/json"):
        return _Body(refused=UnsupportedMediaType())
    # JSON names its files by reference: it keeps REQUEST_MAX_BYTES, the app's body cap.
    return _Body(data=await _receive_body(request))


async def _receive_body(request: Request) -> bytes:
    """The whole body of `request`, as `Request.body()` reads it, without its async generator (`Request.stream`)
    on every request: the same messages taken in the same order (each still counted by the app's body cap, which
    is the `receive` the request holds), messages other than `http.request` skipped, ClientDisconnect on
    `http.disconnect`. Only REST's own body read uses it, once per request; a body already read (cached on the
    request by `Request.body()`) is returned as it is, and once read it is cached there too.

    It keeps Starlette's own bookkeeping (`Request.stream`'s private fields, pinned by tests/test_hot_path.py): a
    stream already consumed without a cached body is a RuntimeError, as there; once read, the stream is consumed
    and `body()`, `json()` and `stream()` replay the cached bytes; a disconnect marks the request disconnected."""
    cached: bytes | None = getattr(request, "_body", None)
    if cached is not None:
        return cached
    if request._stream_consumed:  # pyright: ignore[reportPrivateUsage]
        raise RuntimeError("Stream consumed")
    receive = request.receive
    chunks: list[bytes] = []
    while True:
        message = await receive()
        kind = message["type"]
        if kind == "http.request":
            chunk: bytes = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break
        elif kind == "http.disconnect":
            request._is_disconnected = True  # pyright: ignore[reportPrivateUsage]
            raise ClientDisconnect()
    body = chunks[0] if len(chunks) == 1 else b"".join(chunks)
    request._stream_consumed = True  # pyright: ignore[reportPrivateUsage]
    request._body = body  # pyright: ignore[reportPrivateUsage]  # what `Request.body()` returns from now on
    return body


def _optional_id(annotation: Any) -> bool:
    """Whether `annotation` is `Id | None`, a limit beside the `Id` or not (`Annotated[Id, Field(...)] | None`). An `Id`
    that is not optional needs no test: Pydantic keeps its marker apart, and the annotation is `str`."""
    if get_origin(annotation) not in (Union, UnionType):
        return False
    given = [arg for arg in get_args(annotation) if arg is not NoneType]
    marker = api_marker(given[0]) if len(given) == 1 else None
    return marker is not None and marker.kind == "id"


def _text_fields(spec: ActionSpec) -> frozenset[str]:
    """The inputs of `spec` typed `str`, `str | None`, or an `Id` (optional or not): a multipart form value for one
    is kept as the string sent, never JSON-decoded (`"123"` stays a string)."""
    return frozenset(
        name
        for name, info in spec.input_model.model_fields.items()
        if info.annotation is str
        or (get_origin(info.annotation) in (Union, UnionType) and set(get_args(info.annotation)) == {str, NoneType})
        or _optional_id(info.annotation)
    )


_READ_METHODS: Final = frozenset({"GET", "HEAD"})
"""The methods of the `get` and `list` routes: answered with an ETag and Cache-Control with the cache on."""


async def _handle(route: RestRoute, request: Request, settings: Settings, received: _Body) -> Response:
    try:
        record_id = _record_id(route, request)
        headers = request.headers
        method: str = request.scope["method"]
        raw: dict[str, Any] | None = None
        try:
            # The caller is resolved from the input, so it is read first (already within the body cap and the
            # JSON depth limit); a refusal of it still waits for the credentials to be checked.
            if route.spec.organization_argument is not None:
                try:
                    raw = _read_input(route, request, method, record_id, received, settings.request_max_json_depth)
                except BastError as exc:
                    await refuse_after_credentials(route.spec, headers, settings, exc)
            caller = await resolve_caller(route.spec, headers, settings, raw_input=raw)
        except BastError as exc:
            await audit_refused_caller(route.spec, headers, settings, exc, "rest", raw_input=raw, client=request.client.host if request.client else None)
            raise
        if raw is None:
            raw = _read_input(route, request, method, record_id, received, settings.request_max_json_depth)
        client = request.client
        # The JSON is written inside the action's context, before its commit is awaited: the
        # records it was made from are not kept alive across that round trip.
        body = await run_served(
            route.spec, raw, caller, via="rest", headers=headers,
            client=client.host if client else None,
            render=route.render,
        )
        if route.status == 204:
            return Response(status_code=204)
        if method in _READ_METHODS and get_hooks().cache is not None:
            from bast.cache.http import answer  # the cache feature's module: loaded only with it on

            return answer(request, body, route.spec.cached, settings)
        return Response(body, status_code=route.status, media_type="application/json")
    except BastError as exc:
        return error_response(exc, action=route.spec.name)
    except Exception as exc:
        logger.exception(
            "Unhandled error in action %s", route.spec.name, extra=logged(exc, via="rest", action=route.spec.name)
        )
        return internal_error_response()


def _record_id(route: RestRoute, request: Request) -> Any:
    """The URL's `{id}` as the record parameter's model names its records (`bast.models.ids.parse_path_id`:
    its public id, or a primary key of 1-18 digits); `NotFound` for anything else."""
    if route.id_field is None:
        return None
    from bast.models.ids import parse_path_id  # a route with an id has a record parameter: models are loaded

    first = next(iter(route.spec.record_params))
    return parse_path_id(route.spec.record_params[first], cast(str, request.path_params.get("id", "")))


def _read_input(  # noqa: PLR0917
    route: RestRoute, request: Request, method: str, record_id: Any, received: _Body, max_json_depth: int
) -> dict[str, Any]:
    raw: dict[str, Any]
    if method in _BODY_METHODS:
        if received.refused is not None:
            raise received.refused
        raw = (
            received.raw
            if received.raw is not None
            else _json_object(
                received.data, max_json_depth, exact=route.spec.input_model if route.spec.takes_decimal else None
            )
        )
    else:
        raw = {}
        for key, value in request.query_params.multi_items():
            if key in raw:  # the caller chose the key: named only when it is a name (`shown_name`)
                label, at = (f"Query parameter {key!r}", key) if shown_name(key) else ("A query parameter", ROOT_FIELD)
                raise InvalidInput(f"{label} was sent more than once", details={at: FieldError(code="sent_more_than_once", message="Sent more than once")})
            raw[key] = value
    if route.id_field is not None:
        if route.id_field in raw:
            raise InvalidInput(
                f"{route.id_field} is given by the URL and may not be sent again",
                details={route.id_field: FieldError(code="given_by_url", message="Given by the URL")},
            )
        raw[route.id_field] = record_id
    return raw


def _json_object(body: bytes, max_depth: int, *, exact: type[BaseModel] | None = None) -> dict[str, Any]:
    """The JSON object `body` holds; with `exact`, the input model of an action whose input holds a `Decimal`, each
    number with a fraction is read from its text into what that model reads there (`bast._json.exact_input`), so a
    decimal sent as a number is read exactly and never through a float."""
    if not body.strip():
        return {}
    if too_deep(body, max_depth):  # before the decode, and before anything after it recurses on the value
        raise InvalidInput(too_deep_message(max_depth))
    parsed: object = None
    invalid = costly = False
    try:
        parsed = _json.loads(body, exact_fractions=exact is not None)
        if exact is not None and isinstance(parsed, dict):
            parsed = _json.exact_input(exact, parsed)  # too costly past `_KEEP_MOST` numbers validation sees
    except _json.JSONTooCostly:
        costly = True
    except _json.JSONDecodeError:
        invalid = True
    if costly:  # raised outside the `except`, so the exception has no __context__ (the body)
        raise InvalidInput(_json.TOO_COSTLY_MESSAGE)
    if invalid:
        raise InvalidInput("The request body is not valid JSON")
    if not isinstance(parsed, dict):
        raise InvalidInput("The request body must be a JSON object")
    return cast(dict[str, Any], parsed)


# --- responses ------------------------------------------------------------------------------------


def json_response(content: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    """`content` (already plain JSON values) encoded as JSON (`bast._json`)."""
    return Response(_json.dumps(content), status_code=status, headers=headers, media_type="application/json")


def error_body(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": public_code(code), "message": message, "details": details}}


def error_response(exc: BastError, *, action: str | None = None) -> Response:
    """The standard error body for `exc`. Server-side errors never show their message; Busy (a lock wait that
    timed out, or a rate-limit store outage) is answered as it is, 503, and logged without a traceback. Any
    error with an int `retry_after` (Busy, RateLimited) also carries a `Retry-After` header."""
    wait = retry_after(exc)
    headers = {"Retry-After": str(wait)} if wait is not None else None
    if isinstance(exc, Busy):
        # The limiter logs a store outage itself, once a minute; `bast.ai` logs a model outage itself.
        if not isinstance(exc, RateLimitUnavailable | AiUnavailable):
            logger.warning("Action %s: the database was busy (a lock wait or a statement timed out); answered 503", action)
        return json_response(error_body(exc.code, exc.message), exc.status, headers)
    if exc.status >= 500:
        extra = logged(exc) if action is None else logged(exc, via="rest", action=action)
        logger.error("Server error in action %s", action, exc_info=exc, extra=extra)
        return internal_error_response()
    return json_response(error_body(exc.code, exc.message, error_details(exc)), exc.status, headers)


def internal_error_response() -> Response:
    return json_response(error_body("internal_error", _INTERNAL_MESSAGE), 500)


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """Starlette's own 404 (no route) and 405 (wrong method) in the standard error body."""
    status = exc.status_code if isinstance(exc, HTTPException) else 500
    headers = exc.headers if isinstance(exc, HTTPException) else None
    if status == 404:
        return json_response(error_body("not_found", "Not found"), 404)
    if status == 405:
        return json_response(error_body("method_not_allowed", "Method not allowed"), 405, dict(headers or {}))
    if status >= 500:
        return internal_error_response()
    return json_response(error_body("bad_request", "Bad request"), status)


async def too_large_handler(request: Request, exc: Exception) -> Response:
    """A body over its cap (`bast.body_limit`) that a route outside the doors let escape: 413 `too_large`."""
    assert isinstance(exc, TooLarge)
    return error_response(exc)


async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    """Last resort for errors outside an action handler: logged, never shown. A body over its cap read
    by app middleware (outside Starlette's exception handlers) is still 413 `too_large`, not logged."""
    if isinstance(exc, TooLarge):
        return error_response(exc)
    logger.error("Unhandled error", exc_info=exc)
    return internal_error_response()

