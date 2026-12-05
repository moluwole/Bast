"""`TestClient`: an app with its lifespan running, its actions called through any door, and raw HTTP onto it."""

from collections.abc import Mapping
from contextlib import AsyncExitStack
from itertools import count
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from bast._context import Actor, system
from bast.testing.doors import (
    call_graphql,
    call_internal,
    call_rest,
    call_tool,
    door_refusal,
    find_spec,
    list_tools,
    no_mcp,
    post_graphql,
    rest_routes,
)
from bast.testing.lifespan import running
from bast.testing.result import ALL_DOORS, Result, Via

if TYPE_CHECKING:
    import httpx

    from bast.app import Bast
    from bast.rest import RestRoute


class TestClient:
    """Run `app`'s lifespan, call its actions through any door (`call`), and give raw HTTP access to it
    (`.rest`, `graphql`, `tool`, `tools`); needs the `testing` extra (httpx)."""

    __test__ = False  # not a pytest test class

    def __init__(self, app: "Bast", *, base_url: str | None = None) -> None:
        self.app = app
        if base_url is None:
            parts = urlsplit(app.settings.app_url)
            base_url = f"{parts.scheme}://{parts.netloc}"
        self.base_url = base_url
        self._stack: AsyncExitStack | None = None
        self._rest: httpx.AsyncClient | None = None
        self._routes: dict[str, RestRoute] | None = None
        self._rpc_ids = count(1)

    # The caller: one state read by every door. The HTTP doors send `_headers()`; internal calls run
    # as `_actor()` in `_org_id()`.

    def _headers(self) -> dict[str, str]:
        """The headers every HTTP request carries (`.rest`, REST, GraphQL and tool calls): the caller's credentials (none yet)."""
        return {}

    def _actor(self) -> Actor:
        """Who internal calls run as: the system actor "test" (no door accepts a system actor)."""
        return system("test")

    def _org_id(self) -> int | None:
        """The organization internal calls run in: none."""
        return None

    async def call(
        self, action: str, inputs: Mapping[str, Any] | None = None, *, via: Via = "rest", select: str | None = None
    ) -> Result:
        """Run `action` with `inputs` (snake_case, records as `<param>_id`, as REST takes them) through the
        `via` door and answer its `Result`: the same `data` through every door.

        `LookupError` when the app has no such action or the door does not serve it (internal-only, not a
        tool, not served): a mistake in the test, not an outcome. `select` is the GraphQL selection, for
        `via="graphql"` only: it replaces the default (the return type's scalar and enum fields, through
        a page's `items`, no relation fields, so `data` matches REST's).
        """
        if via not in ALL_DOORS:
            raise ValueError(f"via must be one of {', '.join(ALL_DOORS)}; got {via!r}")
        if select is not None and via != "graphql":
            raise ValueError(f"select= is the GraphQL selection: it applies to via='graphql' only, not via={via!r}")
        spec = find_spec(self.app, action)
        routes = self._rest_routes()
        refusal = door_refusal(self.app, spec, via, routes)
        if refusal is not None:
            raise LookupError(refusal)
        values: Mapping[str, Any] = inputs or {}
        if via == "rest":
            return await call_rest(self.rest, routes[spec.name], values)
        if via == "graphql":
            return await call_graphql(self.rest, self.app, spec, values, select)
        if via == "tool":
            return await call_tool(self.rest, spec.name, values, next(self._rpc_ids))
        self._require_running()
        return await call_internal(spec, values, actor=self._actor(), organization_id=self._org_id())

    async def graphql(self, document: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """POST `document` with `variables` (sent as given: camelCase, JSON values) to the GraphQL door
        and answer the raw response body (`data`, and `errors` when there are any)."""
        return await post_graphql(self.rest, document, variables)

    async def tool(self, name: str, arguments: Mapping[str, Any]) -> Result:
        """Call the tool `name` on the MCP door as it is (no lookup: an unknown name gets the door's own
        answer); `LookupError` when the app does not serve the tool door at all."""
        self._require_mcp()
        return await call_tool(self.rest, name, arguments, next(self._rpc_ids))

    async def tools(self) -> list[dict[str, Any]]:
        """The MCP door's `tools/list`: one definition (name, description, inputSchema, ...) per tool."""
        self._require_mcp()
        return await list_tools(self.rest, next(self._rpc_ids))

    def _rest_routes(self) -> "dict[str, RestRoute]":
        if self._routes is None:
            self._routes = rest_routes(self.app)
        return self._routes

    def _require_mcp(self) -> None:
        if "mcp" not in self.app.features:
            raise LookupError(f"The tool door is not served: {no_mcp()}")

    def _require_running(self) -> None:
        if self._stack is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")

    async def _carry_headers(self, request: "httpx.Request") -> None:
        for name, value in self._headers().items():
            request.headers[name] = value

    @property
    def rest(self) -> "httpx.AsyncClient":
        """The httpx client onto the app, in process; its headers are the caller's."""
        if self._rest is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")
        return self._rest

    async def __aenter__(self) -> Self:
        import httpx  # only here: building a client is what needs the `testing` extra

        async with AsyncExitStack() as stack:
            self._rest = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=self.app),
                    base_url=self.base_url,
                    event_hooks={"request": [self._carry_headers]},
                )
            )
            await stack.enter_async_context(running(self.app))
            self._stack = stack.pop_all()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        stack, self._stack = self._stack, None
        try:
            if stack is not None:
                await stack.__aexit__(exc_type, exc, tb)
        finally:
            self._rest = None
