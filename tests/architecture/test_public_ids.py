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
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Final, Union, get_args, get_origin

import httpx
import pytest
from pydantic import BaseModel
from starlette.datastructures import Headers

import bast.mcp.actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside every test's snapshot
import bast.notifications.actions  # noqa: F401  # pyright: ignore[reportUnusedImport]
import bast.oauth  # noqa: F401  # pyright: ignore[reportUnusedImport]
import tests.support.public_ids  # noqa: F401  # pyright: ignore[reportUnusedImport]  # its shop too, whichever test runs first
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


# --- Bast's own actions: every id they answer or take goes through the resolver module ----------------------

ID_NAME: Final = re.compile(r"(?:^|_)id$")
"""A name that holds an id: `id`, or one ending in `_id`."""

SHOWN: Final = frozenset({"shown_id", "shown_key", "shown_value", "sealed_key"})
"""The resolver's functions that turn a primary key into the id a client sees (`bast.models.ids`)."""


def action_modules() -> list[str]:
    """Every module of Bast's own that declares an action (a class deriving from `Action`), found in the source:
    a new one is checked, and must have a walk (`BUILTIN_WALKS`) or a reason it has none (`NO_IDS`)."""
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and any(
                (isinstance(base, ast.Name) and base.id == "Action") or (isinstance(base, ast.Attribute) and base.attr == "Action")
                for base in node.bases
            ):
                found.append(".".join(path.relative_to(SRC).with_suffix("").parts))
                break
    return found


def _shown(value: ast.expr, names: frozenset[str] = frozenset()) -> bool:
    """Whether a value put under an id's name is a client's id already: text, what `SHOWN` made, or a local
    name (`names`) assigned only from those in the same function."""
    if isinstance(value, ast.Await):
        value = value.value
    if isinstance(value, ast.Constant):
        return value.value is None or isinstance(value.value, str)
    if isinstance(value, ast.Name):
        return value.id in names
    if isinstance(value, ast.IfExp):
        return _shown(value.body, names) and _shown(value.orelse, names)
    return isinstance(value, ast.Call) and _callee(value) in SHOWN


def _shown_names(function: ast.AST) -> frozenset[str]:
    """The local names `function` assigns only from what `_shown` accepts."""
    good: set[str] = set()
    bad: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    (good if _shown(node.value) else bad).add(target.id)
    return frozenset(good - bad)


def shown_id_findings(module: str, source: str) -> list[Finding]:
    """Every value `source` puts under an id's name (`{"id": ...}`, `{"user_id": ...}`, `row["id"] = ...`) that
    is not a client's id already (`_shown`): a primary key on its way into an answer. An event's payload
    (`emit(name, {...})`) and an error's `details={...}` are not answers, so they are not read."""
    found: list[Finding] = []
    tree = ast.parse(source)
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _callee(node) == "emit":
                skipped.update(id(arg) for arg in node.args)
            skipped.update(id(keyword.value) for keyword in node.keywords if keyword.arg == "details")

    def visit(node: ast.AST, function: str, names: frozenset[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner, local = function, names
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner, local = child.name, _shown_names(child)
            if isinstance(child, ast.Dict) and id(child) not in skipped:
                for key, value in zip(child.keys, child.values, strict=True):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str) and ID_NAME.search(key.value):
                        if not _shown(value, names):
                            found.append(Finding(module, function, f'"{key.value}"', child.lineno))
            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    named = target.slice if isinstance(target, ast.Subscript) else None
                    if isinstance(named, ast.Constant) and isinstance(named.value, str) and ID_NAME.search(named.value):
                        if not _shown(child.value, names):
                            found.append(Finding(module, function, f'"{named.value}"', child.lineno))
            visit(child, inner, local)

    visit(tree, "<module>", frozenset())
    return found


# (module, function, key): (how many, why). Each a dict that never reaches a client.
SHOWN_EXCEPTIONS: Final[dict[tuple[str, str, str], tuple[int, str]]] = {
    ("bast.auth.actions", "_api_key_scope", '"organization_id"'): (1, "a query filter on the caller's own organization"),
    ("bast.mcp.actions", "_own", '"user_id"'): (1, "a query filter on the caller's own user"),
    ("bast.mcp.actions", "_own", '"organization_id"'): (1, "a query filter on the caller's own organization"),
    ("bast.oauth.authorize", "authorize", '"client_id"'): (1, "an OAuth client's id is the URL of its document"),
    ("bast.oauth.connections", "_own", '"user_id"'): (1, "a query filter on the caller's own user"),
    ("bast.oauth.connections", "_own", '"organization_id"'): (1, "a query filter on the caller's own organization"),
    ("bast.oauth.connections", "handle", '"client_id"'): (1, "an OAuth client's id is the URL of its document"),
    ("bast.oauth.consent", "handle", '"client_id"'): (1, "an OAuth client's id is the URL of its document"),
    ("bast.oauth.token", "token", '"client_id"'): (2, "an OAuth client's id is the URL of its document"),
}


def _shown_id_findings() -> list[Finding]:
    return [finding for module in action_modules() for finding in shown_id_findings(module, _source(module))]


def test_no_builtin_action_answers_a_primary_key_it_built_itself() -> None:
    assert violations(_shown_id_findings(), SHOWN_EXCEPTIONS) == []


def test_every_shown_id_exception_is_still_needed() -> None:
    counts = Counter(finding.key for finding in _shown_id_findings())
    stale = sorted(key for key, (allowed, _) in SHOWN_EXCEPTIONS.items() if counts[key] < allowed)
    assert stale == [], f"the code no longer needs these exceptions (or fewer of them): update SHOWN_EXCEPTIONS: {stale}"


def _bare_int(annotation: Any) -> bool:
    """Whether `annotation` is `int` (or `int | None`, or an `Annotated[int, ...]`): a primary key as is."""
    if get_origin(annotation) is Annotated:
        return _bare_int(get_args(annotation)[0])
    if get_origin(annotation) in (Union, UnionType):
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        return len(args) == 1 and _bare_int(args[0])
    return annotation is int


def _output_models(tp: Any, seen: set[type]) -> list[type[BaseModel]]:
    """Every pydantic model an action's output type holds (through lists, optionals and nested fields)."""
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        if tp in seen:
            return []
        seen.add(tp)
        out = [tp]
        for info in tp.model_fields.values():
            out += _output_models(info.annotation, seen)
        return out
    return [model for arg in get_args(tp) for model in _output_models(arg, seen)]


@dataclass(frozen=True)
class Declared:
    """What `bare_integer_ids` reads of an action: as `ActionSpec` has it."""

    name: str
    input_model: type[BaseModel]
    output_type: Any
    organization_argument: str | None = None


def bare_integer_ids(specs: Iterable[Any], allowed: Iterable[str] = ()) -> list[str]:
    """Every input or output field of `specs` named as an id and typed a bare `int`: an id a client sends or
    gets that is the primary key whatever the app's configuration. An id is `record_ref`/`model_ref` as input
    and `shown_ref` as output (`bast.models.ids`). `allowed`: `<action>.<field>` names with a reason."""
    skip = set(allowed)
    out: list[str] = []
    for spec in specs:
        for name, info in spec.input_model.model_fields.items():
            if ID_NAME.search(name) and name != spec.organization_argument and _bare_int(info.annotation):
                if f"{spec.name}.{name}" not in skip:
                    out.append(f"{spec.name} takes {name}: int")
        for model in _output_models(spec.output_type, set()):
            for name, info in model.model_fields.items():
                if ID_NAME.search(name) and _bare_int(info.annotation) and f"{spec.name}.{name}" not in skip:
                    out.append(f"{spec.name} answers {model.__name__}.{name}: int")
    return out


async def test_no_builtin_action_takes_or_answers_a_bare_integer_id(builtins: "Builtins") -> None:
    from bast import actions

    # An internal action (a job such as `search.reindex`) is served by no door: no client sends or reads its ids.
    builtin = [
        spec for spec in actions.registry.values() if spec.action_cls.__module__.startswith("bast.") and not spec.internal
    ]
    declared = {spec.action_cls.__module__ for spec in builtin}
    assert set(BUILTIN_WALKS) - QUERY_SURFACES <= declared, "a walked module's actions are not registered here"
    assert bare_integer_ids(builtin) == []


# Bast's own modules that serve actions answering or taking no record's id, with why; every other one has a walk.
NO_IDS: Final[dict[str, str]] = {
    "bast.ai.actions": "set_ai_limit answers the limit it set",
    "bast.auth.verification": "the email verification actions answer {'ok': ...}",
    "bast.jobs.actions": "job_status names a job by the random id it was queued with, never a primary key",
    "bast.jobs.job": "the base class of the app's own jobs, which the door walks cover",
    "bast.oauth.authorize": "stores a sign-in request and answers its random key",
    "bast.oauth.token": "answers a client's new tokens",
    "bast.reports.report": "the base class of the app's own reports, which answer the rows they define",
    "bast.views.signin": "the cookie sign-in pages answer a redirect",
}


def test_every_builtin_action_module_has_a_walk_or_answers_no_id() -> None:
    modules = set(action_modules())
    assert unwalked(modules - set(NO_IDS), BUILTIN_WALKS) == []
    assert sorted(set(NO_IDS) - modules) == [], "NO_IDS names a module that declares no action any more"


# Surfaces outside the doors and actions that take or answer a record's id for a client (`Model.search`'s filters
# and facets): each has a walk too.
QUERY_SURFACES: Final = frozenset({"bast.search.database"})

UNKNOWN_UUID: Final = "0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5c"


@dataclass
class Builtins:
    """The searchable app (tests/apps/public_search.py) with public ids, `mcp`, `oauth`, `notifications` and `search`;
    an owner, and another organization's member."""

    http: httpx.AsyncClient
    owner: Any  # tests.support.public_ids.Member
    other: Any

    async def post(self, path: str, member: Any, **body: Any) -> httpx.Response:
        return await self.http.post(f"/api{path}", json=body, headers={} if member is None else member.headers)


type BuiltinWalk = Callable[[Builtins], Awaitable[list[Any]]]


async def walk_api_keys(world: Builtins) -> list[Any]:
    created = (await world.post("/auth/api-keys", world.owner, name="ci", role="admin")).json()
    listed = (await world.post("/auth/api-keys/list", world.owner)).json()
    guessed = await world.post("/auth/api-keys/revoke", world.owner, id=1)
    foreign = await world.post("/auth/api-keys/revoke", world.other, id=created["id"])
    rotated = (await world.post("/auth/api-keys/rotate", world.owner, id=created["id"])).json()
    assert [key["id"] for key in listed] == [created["id"]] and guessed.status_code == 422
    assert foreign.status_code == 404 and len(rotated["id"]) == 36
    return [created, listed, rotated, guessed.json(), foreign.json()]


async def walk_members(world: Builtins) -> list[Any]:
    from tests.auth.test_auth_actions import outbox, token_in

    invited = (await world.post("/auth/invitations", world.owner, email="friend@shop.io", role="member")).json()
    token = token_in(outbox()[-1].text or "")
    accepted = (
        await world.post("/auth/invitations/accept", None, token=token, password="correct horse battery", name="Friend")
    ).json()
    members = (await world.post("/auth/members/list", world.owner)).json()
    guessed = await world.post("/auth/members/remove", world.owner, user_id=1)
    removed = (await world.post("/auth/members/remove", world.owner, user_id=members[-1]["user_id"])).json()
    registered = (
        await world.post(
            "/auth/register", None, email="new@shop.io", password="correct horse battery", name="New", organization_name="New"
        )
    ).json()
    assert accepted["organization_id"] == world.owner.org_uid and guessed.status_code == 422 and removed["ok"] is True
    return [invited, accepted, members, guessed.json(), removed, registered]


async def walk_invitation_lookup(world: Builtins) -> list[Any]:
    from tests.auth.test_auth_actions import outbox, token_in

    await world.post("/auth/invitations", world.owner, email="looked-up@shop.io", role="member")
    looked_up = await world.post("/auth/invitations/lookup", None, token=token_in(outbox()[-1].text or ""))
    assert looked_up.status_code == 200 and looked_up.json()["email"] == "looked-up@shop.io", looked_up.text
    return [looked_up.json()]


async def walk_notifications(world: Builtins) -> list[Any]:
    from bast._context import context
    from bast.notifications.models import InAppNotification
    from tests.support.public_ids import SYSTEM

    async with context(actor=SYSTEM, org=None):
        for title in ("one", "two"):
            await InAppNotification(
                organization_id=world.owner.org.id, user_id=world.owner.user.id, kind="k", title=title, data={}
            ).save()
    page = (await world.post("/notifications", world.owner, limit=1)).json()
    rest = (await world.post("/notifications", world.owner, before=page["next_before"])).json()
    latest = (await world.post("/notifications/unread-count", world.owner)).json()["latest_id"]
    marked = (await world.post("/notifications/read", world.owner, notification_id=page["items"][0]["id"])).json()
    guessed = await world.post("/notifications/read", world.owner, notification_id=1)
    guessed_cursor = await world.post("/notifications", world.owner, before=1)
    assert [n["title"] for n in rest["items"]] == ["one"] and latest == page["items"][0]["id"]
    assert guessed.status_code == guessed_cursor.status_code == 422
    return [page, rest, latest, marked, guessed.json(), guessed_cursor.json()]


async def walk_mcp_tokens(world: Builtins) -> list[Any]:
    created = (await world.post("/auth/mcp-tokens", world.owner, name="laptop")).json()
    listed = (await world.post("/auth/mcp-tokens/list", world.owner)).json()
    guessed = await world.post("/auth/mcp-tokens/revoke", world.owner, id=1)
    revoked = await world.post("/auth/mcp-tokens/revoke", world.owner, id=created["id"])
    assert guessed.status_code == 422 and revoked.status_code == 200, revoked.text
    return [created, listed, guessed.json()]


async def walk_oauth_consent(world: Builtins) -> list[Any]:
    from datetime import UTC, datetime, timedelta

    from bast._context import context
    from bast.oauth import OAuthRequest
    from tests.support.public_ids import SYSTEM

    async with context(actor=SYSTEM, org=None):
        await OAuthRequest(
            key="walked",
            client_id="https://client.example/client.json",
            client_name="Example client",
            redirect_uri="https://client.example/callback",
            state=None,
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        ).save()
    read = (await world.post("/oauth/requests/read", world.owner, request="walked")).json()
    guessed = await world.post("/oauth/requests/approve", world.owner, request="walked", organization_id=world.owner.org.id)
    approved = await world.post("/oauth/requests/approve", world.owner, request="walked", organization_id=world.owner.org_uid)
    assert [o["id"] for o in read["organizations"]] == [world.owner.org_uid]
    assert guessed.status_code == 422 and approved.status_code == 200, approved.text
    return [read, guessed.json(), approved.json()]


async def walk_oauth_connections(world: Builtins) -> list[Any]:
    from tests.support.oauth import connect

    connected = await connect(world.owner.user.id, world.owner.org.id)
    listed = (await world.post("/oauth/connections/list", world.owner)).json()
    guessed = await world.post("/oauth/connections/disconnect", world.owner, id=connected.connection_id)
    ended = await world.post("/oauth/connections/disconnect", world.owner, id=listed[0]["id"])
    assert listed[0]["organization_id"] == world.owner.org_uid
    assert guessed.status_code == 422 and ended.status_code == 200, ended.text
    return [listed, guessed.json()]


async def walk_search(world: Builtins) -> list[Any]:
    import tests.apps.public_search as app

    from bast._context import context, current_context
    from bast.errors import InvalidInput
    from bast.testing.search import wait_for_full_text
    from tests.support.public_ids import SYSTEM, uid

    org = world.owner.org.id
    async with context(actor=SYSTEM, org=org):
        ada = app.Buyer(name="Ada")
        await ada.save()
        await app.Deal(title="late fee", customer_id=ada.id).save()
    async with context(actor=SYSTEM, org=org):
        await wait_for_full_text(current_context().session)
        filtered = await app.Deal.search("late fee", customer=uid(ada), facets=True)
        unknown = await app.Deal.search("late fee", customer=UNKNOWN_UUID)
        with pytest.raises(InvalidInput):
            await app.Deal.search("late fee", customer=ada.id)
    assert len(filtered.hits) == 1 and unknown.hits == [] and filtered.facets["customer"] == {uid(ada): 1}
    return [list(filtered.facets["customer"]), [uid(hit.record) for hit in filtered.hits]]


BUILTIN_WALKS: Final[dict[str, BuiltinWalk]] = {
    "bast.auth.actions": walk_api_keys,
    "bast.organizations.actions": walk_members,
    "bast.organizations.lookup": walk_invitation_lookup,
    "bast.notifications.actions": walk_notifications,
    "bast.mcp.actions": walk_mcp_tokens,
    "bast.oauth.connections": walk_oauth_connections,
    "bast.oauth.consent": walk_oauth_consent,
    "bast.search.database": walk_search,
}


def test_every_query_surface_has_a_walk() -> None:
    assert unwalked(QUERY_SURFACES, BUILTIN_WALKS) == []


@pytest.fixture
async def builtins(tmp_path: Path, fresh_process: None) -> AsyncIterator[Builtins]:
    from bast.search.tables import create_search_tables, drop_search_tables
    from tests.conftest import ALL_FEATURES
    from tests.support.public_ids import http_client, make_member, public_shop

    features = (*ALL_FEATURES, "mcp", "oauth", "notifications", "search")
    consent = "https://app.example.com/connect"
    async with public_shop(
        tmp_path, features, module="tests.apps.public_search", mail_mailer="memory", app_url="https://api.example.com", oauth_consent_url=consent
    ) as app:
        async with app.database.engine.connect() as conn:
            await create_search_tables(conn, "english")
            await conn.commit()
        try:
            async with http_client(app) as http:
                yield Builtins(http, await make_member("owner@shop.io"), await make_member("other@shop.io"))
        finally:
            async with app.database.engine.connect() as conn:
                await drop_search_tables(conn)
                await conn.commit()


async def test_every_builtin_action_and_query_surface_names_records_by_public_id(builtins: Builtins) -> None:
    from tests.support.public_ids import every_pk, ints_in

    answers = {surface: await walk(builtins) for surface, walk in BUILTIN_WALKS.items()}
    pks = await every_pk()
    leaked = {surface: sorted(ints_in(found) & pks) for surface, found in answers.items() if ints_in(found) & pks}
    assert leaked == {}
