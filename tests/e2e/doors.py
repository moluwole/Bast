"""One client API over the three doors (REST, GraphQL, tools), so every end-to-end test runs unchanged through all three.

`Door.call(op, auth, **inputs)` sends the operation `op` (see `OPS`) through its door and returns an
`Outcome`: the response data (GraphQL keys snake_cased, so both doors read alike) or the error
code (plus the HTTP status for REST). Inputs are written as REST takes them (snake_case); the
GraphQL door camelCases the keys of object inputs, as the generated input types name them.
"""

import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Literal

import httpx
import httpx2
import orjson
from mcp import Client
from mcp.types import TextContent

type Via = Literal["rest", "graphql", "tool"]

STATUS_OF: Final = {
    "bad_request": 400,
    "unauthenticated": 401,
    "forbidden": 403,
    "not_found": 404,
    "validation_error": 422,
    "internal_error": 500,
    "busy": 503,
}

TOOL_AUTH: ContextVar[dict[str, str]] = ContextVar("tool_auth", default={})
"""The auth headers of the tool call being made (a context variable, so concurrent calls keep their own)."""


async def tool_headers(request: httpx2.Request) -> None:
    """An `httpx2` request hook for the tool door's HTTP client: adds the current call's auth headers."""
    request.headers.update(TOOL_AUTH.get())


ORDER: Final = "id total status customerId organizationId customer { id name }"


@dataclass(frozen=True)
class Op:
    method: str
    path: str
    """REST path; `{id}` is filled from the `id` input."""
    root: Literal["query", "mutation"]
    field: str
    args: dict[str, tuple[str, str]]
    """Input name -> (GraphQL argument name, GraphQL type)."""
    selection: str = ""
    tool: str | None = None
    """The action's name when the shop serves the op as a tool; the other ops go through REST on the tool door."""


OPS: Final[dict[str, Op]] = {
    "register": Op(
        "POST",
        "/api/auth/register",
        "mutation",
        "register",
        {
            "email": ("email", "String!"),
            "password": ("password", "String!"),
            "name": ("name", "String!"),
            "organization_name": ("organizationName", "String!"),
        },
    ),
    "login": Op(
        "POST",
        "/api/auth/login",
        "mutation",
        "login",
        {"email": ("email", "String!"), "password": ("password", "String!")},
    ),
    "invite": Op(
        "POST",
        "/api/auth/invitations",
        "mutation",
        "inviteMember",
        {"email": ("email", "String!"), "role": ("role", "String!")},
    ),
    "accept": Op(
        "POST",
        "/api/auth/invitations/accept",
        "mutation",
        "acceptInvitation",
        {"token": ("token", "String!"), "password": ("password", "String"), "name": ("name", "String")},
    ),
    "create_api_key": Op(
        "POST",
        "/api/auth/api-keys",
        "mutation",
        "createApiKey",
        {"name": ("name", "String!"), "role": ("role", "String!")},
    ),
    "create_customer": Op(
        "POST",
        "/api/customers",
        "mutation",
        "createCustomer",
        {"name": ("name", "String!"), "email": ("email", "String!")},
        "id name email organizationId",
        tool="create_customer",
    ),
    "list_customers": Op("GET", "/api/customers", "query", "customers", {}, "items { id name } nextCursor", tool="list_customers"),
    "create_order": Op(
        "POST",
        "/api/orders",
        "mutation",
        "createOrder",
        {"customer_id": ("customerId", "Int!"), "total": ("total", "String!"), "status": ("status", "String")},
        ORDER,
        tool="create_order",
    ),
    "get_order": Op("GET", "/api/orders/{id}", "query", "order", {"id": ("id", "Int!")}, ORDER, tool="get_order"),
    "list_orders": Op(
        "GET",
        "/api/orders",
        "query",
        "orders",
        {"first": ("first", "Int"), "after": ("after", "String")},
        f"items {{ {ORDER} }} nextCursor",
        tool="list_orders",
    ),
    "update_order": Op(
        "PATCH",
        "/api/orders/{id}",
        "mutation",
        "updateOrder",
        {"id": ("id", "Int!"), "total": ("total", "String"), "status": ("status", "String")},
        ORDER,
        tool="update_order",
    ),
    "approve_order": Op(
        "POST",
        "/api/orders/{id}/approve",
        "mutation",
        "approveOrder",
        {"id": ("orderId", "Int!")},
        ORDER,
        tool="approve_order",
    ),
    "checkout": Op(
        "POST",
        "/api/checkout",
        "mutation",
        "checkout",
        {"customer_id": ("customerId", "Int!"), "items": ("items", "[CheckoutItemInput!]!")},
        ORDER,
        tool="checkout",
    ),
    "invoice_link": Op(
        "POST",
        "/api/orders/{id}/invoice-link",
        "query",
        "orderInvoiceLink",
        {"id": ("orderId", "Int!")},
    ),
    "queue_import": Op(
        "POST",
        "/api/customers/import",
        "mutation",
        "queueCustomerImport",
        {"customers": ("customers", "[NewCustomerInput!]!")},
    ),
    "job_status": Op(
        "POST",
        "/api/jobs/status",
        "query",
        "jobStatus",
        {"job_id": ("jobId", "String!")},
    ),
}


@dataclass(frozen=True)
class Outcome:
    via: Via
    data: Any
    error: str | None = None
    message: str | None = None
    status: int = 200
    details: Any = None
    """The error's `details` (the same shape through both doors)."""

    def ok(self) -> Any:
        """The data of a successful call (fails the test otherwise)."""
        assert self.error is None, f"{self.via}: expected success, got {self.error} ({self.message})"
        return self.data

    def failed_with(self, code: str) -> bool:
        """The call failed with `code` and, through REST and tools, that code's status (GraphQL answers 200)."""
        expected_status = 200 if self.via == "graphql" else STATUS_OF[code]
        return self.error == code and self.status == expected_status and self.data is None


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()


def _snake_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {_snake(str(k)): _snake_keys(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    if isinstance(value, list):
        return [_snake_keys(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _camel_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {_camel(str(k)): _camel_keys(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    if isinstance(value, list):
        return [_camel_keys(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


class Door:
    def __init__(self, client: httpx.AsyncClient, via: Via, tools: Client | None = None) -> None:
        self.client = client
        self.via: Via = via
        self.tools = tools
        """The tool door's SDK client, one per test; its HTTP client adds each call's auth headers (`tool_headers`)."""

    def __repr__(self) -> str:
        return f"Door({self.via})"

    async def call(self, op_name: str, auth: dict[str, str] | None = None, **inputs: Any) -> Outcome:
        op = OPS[op_name]
        unknown = set(inputs) - set(op.args)
        assert not unknown, f"{op_name} takes no {unknown}"
        if self.via == "rest" or (self.via == "tool" and op.tool is None):
            return await self._rest(op, auth or {}, dict(inputs))
        if self.via == "tool":
            return await self._tool(op, auth or {}, dict(inputs))
        return await self._graphql(op, auth or {}, inputs)

    async def _tool(self, op: Op, auth: dict[str, str], inputs: dict[str, Any]) -> Outcome:
        assert self.tools is not None and op.tool is not None
        # The SDK sends each request in the context of the call that made it: the call's own headers.
        token = TOOL_AUTH.set(auth)
        try:
            return await self._call_tool(op, inputs)
        finally:
            TOOL_AUTH.reset(token)

    async def _call_tool(self, op: Op, inputs: dict[str, Any]) -> Outcome:
        assert self.tools is not None and op.tool is not None
        # The names the tool's schema has: a record is `order_id` where REST's path says `{id}`.
        arguments = {"order_id" if name == "id" else _snake(op.args[name][0]): value for name, value in inputs.items()}
        result = await self.tools.call_tool(op.tool, arguments)
        [item] = result.content
        assert isinstance(item, TextContent), item
        body = orjson.loads(item.text)
        if result.is_error:
            assert set(body) == {"error"}, item.text
            error = body["error"]
            return Outcome("tool", None, error["code"], error["message"], STATUS_OF[error["code"]], error.get("details"))
        return Outcome("tool", body)

    async def _rest(self, op: Op, auth: dict[str, str], inputs: dict[str, Any]) -> Outcome:
        path = op.path.format(id=inputs.pop("id")) if "{id}" in op.path else op.path
        if op.method in ("GET", "DELETE"):
            response = await self.client.request(op.method, path, params=inputs, headers=auth)
        else:
            response = await self.client.request(op.method, path, json=inputs, headers=auth)
        body = response.json() if response.content else None
        if response.status_code >= 400:
            assert body is not None and set(body) == {"error"}, response.text
            error = body["error"]
            return Outcome("rest", None, error["code"], error["message"], response.status_code, error.get("details"))
        return Outcome("rest", body, status=response.status_code)

    async def _graphql(self, op: Op, auth: dict[str, str], inputs: dict[str, Any]) -> Outcome:
        declared = ", ".join(f"${op.args[name][0]}: {op.args[name][1]}" for name in inputs)
        passed = ", ".join(f"{op.args[name][0]}: ${op.args[name][0]}" for name in inputs)
        selection = f" {{ {op.selection} }}" if op.selection else ""
        document = (
            f"{op.root}{f' ({declared})' if declared else ''} "
            f"{{ {op.field}{f'({passed})' if passed else ''}{selection} }}"
        )
        variables = {op.args[name][0]: _camel_keys(value) for name, value in inputs.items()}
        response = await self.client.post(
            "/graphql", json={"query": document, "variables": variables}, headers=auth
        )
        assert response.status_code == 200, response.text
        body = response.json()
        errors = body.get("errors")
        if errors:
            assert len(errors) == 1, errors
            assert body["data"] in (None, {op.field: None}), body
            first: dict[str, Any] = errors[0]
            extensions: dict[str, Any] = first.get("extensions") or {}
            return Outcome(
                "graphql", None, extensions.get("code"), first["message"], response.status_code, extensions.get("details")
            )
        return Outcome("graphql", _snake_keys(body["data"][op.field]), status=response.status_code)


def bearer(access_token: str, organization_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}", "X-Organization": str(organization_id)}


def api_key(key: str) -> dict[str, str]:
    return {"X-API-Key": key}
