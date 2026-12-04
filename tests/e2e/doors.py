"""One client API over both doors, so every end-to-end test runs unchanged through REST and GraphQL.

`Door.call(op, auth, **inputs)` sends the operation `op` (see `OPS`) through its door and returns an
`Outcome`: the response data (GraphQL keys snake_cased, so both doors read alike) or the error
code (plus the HTTP status for REST). Inputs are written as REST takes them (snake_case); the
GraphQL door camelCases the keys of object inputs, as the generated input types name them.
"""

import re
from dataclasses import dataclass
from typing import Any, Final, Literal

import httpx

type Via = Literal["rest", "graphql"]

STATUS_OF: Final = {
    "bad_request": 400,
    "unauthenticated": 401,
    "forbidden": 403,
    "not_found": 404,
    "validation_error": 422,
    "internal_error": 500,
}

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
    ),
    "list_customers": Op("GET", "/api/customers", "query", "customers", {}, "items { id name } nextCursor"),
    "create_order": Op(
        "POST",
        "/api/orders",
        "mutation",
        "createOrder",
        {"customer_id": ("customerId", "Int!"), "total": ("total", "String!"), "status": ("status", "String")},
        ORDER,
    ),
    "get_order": Op("GET", "/api/orders/{id}", "query", "order", {"id": ("id", "Int!")}, ORDER),
    "list_orders": Op(
        "GET",
        "/api/orders",
        "query",
        "orders",
        {"first": ("first", "Int"), "after": ("after", "String")},
        f"items {{ {ORDER} }} nextCursor",
    ),
    "update_order": Op(
        "PATCH",
        "/api/orders/{id}",
        "mutation",
        "updateOrder",
        {"id": ("id", "Int!"), "total": ("total", "String"), "status": ("status", "String")},
        ORDER,
    ),
    "approve_order": Op(
        "POST",
        "/api/orders/{id}/approve",
        "mutation",
        "approveOrder",
        {"id": ("orderId", "Int!")},
        ORDER,
    ),
    "checkout": Op(
        "POST",
        "/api/checkout",
        "mutation",
        "checkout",
        {"customer_id": ("customerId", "Int!"), "items": ("items", "[CheckoutItemInput!]!")},
        ORDER,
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
        """The call failed with `code` and, through REST, that code's status (GraphQL answers 200)."""
        expected_status = STATUS_OF[code] if self.via == "rest" else 200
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
    def __init__(self, client: httpx.AsyncClient, via: Via) -> None:
        self.client = client
        self.via: Via = via

    def __repr__(self) -> str:
        return f"Door({self.via})"

    async def call(self, op_name: str, auth: dict[str, str] | None = None, **inputs: Any) -> Outcome:
        op = OPS[op_name]
        unknown = set(inputs) - set(op.args)
        assert not unknown, f"{op_name} takes no {unknown}"
        if self.via == "rest":
            return await self._rest(op, auth or {}, dict(inputs))
        return await self._graphql(op, auth or {}, inputs)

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
