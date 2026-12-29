"""`TestClient`: an app with its lifespan running, its actions called through any door, and raw HTTP onto it."""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from itertools import count
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from starlette.datastructures import Headers

from bast._context import Actor, system
from bast.doors import audit_refused_caller, shown_doors
from bast.errors import BastError, ConfigurationError
from bast.testing.acting import (
    CLIENT,
    SYSTEM_ONLY_INTERNAL,
    Acting,
    ApiKeys,
    Orgs,
    TestApiKey,
    Users,
    caller_headers,
    internal_caller,
    org_id,
)
from bast.testing.doors import (
    call_graphql,
    call_internal,
    call_rest,
    call_tool,
    door_refusal,
    find_spec,
    internal_error,
    list_tools,
    no_mcp,
    post_graphql,
    rest_routes,
)
from bast.testing.lifespan import running
from bast.testing.result import ALL_DOORS, Result, Via
from bast.testing.websocket import WebSocketClosed

if TYPE_CHECKING:
    import httpx

    from bast.app import Bast
    from bast.auth.models import User
    from bast.organizations.models import Organization
    from bast.rest import RestRoute
    from bast.testing.browser import Browser
    from bast.testing.websocket import GraphQLSocket, GraphQLSubscription, RealtimeSocket


def websocket_result(answer: Mapping[str, Any]) -> Result:
    """A realtime door's answer to a `call` as a `Result` (status 200: the door carries errors in the body)."""
    if answer.get("type") == "result":
        return Result(via="websocket", data=answer.get("data"))
    failure: Mapping[str, Any] = answer["error"]
    code = str(failure.get("code"))
    return Result(
        via="websocket", error=code, message=failure.get("message"), details=failure.get("details"), status=200
    )


class _ViewHttp:
    """A view's own httpx client onto the running app: the root's transport (the same in-process app,
    under the root's lifespan), the view's caller headers. Rebuilt when the root runs again."""

    def __init__(self) -> None:
        self.transport: object | None = None
        self.client: httpx.AsyncClient | None = None


class TestClient:
    """Run `app`'s lifespan, call its actions through any door (`call`), and give raw HTTP access to it
    (`.rest`, `graphql`, `tool`, `tools`); needs the `testing` extra (httpx).

    `as_user`, `as_api_key`, `as_system`, `anonymous` and `in_org` answer a view of the client: the same
    running app, another caller. A view never changes, so several can be used side by side; only the
    client itself is run (`async with`). The client itself calls anonymously over HTTP, and internal
    calls run as the system actor "test". `users`, `orgs` and `api_keys` seed the app's accounts.
    """

    __test__ = False  # not a pytest test class

    def __init__(self, app: "Bast", *, base_url: str | None = None) -> None:
        self.app = app
        if base_url is None:
            parts = urlsplit(app.settings.app_url)
            base_url = f"{parts.scheme}://{parts.netloc}"
        self.base_url = base_url
        self._root = self
        self._acting = CLIENT
        self._stack: AsyncExitStack | None = None
        self._transport: httpx.ASGITransport | None = None
        self._rest: httpx.AsyncClient | None = None
        self._routes: dict[str, RestRoute] | None = None
        self._rpc_ids = count(1)
        self._websocket_auth = asyncio.Semaphore(
            max(1, min(app.settings.realtime_max_pending_per_address, app.settings.realtime_max_pending))
        )
        """Held from a one-call connection's handshake to its `ready`: the door caps connections waiting for
        `auth` per address (`REALTIME_MAX_PENDING_PER_ADDRESS`), and every test connection is one address."""

    # --- views: acting as someone ------------------------------------------------------------------

    def _view(self, acting: Acting) -> "TestClient":
        view = object.__new__(type(self))
        for name, value in (
            ("app", self.app),
            ("base_url", self.base_url),
            ("_root", self._root),
            ("_acting", acting),
            ("_http", _ViewHttp()),
        ):
            object.__setattr__(view, name, value)
        return view

    def __setattr__(self, name: str, value: Any) -> None:
        if self.__dict__.get("_root", self) is not self:
            raise AttributeError(f"A TestClient view never changes: make another view instead of setting {name!r}")
        object.__setattr__(self, name, value)

    def as_user(self, user: "User", org: "Organization | int | None" = None) -> "TestClient":
        """A view calling as `user`, with an access token for them, in `org` (with `organizations`).

        With `org` None it acts in the user's only membership, looked up at each call: a user with none,
        or several, raises ValueError there (naming them); say which with `org=` or `.in_org(org)`."""
        acting = Acting(kind="user", user=user)
        return self._view(acting if org is None else acting.in_org(org_id(self.app, org)))

    def as_api_key(self, key: TestApiKey) -> "TestClient":
        """A view calling with the API key `key` (from `api_keys.create`), in the key's own organization."""
        return self._view(Acting(kind="api_key", key=key))

    def as_system(self, name: str = "test") -> "TestClient":
        """A view running internal calls as the system actor `name` (in no organization; `.in_org` for
        one). No door accepts a system actor: any other door raises ValueError."""
        return self._view(Acting(kind="system", name=name))

    def anonymous(self) -> "TestClient":
        """A view calling with no credentials at all, through every door (internal included)."""
        return self._view(Acting(kind="anonymous"))

    def with_headers(self, headers: Mapping[str, str]) -> "TestClient":
        """A view sending exactly `headers` and nothing else, through every door (internal calls run as
        the caller the doors resolve from them): for what the doors do with a forged token, a wrong API
        key or an organization named without credentials. Put the organization header in `headers`: `in_org`
        on this view raises ConfigurationError (it would be ignored)."""
        return self._view(Acting(kind="headers", headers=tuple(headers.items())))

    def in_org(self, org: "Organization | int") -> "TestClient":
        """This view's caller, in organization `org` (sent as the organization header)."""
        if self._acting.kind == "headers":
            raise ConfigurationError(
                "A with_headers view sends exactly its headers: put the organization header in the dict instead of in_org"
            )
        return self._view(self._acting.in_org(org_id(self.app, org)))

    @property
    def users(self) -> Users:
        """Seed users: `await client.users.create(email=..., org=..., role=...)`."""
        self._root._require_running()
        return Users(self.app)

    @property
    def orgs(self) -> Orgs:
        """Seed organizations: `await client.orgs.create(name)`."""
        self._root._require_running()
        return Orgs(self.app)

    @property
    def api_keys(self) -> ApiKeys:
        """Seed API keys: `await client.api_keys.create(org=..., role=...)`, with the plain secret."""
        self._root._require_running()
        return ApiKeys(self.app)

    # The caller: one state read by every door. The HTTP doors send `_headers()`; internal calls run
    # as the system actor `_actor()` in `_org_id()` (the client itself, `as_system`), or as the doors
    # resolve `_headers()` (everyone else).

    async def _headers(self) -> dict[str, str]:
        """The headers every HTTP request carries (`.rest`, REST, GraphQL and tool calls): the caller's
        credentials and organization."""
        return await caller_headers(self.app, self._acting)

    def _actor(self) -> Actor:
        """Who the client's (or an `as_system` view's) internal calls run as: a system actor."""
        return system(self._acting.name)

    def _org_id(self) -> int | None:
        """The organization the client's (or an `as_system` view's) internal calls run in."""
        return self._acting.org

    def _refuse_system(self) -> None:
        if self._acting.kind == "system":
            raise ValueError(SYSTEM_ONLY_INTERNAL)

    async def call(
        self, action: str, inputs: Mapping[str, Any] | None = None, *, via: Via | None = None, select: str | None = None
    ) -> Result:
        """Run `action` with `inputs` (snake_case, records as `<param>_id`, as REST takes them) through the
        `via` door and answer its `Result`: the same `data` through every door (for a recursive typed result,
        the default GraphQL selection stops at the first repeated type with `__typename`: pass `select=`), except that
        a `NotRequired` key the action left out is `None` through GraphQL and absent through the others.
        Without `via`, the REST door when the app serves it, else the GraphQL door; with neither on
        (`Bast(doors=...)`), give `via=`.

        `LookupError` when the app has no such action or the door does not serve it (internal-only, not a
        tool, not served): a mistake in the test, not an outcome. `select` is the GraphQL selection, for
        `via="graphql"` only: it replaces the default (the return type's scalar and enum fields, through
        a page's `items`, no relation fields, so `data` matches REST's).
        `via="websocket"` opens a connection of its own for each call (and closes it), so it counts against
        `REALTIME_MAX_CONNECTIONS_PER_USER` only while the call runs; hold one with `websocket()` to make
        many calls on one connection.
        """
        if via is None:
            if "rest" in self.app.doors:
                via = "rest"
            elif "graphql" in self.app.doors:
                via = "graphql"
            else:
                raise LookupError(
                    f"This app serves neither the REST nor the GraphQL door ({shown_doors(self.app.doors)}), so give via= "
                    "('tool', 'websocket' or 'internal')"
                )
        if via not in ALL_DOORS:
            raise ValueError(f"via must be one of {', '.join(ALL_DOORS)}; got {via!r}")
        if select is not None and via != "graphql":
            raise ValueError(f"select= is the GraphQL selection: it applies to via='graphql' only, not via={via!r}")
        if via != "internal":
            self._refuse_system()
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
            return await call_tool(self.rest, spec.name, values, self._rpc_id)
        if via == "websocket":
            async with AsyncExitStack() as stack:
                async with self._root._websocket_auth:  # within the door's waiting-for-`auth` cap; the calls overlap
                    socket = await stack.enter_async_context(self.websocket(authenticate=False))
                    answer = await socket.auth(**await self._credential())
                if answer["type"] != "ready":  # refused at `auth`: the error REST would answer the call with
                    return websocket_result(answer)
                return websocket_result(await socket.call(spec.name, values))
        self._root._require_running()
        if self._acting.kind in ("client", "system"):
            return await call_internal(spec, values, actor=self._actor(), organization_id=self._org_id())
        try:
            caller = await internal_caller(self.app, spec, self._acting, values)
        except BastError as exc:
            # As each door does: a refused caller is audited (for a mutating action) before the answer.
            await audit_refused_caller(
                spec, Headers(headers=await self._headers()), self.app.settings, exc, "internal", raw_input=values,
                client=None,  # an internal call has no network peer
            )
            return internal_error(exc)
        return await call_internal(
            spec, values, actor=caller.actor, organization_id=caller.organization_id, credential_id=caller.credential_id
        )

    async def graphql(self, document: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """POST `document` with `variables` (sent as given: camelCase, JSON values) to the GraphQL door
        and answer the raw response body (`data`, and `errors` when there are any). `LookupError` when the app
        turns the GraphQL door off (`Bast(doors=...)`)."""
        self._refuse_system()
        self._require_graphql()
        return await post_graphql(self.rest, document, variables)

    async def tool(self, name: str, arguments: Mapping[str, Any]) -> Result:
        """Call the tool `name` on the MCP door as it is (no lookup: an unknown name gets the door's own
        answer); `LookupError` when the app does not serve the tool door at all."""
        self._require_mcp()
        return await call_tool(self.rest, name, arguments, self._rpc_id)

    async def tools(self) -> list[dict[str, Any]]:
        """The MCP door's `tools/list`: one definition (name, description, inputSchema, ...) per tool."""
        self._require_mcp()
        return await list_tools(self.rest, self._rpc_id)

    def _rest_routes(self) -> "dict[str, RestRoute]":
        root = self._root
        if root._routes is None:
            root._routes = rest_routes(self.app)
        return root._routes

    @property
    def _rpc_id(self) -> int:
        return next(self._root._rpc_ids)

    def _require_mcp(self) -> None:
        self._refuse_system()
        if "mcp" not in self.app.features:
            raise LookupError(f"The tool door is not served: {no_mcp()}")

    def _require_running(self) -> None:
        if self._root._stack is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")

    async def _carry_headers(self, request: "httpx.Request") -> None:
        """Add the caller's headers to `request`; one the request already has (given on that request)
        is left as given, so a test can send a deliberately bad credential."""
        for name, value in (await self._headers()).items():
            request.headers.setdefault(name, value)

    @asynccontextmanager
    async def websocket(
        self,
        *,
        authenticate: bool = True,
        headers: Mapping[str, str] | None = None,
        client_address: tuple[str, int] = ("127.0.0.1", 50000),
    ) -> AsyncGenerator["RealtimeSocket"]:
        """A connection to the realtime door (the `realtime` feature) as this view's caller, through the whole
        app (its middleware included). With `authenticate` the view's credential and organization are sent in
        the `auth` message and the `ready` answer is waited for (AssertionError if it is refused); without, the
        test sends `auth` itself. `headers` are the handshake's (an `Origin`, say): a credential there is
        ignored by the door, as from any client."""
        self._refuse_system()
        self._root._require_running()
        if "realtime" not in self.app.features:
            raise LookupError("The websocket door is not served: this app does not have the 'realtime' feature")
        from bast.realtime import PATH
        from bast.testing.websocket import connect_realtime

        async with connect_realtime(self.app, PATH, headers=headers, client=client_address) as socket:
            if authenticate:
                credential = await self._credential()
                answer = await socket.auth(**credential)
                if answer["type"] != "ready":
                    raise AssertionError(f"The realtime door refused the connection: {answer!r}")
            yield socket

    def _require_graphql(self) -> None:
        """`LookupError` when the app turns the GraphQL door off (`Bast(doors=...)`): a mistake in the test."""
        if "graphql" not in self.app.doors:
            raise LookupError(f"The GraphQL door is not served: this app turns the GraphQL door off ({shown_doors(self.app.doors)})")

    def _require_subscriptions(self) -> None:
        self._refuse_system()
        self._require_graphql()
        self._root._require_running()
        schema = getattr(self.app, "graphql_schema", None)
        if "realtime" not in self.app.features or schema is None or schema.get_type_by_name("Subscription") is None:
            raise LookupError(
                "GraphQL subscriptions are not served: this app needs the 'realtime' feature and something to subscribe to"
            )

    @asynccontextmanager
    async def graphql_socket(
        self,
        *,
        authenticate: bool = True,
        headers: Mapping[str, str] | None = None,
        client_address: tuple[str, int] = ("127.0.0.1", 50000),
    ) -> AsyncGenerator["GraphQLSocket"]:
        """A `graphql-transport-ws` connection to /graphql as this view's caller, through the whole app. With
        `authenticate` the view's credential and organization are sent as `connection_init` and the ack is
        waited for (AssertionError if the server refuses); without, the test sends its own with
        `socket.init(payload)`, which answers the ack or, if the server closed, its close code.
        `LookupError` when the app has no `realtime` feature or no Subscription type, or turns the GraphQL door off."""
        self._require_subscriptions()
        from bast.graphql import PATH
        from bast.testing.websocket import connect_graphql

        runtime = self.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
        assert runtime is not None
        async with connect_graphql(self.app, PATH, headers=headers, client=client_address) as socket:
            socket.server_connections = lambda: tuple(runtime.live)
            if authenticate:
                answer = await socket.init(await self._credential())
                if not isinstance(answer, dict):
                    raise AssertionError(f"The GraphQL door closed the connection: {answer!r}")
            yield socket

    @asynccontextmanager
    async def subscribe(
        self, document: str, variables: Mapping[str, Any] | None = None, *, operation_name: str | None = None
    ) -> AsyncGenerator["GraphQLSubscription"]:
        """Start the subscription `document` on a socket of its own, as this view's caller, and end it on leaving:

            async with client.as_user(user).subscribe("subscription { orderCreated { id } }") as orders:
                await place_order()
                assert (await orders.next())["data"]["orderCreated"]["id"]

        For several subscriptions on one connection use `graphql_socket()`. `LookupError` as `graphql_socket()`."""
        async with self.graphql_socket() as socket:
            subscription = await socket.subscribe(document, variables, operation_name=operation_name)
            yield subscription
            with suppress(WebSocketClosed):
                await subscription.complete()

    async def websocket_token(self) -> str:
        """The access token this (`as_user`) view sends: what a realtime `auth` message carries."""
        authorization = (await self._headers()).get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise ValueError("Only an as_user view has an access token")
        return authorization.removeprefix("Bearer ")

    async def _credential(self) -> dict[str, Any]:
        """The `auth` message's fields for this view: its token or API key, and its organization."""
        headers = {name.lower(): value for name, value in (await self._headers()).items()}
        credential: dict[str, Any] = {}
        authorization = headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            credential["token"] = authorization.removeprefix("Bearer ")
        if "x-api-key" in headers:
            credential["api_key"] = headers["x-api-key"]
        organization = headers.get(self.app.settings.organization_header.lower())
        if organization is not None:  # its id, else (with public ids) its public id, as the header carried it
            credential["organization"] = int(organization) if organization.isdigit() else organization
        return credential

    def browser(self) -> "Browser":
        """A new browser onto the running app's pages (the `views` feature): its own cookies, signed out.

        It uses `https` (so the `__Host-` session cookie is kept), or plain http in `DEBUG` on a localhost
        `APP_URL` (the development cookies). See `bast.testing.browser`."""
        root = self._root
        if root._transport is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")
        if "views" not in self.app.features:
            raise ConfigurationError("client.browser() needs the 'views' feature: add it to features in config/app.py")
        import httpx

        from bast.testing.browser import Browser
        from bast.views.cookies import cookie_names

        names = cookie_names(self.app.settings)
        netloc = urlsplit(self.base_url).netloc
        base_url = f"{'https' if names.secure else 'http'}://{netloc}"
        # Never entered: the transport is the root's, which the root closes.
        client = httpx.AsyncClient(transport=root._transport, base_url=base_url)
        return Browser(client, sign_in_path=self.app.settings.sign_in_path, session_cookie=names.session)

    @property
    def rest(self) -> "httpx.AsyncClient":
        """The httpx client onto the app, in process; its headers are the caller's (a header given on
        one request wins over the caller's)."""
        self._refuse_system()
        root = self._root
        if root._rest is None or root._transport is None:
            raise RuntimeError("TestClient is not running: use `async with TestClient(app) as client`")
        if root is self:
            return root._rest
        http: _ViewHttp = self.__dict__["_http"]
        if http.client is None or http.transport is not root._transport:
            import httpx

            # Never entered nor closed: the transport is the root's, which closes it.
            http.client = httpx.AsyncClient(
                transport=root._transport, base_url=self.base_url, event_hooks={"request": [self._carry_headers]}
            )
            http.transport = root._transport
        return http.client

    async def __aenter__(self) -> Self:
        if self._root is not self:
            raise RuntimeError("A TestClient view is not run on its own: run the client it was made from")
        import httpx  # only here: building a client is what needs the `testing` extra

        async with AsyncExitStack() as stack:
            self._transport = httpx.ASGITransport(app=self.app)
            self._rest = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=self._transport,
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
            self._transport = None
