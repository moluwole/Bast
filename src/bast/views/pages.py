"""The page door: server-rendered pages whose only data comes from actions run through the pipeline.

    from bast.views import Page, form, page

    @page("/orders/{order_id:int}")
    async def show_order(page: Page, order_id: int):
        order = await page.run("get_order", order_id=order_id)
        return await page.render("orders/show.html", order=order)

    @form("/orders/{order_id:int}/approve")
    async def approve_order(page: Page, order_id: int):
        await page.run("approve_order", order_id=order_id, note=page.form.get("note"))
        return page.redirect(f"/orders/{order_id}")

`page` registers a GET handler (HEAD too), `form` a POST one, when the module is imported (list it in the app's
`modules`). The handler gets a `Page` and the path's parameters, and returns `page.render(...)` or
`page.redirect(...)`.

**Data.** `page.run(action, **inputs)` is the only data access: it runs a served action (by name or class) with
`run_served(..., via="page")`, so action middleware, rate limits, policy, tenancy and audit apply exactly as on
REST. An internal action is refused. A `page` (GET) handler may not run a mutating action (`ConfigurationError`, a
500): a GET is not CSRF-checked and must not change anything. The result reaches the template as REST shows it
(`bast.serialization.to_python`: the model's output fields, never a hidden one), with dates and decimals kept; a
typed result (a Pydantic model, dataclass or TypedDict in the return annotation) is checked against its declared
type and reaches it in that shape only, each record it holds as its output fields
(`bast.serialization.TemplateRenderer`).
No context is open in a handler, so a model query there raises, as anywhere outside a context.

**Who is calling.** The session cookie alone (`bast.views.sessions.resolve`): a page never reads
`Authorization`, `X-API-Key` or the organization header, and the action middleware never sees them nor the
cookie.

**Posts.** Before a `form` handler runs: a body over `VIEWS_FORM_MAX_BYTES` is 413; a content type other than
`application/x-www-form-urlencoded` is 415; a request a browser marks as cross-site is refused (`bast.csrf`, unless
`CSRF_PROTECTION=false`); and the CSRF token (`_csrf` form field or `X-CSRF-Token` header) must match the session's
secret, or for an anonymous visitor the CSRF cookie's (403 otherwise). A post whose session cookie has ended is sent
to the sign-in page instead (nothing runs).

**Errors** escaping a handler become an HTML page, `errors/<status>.html` from the app's templates, else the
built-in `bast/error.html`: `Unauthenticated` is a 303 to `SIGN_IN_PATH` (with `?next=` for a GET), `PolicyDenied`
403, `NotFound` 404, `InvalidInput` 422, `RateLimited` 429 with `Retry-After`, `Busy` 503. A client error shows its
message (escaped); a server error never shows anything, and is logged. With `DEBUG` on, a template or server error
shows its class and message (escaped), never source or settings.

**Headers** on every page: `Content-Security-Policy` (`VIEWS_CSP`), `X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, and `Cache-Control: no-store` when a user is signed in or
a cookie is set.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from urllib.parse import parse_qsl, quote

from markupsafe import Markup, escape
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route, compile_path

from bast._annotations import signature
from bast._context import Actor, caller_lookup
from bast.actions import ActionSpec
from bast.doors import API_KEY_HEADER, is_public, run_served
from bast.errors import (
    BastError,
    Busy,
    ConfigurationError,
    InvalidInput,
    PolicyDenied,
    RateLimited,
    Unauthenticated,
    logged,
)
from bast.hooks import Caller, get_hooks
from bast.serialization import template_renderer_of, to_python
from bast.settings import Settings
from bast.views.engine import TEXT_SUFFIX
from bast.views.cookies import (
    Resolved,
    SignedInUser,
    cookie_header,
    is_secret_shape,
    mask,
    new_secret,
    token_matches,
)

if TYPE_CHECKING:
    from bast.views.runtime import ViewsRuntime

logger = logging.getLogger("bast.views")

CSRF_FIELD: Final = "_csrf"
CSRF_HEADER: Final = "x-csrf-token"
FORM_MEDIA_TYPE: Final = "application/x-www-form-urlencoded"
MAX_FORM_FIELDS: Final = 1000
_SERVER_ERROR: Final = "Something went wrong on our side."
_CSRF_REFUSED: Final = "This form has expired or did not come from this site. Go back, reload the page and try again."


class Handler(Protocol):
    def __call__(self, page: "Page", /, **path_params: Any) -> Awaitable["PageResponse"]: ...


@dataclass(frozen=True)
class PageSpec:
    """One registered page route."""

    path: str
    method: Literal["GET", "POST"]
    handler: Callable[..., Awaitable[Any]]
    builtin: bool = False
    """A route of the feature's own (sign-in, sign-out, ...): its handler may run the page door's own actions."""

    @property
    def name(self) -> str:
        return f"{self.handler.__module__}.{self.handler.__qualname__}"


registry: dict[tuple[str, str], PageSpec] = {}
"""Every page route registered by import, by (method, path)."""


def _register(path: str, method: Literal["GET", "POST"], handler: Callable[..., Awaitable[Any]], builtin: bool) -> None:
    if not isinstance(path, str) or not path.startswith("/") or "//" in path:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"Page {handler.__qualname__}: the path must start with '/', got {path!r}")
    if not inspect.iscoroutinefunction(handler):
        raise ConfigurationError(f"Page {handler.__qualname__}: the handler must be an `async def` function")
    _, _, params = compile_path(path)
    parameters = signature(handler).parameters
    names = list(parameters)
    if not names:
        raise ConfigurationError(f"Page {handler.__qualname__}: the handler takes the Page as its first parameter")
    accepts_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    missing = [name for name in params if name not in names[1:] and not accepts_any]
    if missing:
        raise ConfigurationError(
            f"Page {handler.__qualname__}: the handler must take the path parameter(s) {', '.join(missing)}"
        )
    key = (method, path)
    existing = registry.get(key)
    if existing is not None and existing.handler is not handler:
        raise ConfigurationError(f"Page route clash: {method} {path} ({existing.name} and {handler.__module__}.{handler.__qualname__})")
    registry[key] = PageSpec(path=path, method=method, handler=handler, builtin=builtin)


def page[F: Callable[..., Awaitable[Any]]](path: str) -> Callable[[F], F]:
    """Register the decorated `async def handler(page, **path_params)` as the GET (and HEAD) page at `path`
    (Starlette path syntax: `/orders/{order_id:int}`)."""

    def decorate(handler: F) -> F:
        _register(path, "GET", handler, builtin=False)
        return handler

    return decorate


def form[F: Callable[..., Awaitable[Any]]](path: str) -> Callable[[F], F]:
    """Register the decorated `async def handler(page, **path_params)` as the POST form handler at `path`; it is
    CSRF-checked before it runs, and may run mutating actions."""

    def decorate(handler: F) -> F:
        _register(path, "POST", handler, builtin=False)
        return handler

    return decorate


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the page registry afterwards (tests)."""
    saved = dict(registry)
    try:
        yield
    finally:
        registry.clear()
        registry.update(saved)


# --- responses ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rendered:
    """A rendered template, as `Page.render` returns it."""

    body: str
    status: int = 200
    media_type: str = "text/html"


@dataclass(frozen=True)
class Redirect:
    """A 303 to a local path, as `Page.redirect` returns it."""

    location: str


type PageResponse = Rendered | Redirect


def local_path(location: object) -> str | None:
    """`location` if it is a path on this site (`/...`, not `//host` nor `/\\host`, no control characters); None
    otherwise."""
    if not isinstance(location, str) or not location.startswith("/") or location.startswith(("//", "/\\")):
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in location) or "\\" in location:
        return None
    return location


class Values(Mapping[str, str]):
    """Query or form values: `values["name"]` and `.get()` give the first value sent; `.getlist(name)` every one."""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        self._pairs = list(pairs)
        first: dict[str, str] = {}
        for key, value in self._pairs:
            first.setdefault(key, value)
        self._first = first

    def __getitem__(self, key: str) -> str:
        return self._first[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._first)

    def __len__(self) -> int:
        return len(self._first)

    def getlist(self, key: str) -> list[str]:
        """Every value sent for `key`, in order (an empty list when there is none)."""
        return [value for name, value in self._pairs if name == key]


# --- the Page ----------------------------------------------------------------------------------------------------


@dataclass
class _State:
    """A page request's state the door reads back once the handler has returned."""

    cookies: list[str] = field(default_factory=lambda: [])
    anonymous_csrf: str | None = None
    """The anonymous visitor's CSRF secret (from the cookie, or new: then the cookie is set)."""
    set_anonymous_csrf: bool = False
    signed_in: bool = False


class Page:
    """What a page handler gets: the request's values, who is calling, and the only way to data (`run`)."""

    def __init__(
        self,
        *,
        spec: PageSpec,
        request: Request,
        runtime: "ViewsRuntime",
        settings: Settings,
        resolved: Resolved,
        form: Values,
        query: Values,
        door: "PageDoor",
    ) -> None:
        self._spec = spec
        self._request = request
        self._runtime = runtime
        self._settings = settings
        self._resolved = resolved
        self._door = door
        self._state = _State(signed_in=resolved.session is not None)
        self.form = form
        """The posted form's values (`form` handlers; empty for a `page`)."""
        self.query = query
        """The query string's values."""

    @property
    def method(self) -> str:
        return self._spec.method

    @property
    def path(self) -> str:
        """The request's path (without the query string)."""
        return self._request.url.path

    @property
    def user(self) -> SignedInUser | None:
        """The signed-in user, or None for an anonymous visitor."""
        return self._resolved.user

    @property
    def actor(self) -> Actor:
        """Who actions run as (anonymous when nobody is signed in)."""
        return self._resolved.caller.actor

    @property
    def organization_id(self) -> int | None:
        """The organization actions run in (with `organizations`): the signed-in session's."""
        return self._resolved.caller.organization_id

    async def run(self, action: str | type, /, **inputs: Any) -> Any:
        """Run the served action `action` (its name, or its class) with `inputs`, through the pipeline, as the
        signed-in user (or anonymously); return its result as its template sees it. Errors are raised as on any
        door (`NotFound`, `PolicyDenied`, `InvalidInput`, ...): a handler may catch them, or let the door answer."""
        spec = self._door.find(action, builtin=False)
        return await self._run(spec, inputs, template_renderer_of(spec))

    async def _run(
        self, spec: ActionSpec, inputs: Mapping[str, Any], render: Callable[[Any], Any] = to_python
    ) -> Any:
        if spec.mutates and self._spec.method == "GET":
            raise ConfigurationError(
                f"Page {self._spec.name} (GET) may not run the mutating action {spec.name}: use a @form handler"
            )
        caller = self._resolved.caller
        if is_public(spec):
            caller = Caller(caller.actor, None)
        return await run_served(
            spec,
            dict(inputs),
            caller,
            via="page",
            headers=self._door.action_headers(self._request.headers),
            client=self._request.client.host if self._request.client else None,
            render=render,
        )

    async def render(self, template: str, /, *, status: int = 200, **context: Any) -> Rendered:
        """The template `template` rendered with `context`, plus `current_user`, `csrf_token()` and
        `csrf_field()`; a `*.txt` template is plain text."""
        values = {**context, "current_user": self.user, "csrf_token": self.csrf_token, "csrf_field": self.csrf_field}
        body = await self._runtime.templates.render(template, values)
        media_type = "text/plain" if template.endswith(TEXT_SUFFIX) else "text/html"
        return Rendered(body, status, media_type)

    def redirect(self, location: str, /) -> Redirect:
        """A 303 to `location`, a path on this site (`ValueError` for anything else: an open redirect)."""
        checked = local_path(location)
        if checked is None:
            raise ValueError(f"page.redirect takes a path on this site, starting with a single '/': {location!r}")
        return Redirect(checked)

    def csrf_token(self) -> str:
        """A CSRF token for a form on this page (a new mask of the session's secret each time)."""
        session = self._resolved.session
        if session is not None:
            return mask(session.csrf_secret)
        state = self._state
        secret = state.anonymous_csrf
        if secret is None:
            presented = self._request.cookies.get(self._runtime.cookies.csrf)
            if presented is not None and is_secret_shape(presented):
                secret = presented
            else:
                secret = new_secret()
                state.set_anonymous_csrf = True
            state.anonymous_csrf = secret
        return mask(secret)

    def csrf_field(self) -> Markup:
        """The hidden form field carrying `csrf_token()`."""
        return Markup('<input type="hidden" name="{}" value="{}">').format(CSRF_FIELD, self.csrf_token())


# --- the door ----------------------------------------------------------------------------------------------------


_DROPPED_HEADERS: Final = frozenset({"cookie", "authorization", API_KEY_HEADER})


class PageDoor:
    """Serves the registered pages (built by the `views` feature)."""

    def __init__(
        self, runtime: "ViewsRuntime", settings: Settings, served: Iterable[ActionSpec], own: Iterable[ActionSpec]
    ) -> None:
        self._runtime = runtime
        self._settings = settings
        self._served = {spec.name: spec for spec in served}
        self._own = {spec.name: spec for spec in own}
        self._dropped = _DROPPED_HEADERS | {settings.organization_header.lower()}

    def find(self, action: str | type, *, builtin: bool) -> ActionSpec:
        """The served action named `action` (or whose class it is); with `builtin`, the door's own actions too."""
        pools = (self._served, self._own) if builtin else (self._served,)
        for pool in pools:
            if isinstance(action, str):
                spec = pool.get(action)
                if spec is not None:
                    return spec
            else:
                for spec in pool.values():
                    # A built-in's class finds the app's `override=True` of it, served in its place.
                    if spec.action_cls is action or (spec.overrides is not None and spec.overrides.action_cls is action):
                        return spec
        name = action if isinstance(action, str) else getattr(action, "__qualname__", repr(action))
        raise ConfigurationError(f"page.run: no served action {name!r} (internal actions are never run by a page)")

    def action_headers(self, headers: Headers) -> Headers:
        """The request headers the action middleware sees: without the cookie, credentials and organization header
        (a page never reads them)."""
        return Headers(raw=[(key, value) for key, value in headers.raw if key.lower().decode("latin-1") not in self._dropped])

    def routes(self, specs: Iterable[PageSpec]) -> list[Route]:
        by_path: dict[str, dict[str, PageSpec]] = {}
        for spec in specs:
            by_path.setdefault(spec.path, {})[spec.method] = spec
        return [Route(path, self._endpoint(methods), methods=sorted(methods)) for path, methods in by_path.items()]

    def _endpoint(self, methods: dict[str, PageSpec]) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            method = "GET" if request.method == "HEAD" else request.method
            return await self.handle(methods[method], request)

        return endpoint

    async def handle(self, spec: PageSpec, request: Request) -> Response:
        """Answer one page request (see the module docstring)."""
        settings = self._settings
        provider = get_hooks().session
        session: AbstractAsyncContextManager[None] = nullcontext() if provider is None else provider.request()
        resolved: Resolved | None = None
        page: Page | None = None
        try:
            form = Values()
            if spec.method == "POST":
                form = await self._read_form(request)
            async with session:
                resolved = await self._resolve(request)
                if spec.method == "POST":
                    refusal = self._refuse_post(spec, request, resolved, form)
                    if refusal is not None:
                        return self._finish(refusal, resolved, None)
                page = self._page(spec, request, resolved, form)
                outcome = await spec.handler(page, **request.path_params)
                if not isinstance(outcome, Rendered | Redirect):
                    raise TypeError(
                        f"Page {spec.name} returned {type(outcome).__name__}: return page.render(...) or page.redirect(...)"
                    )
                return self._finish(self._response(outcome), resolved, page)
        except BastError as exc:
            return self._finish(await self._error(exc, spec, request, page), resolved, page)
        except ClientDisconnect:
            return Response(status_code=400)
        except Exception as exc:
            logger.exception("Unhandled error in page %s", spec.name, extra=logged(exc, via="page"))
            return self._finish(await self._error_page(500, _SERVER_ERROR, page, debug_error=exc), resolved, page)
        finally:
            if resolved is not None and (resolved.ended is not None or resolved.session is not None):
                try:
                    from bast.views.sessions import after_request

                    await after_request(resolved, settings)
                except Exception:
                    logger.exception("Page %s: updating the session failed", spec.name)

    async def _resolve(self, request: Request) -> Resolved:
        if self._runtime.sessions is None:
            return Resolved(Caller())
        from bast.views.sessions import resolve

        cookie = request.cookies.get(self._runtime.cookies.session)
        async with caller_lookup():
            return await resolve(cookie, self._settings)

    def _page(self, spec: PageSpec, request: Request, resolved: Resolved, form: Values) -> Page:
        query = Values(request.query_params.multi_items())
        page_class = _builtin_page_class() if spec.builtin else Page
        return page_class(
            spec=spec,
            request=request,
            runtime=self._runtime,
            settings=self._settings,
            resolved=resolved,
            form=form,
            query=query,
            door=self,
        )

    async def _read_form(self, request: Request) -> Values:
        """The posted form (see the module docstring for the 413 and 415)."""
        limit = self._settings.views_form_max_bytes
        content_type = request.headers.get("content-type", "")
        media = content_type.split(";", 1)[0].strip().lower()
        length = request.headers.get("content-length")
        if length is not None and length.isdigit() and int(length) > limit:
            raise _TooLarge()
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise _TooLarge()
        if not body:
            return Values()
        if media != FORM_MEDIA_TYPE:
            raise _UnsupportedForm()
        pairs: list[tuple[str, str]] | None = None
        try:
            text = bytes(body).decode("utf-8")
            pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=False, max_num_fields=MAX_FORM_FIELDS)
        except (UnicodeDecodeError, ValueError):
            pass
        # Raised outside the `except`: no __context__ or __cause__ (the whole form body).
        # tests/views/test_exception_context.py checks it.
        if pairs is None:
            raise InvalidInput("The form could not be read")
        return Values(pairs)

    def _refuse_post(self, spec: PageSpec, request: Request, resolved: Resolved, form: Values) -> Response | None:
        """Why a post may not run (a response), or None (see the module docstring)."""
        cross_site = self._runtime.cross_site
        if cross_site is not None:
            from bast.csrf import cross_site_allowed

            if not cross_site_allowed(request.scope, cross_site):
                logger.info("Cross-site page post refused: %s %s", request.method, request.url.path[:200])
                return _plain_refusal()
        if resolved.clear_cookie and not spec.builtin:
            # The session ended (expired, signed out elsewhere): sign in again; nothing runs.
            return Response(status_code=303, headers={"Location": self._settings.sign_in_path})
        token = form.get(CSRF_FIELD) or request.headers.get(CSRF_HEADER)
        secret = resolved.session.csrf_secret if resolved.session is not None else None
        if secret is None:
            presented = request.cookies.get(self._runtime.cookies.csrf)
            secret = presented if is_secret_shape(presented) else None
        if not token_matches(token, secret):
            logger.info("Page post refused (CSRF token missing or wrong): %s", request.url.path[:200])
            return _plain_refusal()
        return None

    def _response(self, outcome: PageResponse) -> Response:
        if isinstance(outcome, Redirect):
            return Response(status_code=303, headers={"Location": outcome.location})
        return Response(outcome.body, status_code=outcome.status, media_type=outcome.media_type)

    def _finish(self, response: Response, resolved: Resolved | None, page: Page | None) -> Response:
        """`response` with the page headers and the cookies the request set or cleared."""
        cookies = self._runtime.cookies
        set_cookies: list[str] = []
        if resolved is not None and resolved.clear_cookie:
            set_cookies.append(cookie_header(cookies.session, "", secure=cookies.secure, clear=True))
        signed_in = resolved is not None and resolved.session is not None
        if page is not None:
            state = page._state  # pyright: ignore[reportPrivateUsage]
            set_cookies.extend(state.cookies)
            signed_in = signed_in or state.signed_in
            if state.set_anonymous_csrf and state.anonymous_csrf is not None:
                set_cookies.append(cookie_header(cookies.csrf, state.anonymous_csrf, secure=cookies.secure))
        # One Set-Cookie per name, the last word winning (a stale cookie cleared, then a new session set: only the
        # new one), and none the response already carries.
        by_name: dict[str, str] = {}
        for value in (*response.headers.getlist("set-cookie"), *set_cookies):
            by_name.pop(value.split("=", 1)[0], None)
            by_name[value.split("=", 1)[0]] = value
        del response.headers["set-cookie"]
        for value in by_name.values():
            response.headers.append("set-cookie", value)
        headers = response.headers
        headers["content-security-policy"] = self._settings.views_csp
        headers["x-content-type-options"] = "nosniff"
        headers["x-frame-options"] = "DENY"
        headers["referrer-policy"] = "same-origin"
        if signed_in or set_cookies:
            headers["cache-control"] = "no-store"
        return response

    async def _error(self, exc: BastError, spec: PageSpec, request: Request, page: Page | None) -> Response:
        anonymous = page is None or page.user is None
        if self._runtime.sessions is not None and (
            isinstance(exc, Unauthenticated) or (isinstance(exc, PolicyDenied) and anonymous)
        ):
            # Nobody is signed in and the action wants someone: the sign-in page, then back here.
            location = self._settings.sign_in_path
            if spec.method == "GET":
                target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                location = f"{location}?next={quote(target, safe='')}"
            return Response(status_code=303, headers={"Location": location})
        if isinstance(exc, _TooLarge | _UnsupportedForm):
            return await self._error_page(exc.status, exc.message, page)
        if exc.status >= 500 and not isinstance(exc, Busy):
            logger.error("Server error in page %s", spec.name, exc_info=exc, extra=logged(exc, via="page"))
            return await self._error_page(500, _SERVER_ERROR, page, debug_error=exc)
        response = await self._error_page(exc.status, exc.message, page)
        if isinstance(exc, RateLimited | Busy):
            wait = getattr(exc, "retry_after", None)
            if isinstance(wait, int) and not isinstance(wait, bool):
                response.headers["retry-after"] = str(wait)
        return response

    async def _error_page(
        self, status: int, message: str, page: Page | None, *, debug_error: BaseException | None = None
    ) -> Response:
        """The HTML error page for `status`: `errors/<status>.html` from the app, else `bast/error.html`."""
        detail = None
        if debug_error is not None and self._settings.debug:
            detail = f"{type(debug_error).__name__}: {debug_error}"
        templates = self._runtime.templates
        context: dict[str, Any] = {
            "status": status,
            "message": message,
            "detail": detail,
            "current_user": None if page is None else page.user,
        }
        name = f"errors/{status}.html"
        try:
            if not templates.exists(name):
                name = "bast/error.html"
            body = await templates.render(name, context)
        except Exception:
            logger.exception("The error page %s could not be rendered", name)
            text = f"<!doctype html><title>{status}</title><p>{escape(message)}</p>"
            return Response(text, status_code=status, media_type="text/html")
        return Response(body, status_code=status, media_type="text/html")


class _TooLarge(BastError):
    status = 413
    code = "too_large"

    def __init__(self) -> None:
        super().__init__("The form is too large")


class _UnsupportedForm(BastError):
    status = 415
    code = "unsupported_media_type"

    def __init__(self) -> None:
        super().__init__("A page form must be sent as application/x-www-form-urlencoded")


def _plain_refusal() -> Response:
    return Response(
        f"<!doctype html><title>Forbidden</title><p>{escape(_CSRF_REFUSED)}</p>", status_code=403, media_type="text/html"
    )


def _builtin_page_class() -> type[Page]:
    from bast.views.signin import BuiltinPage

    return BuiltinPage


__all__ = [
    "CSRF_FIELD",
    "CSRF_HEADER",
    "Page",
    "PageDoor",
    "PageSpec",
    "Redirect",
    "Rendered",
    "Values",
    "form",
    "local_path",
    "page",
    "registry",
]
