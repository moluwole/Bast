"""Public ids (`bast.models.ids`): one resolver module turns what a client sends into a record, and one output
builder (`bast.models.schema`) turns a record into what a client gets, so with public ids on no door shows a
primary key or takes one in place of a public id.

Static, read from the source of every door and the push side (`test_doors.py`'s `DOORS`, `PUSH_SIDE`) and of
the modules that resolve the caller from a request (`CALLER_SIDE`):

- none parses an id itself: no call of `int(...)`, `UUID(...)` or `as_uuid(...)`;
- none looks a record up itself: no `find`, `find_or_fail`, `find_by_public_id(_or_fail)` or `where(id=...)`
  (`bast.models.ids` has `parse_path_id`, `load_record`, `find_by_key` and the organization claims);
- none builds an output model, an input model or a list cursor: no `create_model`, `build_output_model`,
  `build_input_model`, `seal_cursor`, `open_cursor`, `_encode_cursor` or `_decode_cursor`.

Each exception is named, with its reason and how many calls it allows (`EXCEPTIONS`); one the code no longer
needs fails, as in the other rules.

Behaviour: the shop (tests/apps/minishop.py) is built with `public_ids="uid"`, and every door and push-side
module is walked (`DOOR_WALKS`): each names a record by its public id and every answer is checked to hold no
primary key of any table, then names it by its primary key and checks that is refused. `DOOR_WALKS` must name
every module of `DOORS | PUSH_SIDE`, so a new door fails here until a walk is registered for it.

See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

import ast
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from starlette.datastructures import Headers

from tests.architecture._rules import SRC
from tests.architecture.test_doors import DOORS, PUSH_SIDE

# The modules that read a request's credential and organization: they turn header text into an actor and an
# organization, so they keep to the resolver module as the doors do.
CALLER_SIDE: Final = frozenset(
    {"bast.doors", "bast.auth.request", "bast.organizations.request", "bast.mcp.tokens", "bast.realtime.protocol"}
)
CHECKED: Final = DOORS | PUSH_SIDE | CALLER_SIDE

PARSERS: Final = frozenset({"int", "UUID", "as_uuid"})
LOOKUPS: Final = frozenset({"find", "find_or_fail", "find_by_public_id", "find_by_public_id_or_fail"})
BUILDERS: Final = frozenset(
    {"create_model", "build_output_model", "build_input_model", "seal_cursor", "open_cursor", "_encode_cursor", "_decode_cursor"}
)

# (module, function, call): (how many such calls, why). Each the only use of that call in that function.
EXCEPTIONS: Final[dict[tuple[str, str, str], tuple[int, str]]] = {
    ("bast.views.pages", "run", "find"): (1, "finds the action a page runs by its name (`Door.find`): not a record"),
    ("bast.views.pages", "_read_form", "int"): (1, "the Content-Length header, to bound a form's body: not an id"),
    ("bast.realtime.graphql_ws", "_header_value", "int"): (
        2,
        "connection_init's organization header, checked as the protocol requires before the caller is resolved and "
        "only without public ids (`public_organizations()` is asked first); the caller step reads it again through "
        "`bast.models.ids`",
    ),
    ("bast.organizations.request", "resolve_headers", "int"): (
        1, "the actor's id, which the auth step set from a verified credential: not a value a client sent",
    ),
    ("bast.organizations.request", "_user", "int"): (
        1, "the actor's id, which the auth step set from a verified credential: not a value a client sent",
    ),
    ("bast.auth.request", "stored_record_id", "int"): (1, "a stored actor reference's id, read from the database"),
    ("bast.auth.request", "resolve_stored_api_key", "where(id=)"): (
        1,
        "an API key's own id, parsed from the presented secret and checked against its hash: a credential, not a "
        "record a client names",
    ),
}


@dataclass(frozen=True)
class Finding:
    module: str
    function: str
    call: str
    line: int

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.module, self.function, self.call)

    def __str__(self) -> str:
        return f"{self.module}:{self.line} ({self.function}) calls {self.call}"


def _callee(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def id_findings(module: str, source: str) -> list[Finding]:
    """Every call in `source` (the code of `module`) that parses an id, looks a record up, or builds an output
    model, an input model or a cursor, with the function it is in (`<module>` at module level)."""
    found: list[Finding] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else function
            if isinstance(child, ast.Call):
                name = _callee(child)
                if name in PARSERS or name in LOOKUPS or name in BUILDERS:
                    found.append(Finding(module, function, name, child.lineno))
                elif name == "where" and any(keyword.arg == "id" for keyword in child.keywords):
                    found.append(Finding(module, function, "where(id=)", child.lineno))
            visit(child, inner)

    visit(ast.parse(source), "<module>")
    return found


def violations(findings: Iterable[Finding], exceptions: dict[tuple[str, str, str], tuple[int, str]]) -> list[str]:
    """The findings beyond what `exceptions` allows: each finding of a key past its allowed count."""
    seen: Counter[tuple[str, str, str]] = Counter()
    out: list[str] = []
    for finding in findings:
        seen[finding.key] += 1
        allowed = exceptions.get(finding.key, (0, ""))[0]
        if seen[finding.key] > allowed:
            out.append(str(finding))
    return out


def _source(module: str) -> str:
    path = SRC / Path(*module.split("."))
    path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
    return path.read_text(encoding="utf-8")


def _checked_findings() -> list[Finding]:
    return [finding for module in sorted(CHECKED) for finding in id_findings(module, _source(module))]


def test_no_door_parses_an_id_looks_a_record_up_or_builds_an_output_itself() -> None:
    assert violations(_checked_findings(), EXCEPTIONS) == []


def test_every_exception_is_still_needed() -> None:
    counts = Counter(finding.key for finding in _checked_findings())
    stale = sorted(key for key, (allowed, _) in EXCEPTIONS.items() if counts[key] < allowed)
    assert stale == [], f"the code no longer needs these exceptions (or fewer of them): update EXCEPTIONS: {stale}"


def unwalked(doors: Iterable[str], walks: Iterable[str]) -> list[str]:
    """The doors (and push-side modules) no walk is registered for."""
    return sorted(set(doors) - set(walks))


# --- the behaviour: every door walked over the shop with public ids ------------------------------------------


@dataclass
class World:
    """The shop with public ids, running, and one member's organization with a customer in it."""

    app: Any
    client: Any  # bast.testing.TestClient
    member: Any  # tests.support.public_ids.Member
    customer: Any

    @property
    def uid(self) -> str:
        return str(self.customer.uid)

    @property
    def pk(self) -> int:
        return int(self.customer.id)


type Walk = Callable[[World], Awaitable[list[Any]]]
"""A door's walk: name the customer by its public id through the door and return every answer (JSON values or
text), after checking that naming it by its primary key is refused."""


async def _http(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://test")


async def walk_rest(world: World) -> list[Any]:
    async with await _http(world) as http:
        found = await http.get(f"/api/customers/{world.uid}", headers=world.member.headers)
        guessed = await http.get(f"/api/customers/{world.pk}", headers=world.member.headers)
    assert found.status_code == 200, found.text
    assert guessed.status_code == 404
    return [found.json(), guessed.json()]


def _without_locations(answer: dict[str, Any]) -> dict[str, Any]:
    """A GraphQL answer without its errors' `locations`: where in the document, not ids."""
    errors = [{key: value for key, value in error.items() if key != "locations"} for error in answer.get("errors", [])]
    return {**answer, "errors": errors}


async def walk_graphql(world: World) -> list[Any]:
    query = "query($id: ID!) { customer(id: $id) { id name organizationId } }"
    async with await _http(world) as http:
        found = await http.post("/graphql", json={"query": query, "variables": {"id": world.uid}}, headers=world.member.headers)
        guessed = await http.post("/graphql", json={"query": query, "variables": {"id": str(world.pk)}}, headers=world.member.headers)
    assert found.json()["data"]["customer"]["id"] == world.uid, found.text
    assert guessed.json()["errors"][0]["extensions"]["code"] == "validation_error"  # not an id of a Customer
    return [found.json(), _without_locations(guessed.json())]


async def walk_mcp(world: World) -> list[Any]:
    from tests.support.mcp import body

    from bast.mcp.door import call_tool

    headers = Headers(world.member.headers)
    found = await call_tool("arch_peek_customer", {"customer_id": world.uid}, headers, world.app.settings)
    guessed = await call_tool("arch_peek_customer", {"customer_id": world.pk}, headers, world.app.settings)
    assert body(found)["id"] == world.uid
    assert guessed.is_error is True
    return [body(found), body(guessed)]


async def walk_websocket(world: World) -> list[Any]:
    async with world.client.as_user(world.member.user).websocket() as ws:
        found = await ws.call("arch_peek_customer", {"customer_id": world.uid})
        guessed = await ws.call("arch_peek_customer", {"customer_id": world.pk})
        ready = ws.ready
    assert found["type"] == "result" and found["data"]["id"] == world.uid, found
    assert guessed["type"] == "error"
    return [ready, found, guessed]


async def walk_pages(world: World) -> list[Any]:
    from tests.views.support import browser, sign_in

    async with browser(world.app) as http:
        await sign_in(http, world.member.user.email)
        found = await http.get(f"/arch/customers/{world.uid}")
        guessed = await http.get(f"/arch/customers/{world.pk}")
    assert found.status_code == 200, found.text
    assert found.text == f"{world.uid}|{world.member.org_uid}"
    assert guessed.status_code == 422  # `page.run` validates it: not an id of a Customer
    return [found.text]


async def walk_record_channel(world: World) -> list[Any]:
    from bast import realtime
    from bast._context import context, system

    async with world.client.as_user(world.member.user).websocket() as ws:
        guessed = await ws.subscribe(f"customers.{world.pk}")
        subscribed = await ws.subscribe(f"customers.{world.uid}")
        async with context(actor=system("test"), org=world.member.org.id):
            realtime.publish_record(world.customer)
            realtime.publish_record(world.customer, event="deleted")
        pushed = await ws.next_message()
        deleted = await ws.next_message()
    assert guessed["type"] == "error" and guessed["error"]["code"] == "not_found"
    assert subscribed["type"] == "subscribed"
    assert pushed["data"]["id"] == world.uid and deleted["data"] == {"id": world.uid}
    return [guessed, subscribed, pushed, deleted]


async def walk_graphql_ws(world: World) -> list[Any]:
    token = await world.client.as_user(world.member.user).websocket_token()
    async with world.client.as_user(world.member.user).graphql_socket() as ws:
        ack = ws.ack
    async with world.client.graphql_socket(authenticate=False) as ws:
        refused = await ws.init({"token": token, "organization": world.member.org.id})
    assert ack is not None and ack["payload"]["organization"] == world.member.org_uid
    assert refused == 4400  # an integer names no organization
    return [ack]


async def walk_subscriptions(world: World) -> list[Any]:
    async with world.client.as_user(world.member.user).graphql_socket() as ws:
        watching = await ws.subscribe("subscription { archPeeked { id organizationId } }")
        await world.client.as_user(world.member.user).call("arch_announce", {"customer_id": world.uid})
        event = await watching.next()
    guessed = await world.client.as_user(world.member.user).call("arch_announce", {"customer_id": world.pk})
    assert event["data"]["archPeeked"]["id"] == world.uid, event
    assert guessed.error is not None
    return [event]


DOOR_WALKS: Final[dict[str, Walk]] = {
    "bast.rest": walk_rest,
    "bast.graphql": walk_graphql,
    "bast.mcp.door": walk_mcp,
    "bast.realtime.connection": walk_websocket,
    "bast.views.pages": walk_pages,
    "bast.realtime.runtime": walk_record_channel,
    "bast.realtime.graphql_ws": walk_graphql_ws,
    "bast._graphql_subscriptions": walk_subscriptions,
}


def test_every_door_and_push_side_module_has_a_walk() -> None:
    assert unwalked(DOORS | PUSH_SIDE, DOOR_WALKS) == []


TEMPLATE: Final = "{{ customer.id }}|{{ customer.organization_id }}"


def _define() -> None:
    """A tool, an event, a subscription and a page over the shop's customers (inside the test's snapshots)."""
    from bast import Action, Context
    from bast.subscriptions import subscription
    from bast.views import Page, page
    from tests.support.shop_models import Customer

    class ArchPeekCustomer(Action):
        """Read one customer."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, customer: Customer) -> Customer:
            return customer

    class ArchAnnounce(Action):
        """Tell the customer's subscribers about it."""

        policy = "orders.list"

        async def handle(self, ctx: Context, customer: Customer) -> dict[str, bool]:
            ctx.emit("arch.peeked", customer)
            return {"ok": True}

    subscription("arch.peeked", model=Customer)

    @page("/arch/customers/{customer_id}")
    async def show(page: Page, customer_id: str) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("arch.html", customer=await page.run("arch_peek_customer", customer_id=customer_id))

    del ArchPeekCustomer, ArchAnnounce


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    from bast.testing import TestClient
    from tests.conftest import ALL_FEATURES
    from tests.support.public_ids import make_member, make_order, public_shop

    monkeypatch.chdir(tmp_path)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "arch.html").write_text(TEMPLATE)
    _define()
    features = (*ALL_FEATURES, "mcp", "realtime", "views")
    async with (
        public_shop(tmp_path, features, realtime_broker="memory", rate_limit_store="memory", mail_mailer="memory") as app,
        TestClient(app) as client,
    ):
        member = await make_member("walker@shop.io")
        customer, _ = await make_order(member)
        yield World(app, client, member, customer)


async def test_every_door_names_records_by_public_id_and_answers_no_primary_key(world: World) -> None:
    from tests.support.public_ids import every_pk, ints_in

    answers: dict[str, list[Any]] = {}
    for door, walk in DOOR_WALKS.items():
        answers[door] = await walk(world)
    pks = await every_pk()
    leaked = {door: sorted(ints_in(found) & pks) for door, found in answers.items() if ints_in(found) & pks}
    assert leaked == {}
