"""Typed GraphQL results: a Pydantic model, dataclass or TypedDict an action returns is a named object type.

Its fields are camelCase and typed like model fields; a nested Bast model is its usual object type (its
public `ID`, its relations loaded with the caller's policies); a class GraphQL cannot follow (a custom
serializer, a name that is not a GraphQL name, a camelCase clash) stays `JSON`.
"""

import os
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, NotRequired, TypedDict

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, create_model, Field, SecretStr, computed_field, field_serializer, model_serializer

import bast
from bast import Action, Bast, Context, Settings, policies
from bast import graphql as graphql_door
from bast._context import Actor, context, system
from bast.actions import spec_for
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import Model, field, registry
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = SecretStr("graphql-outputs-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


# --- result classes -------------------------------------------------------------------------------


class UserError(BaseModel):
    """A problem with the input, for the client to show."""

    code: str
    field: str | None
    message: str


class OrderPayload(BaseModel):
    order: Order | None
    errors: list[UserError] = []


class CustomerPayload(BaseModel):
    customer: Customer | None
    errors: list[UserError] = []


class Treenode(BaseModel):
    label: str
    children: list["Treenode"] = []


class Ping(BaseModel):
    """Did it answer?"""

    ok: bool
    at: datetime
    amount: Decimal
    meta: dict[str, Any] = {}
    hidden: str = Field(default="never", exclude=True)

    @computed_field
    @property
    def doubled(self) -> int:
        return 2


@dataclass
class Count:
    total: int
    note: str | None = None


class Summary(TypedDict):
    """Totals."""

    count: Count
    label: NotRequired[str]
    tags: list[str]


class Clashing(BaseModel):
    unit_price: int
    unitPrice: int  # both are `unitPrice` in GraphQL


class Custom(BaseModel):
    x: int

    @model_serializer
    def _dump(self) -> dict[str, Any]:
        return {"X": self.x}


class FieldCustom(BaseModel):
    x: int

    @field_serializer("x")
    def _dump_x(self, value: int) -> str:
        return str(value)


class Aliased(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    unit_price: int = Field(alias="price")


class Unaliased(BaseModel):
    unit_price: int = Field(alias="price")


class Left(BaseModel):
    right: "Right | None"
    orders: list[Order]


class Right(BaseModel):
    left: Left


class Leaves(BaseModel):
    s: str
    i: int
    f: float
    b: bool


LEAVES = "{ s i f b }"


class Linked(BaseModel):
    label: str
    nxt: "Linked | None" = None


def kebab(name: str) -> str:
    return "".join(f"-{c.lower()}" if c.isupper() else c for c in name)


def sdl_for(*actions: type[Action]) -> str:
    return str(graphql_door.build_schema([spec_for(action) for action in actions]))


def block(sdl: str, header: str) -> str:
    """The body of `header {` ... `}` in an SDL string."""
    return sdl.split(header + " {\n", 1)[1].split("\n}", 1)[0]


def action(name: str, returns: Any, value: Any = None) -> type[Action]:
    """A public action called `name` declared to return `returns`, answering `value`."""

    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__ = {"ctx": Context, "return": returns}
    return type(name, (Action,), {"__doc__": f"{name}.", "policy": "public", "mutates": False, "handle": handle})


@pytest.fixture
def warehouse_model() -> Iterator[type[Model]]:
    class Warehouse(Model):
        name: str
        secret_code: str = field(hidden=True)

        class Meta:
            global_model = True

    try:
        registry.configure(features=frozenset(ALL_FEATURES))
        yield Warehouse
    finally:
        registry.unregister("Warehouse")


# --- the schema -----------------------------------------------------------------------------------


def test_create_warehouse_payload_sdl(warehouse_model: Any) -> None:
    class CreateWarehousePayload(BaseModel):
        warehouse: warehouse_model | None  # pyright: ignore[reportInvalidTypeForm]
        errors: list[UserError]

    sdl = sdl_for(action("CreateWarehouse", CreateWarehousePayload))
    assert "type CreateWarehousePayload {\n  warehouse: Warehouse\n  errors: [UserError!]!\n}" in sdl
    assert "createWarehouse: CreateWarehousePayload\n" in sdl
    assert '"""A problem with the input, for the client to show."""\ntype UserError {' in sdl
    assert "  field: String\n" in block(sdl, "type UserError") + "\n"
    assert "secretCode" not in sdl


def test_list_and_optional_roots() -> None:
    sdl = sdl_for(
        action("One", UserError), action("Maybe", UserError | None), action("Many", list[UserError]),
        action("Some", list[UserError | None]),
    )
    assert "one: UserError\n" in sdl
    assert "maybe: UserError\n" in sdl
    assert "many: [UserError!]\n" in sdl
    assert "some: [UserError]\n" in sdl
    assert sdl.count("type UserError {") == 1


def test_fields_scalars_computed_and_excluded() -> None:
    sdl = sdl_for(action("Answer", Ping))
    fields = block(sdl, "type Ping") + "\n"
    for line in ("ok: Boolean!", "at: DateTime!", "amount: Decimal!", "meta: JSON!", "doubled: Int!"):
        assert f"  {line}\n" in fields, line
    assert "hidden" not in fields
    assert '"""Did it answer?"""\ntype Ping {' in sdl


def test_dataclass_and_typeddict_outputs() -> None:
    sdl = sdl_for(action("Summarize", Summary))
    summary = block(sdl, "type Summary") + "\n"
    assert "  count: Count!\n" in summary and "  label: String\n" in summary and "  tags: [String!]!\n" in summary
    count = block(sdl, "type Count") + "\n"
    assert "  total: Int!\n" in count and "  note: String\n" in count
    assert '"""Totals."""\ntype Summary {' in sdl
    assert "Count(" not in sdl  # a dataclass's generated docstring is no description


def test_recursive_output_class() -> None:
    sdl = sdl_for(action("Grow", Treenode))
    assert "type Treenode {\n  label: String!\n  children: [Treenode!]!\n}" in sdl


def test_graphql_name_override() -> None:
    @bast.graphql_name("Renamed")
    class Original(BaseModel):
        x: int

    sdl = sdl_for(action("Rename", Original))
    assert "type Renamed {\n  x: Int!\n}" in sdl
    assert "Original" not in sdl


def test_graphql_name_is_not_inherited() -> None:
    @bast.graphql_name("Base")
    class Parent(BaseModel):
        x: int

    class Child(Parent):
        y: int

    sdl = sdl_for(action("Kids", Child))
    assert "type Child {" in sdl


def test_type_name_clash_is_configuration_error() -> None:
    mine = create_model("Order", name=(str, ...))  # named like the shop's model

    class Pair(BaseModel):
        theirs: Order
        ours: mine  # pyright: ignore[reportInvalidTypeForm]

    with pytest.raises(ConfigurationError, match="GraphQL type name clash: Order"):
        sdl_for(action("Clash", Pair))


def test_two_classes_with_one_name_clash() -> None:
    def make() -> type[BaseModel]:
        class Same(BaseModel):
            x: int

        return Same

    with pytest.raises(ConfigurationError, match="GraphQL type name clash: Same"):
        sdl_for(action("First", make()), action("Second", make()))


def test_a_class_used_as_input_and_output_is_two_types() -> None:
    class EchoError(Action):
        """Echo an error."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, error: UserError) -> UserError:
            return error

    sdl = sdl_for(EchoError)
    assert "echoError(error: UserErrorInput!): UserError\n" in sdl
    assert "type UserError {" in sdl and "input UserErrorInput {" in sdl


def test_custom_serializer_stays_json() -> None:
    sdl = sdl_for(action("Dumped", Custom), action("FieldDumped", FieldCustom))
    assert "dumped: JSON\n" in sdl and "fieldDumped: JSON\n" in sdl
    assert "type Custom" not in sdl and "type FieldCustom" not in sdl


def test_camel_clash_and_invalid_names_stay_json() -> None:
    Headers = TypedDict("Headers", {"content-type": str})

    class Wrapper(BaseModel):
        clash: Clashing
        headers: Headers

    sdl = sdl_for(action("Wrapped", Wrapper))
    wrapper = block(sdl, "type Wrapper") + "\n"
    assert "  clash: JSON!\n" in wrapper and "  headers: JSON!\n" in wrapper


def test_renamed_dataclass_or_typeddict_fields_and_invalid_type_names_stay_json() -> None:
    class Renamed(TypedDict):
        unit_price: Annotated[int, Field(serialization_alias="price")]

    @dataclass
    class Generated:
        x: int = Field(default=1, alias="X")

    sdl = sdl_for(action("R", Renamed), action("G", Generated))
    assert "r: JSON\n" in sdl and "g: JSON\n" in sdl


def test_an_invalid_graphql_name_is_a_configuration_error() -> None:
    for bad in ("not a name", "bad-name", "1st", "__Reserved", ""):
        with pytest.raises(ConfigurationError, match="GraphQL name"):
            bast.graphql_name(bad)

    class Odd(BaseModel):
        x: int

    Odd.__bast_graphql_name__ = "bad-name"  # pyright: ignore[reportAttributeAccessIssue]  (set past the decorator)
    with pytest.raises(ConfigurationError, match="bad-name"):
        sdl_for(action("O", Odd))


def test_mutually_recursive_classes_and_nested_records() -> None:
    sdl = sdl_for(action("Walk", Left))
    assert "type Left {\n  right: Right\n  orders: [Order!]!\n}" in sdl
    assert "type Right {\n  left: Left!\n}" in sdl
    assert "type Order {" in sdl and "customer:" not in block(sdl, "type Order")  # Customer is not served here


def test_unions_of_object_classes_stay_json() -> None:
    assert "either: JSON\n" in sdl_for(action("Either", UserError | Count))


def test_output_key_is_what_rest_renders() -> None:
    schema = graphql_door.build_schema([spec_for(action("A", Aliased)), spec_for(action("U", Unaliased))])
    keys: dict[str, dict[str, Any]] = {}
    for name in ("Aliased", "Unaliased"):
        definition = schema.get_type_by_name(name)
        assert definition is not None
        cls: Any = definition
        assert getattr(cls.origin, "__bast_output__", False)
        keys[name] = {f.graphql_name: f.metadata[graphql_door.OUTPUT_KEY] for f in cls.fields}
    assert keys == {"Aliased": {"unitPrice": "price"}, "Unaliased": {"unitPrice": "unit_price"}}
    assert "OUTPUT_KEY" in graphql_door.__all__


# --- answers --------------------------------------------------------------------------------------


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/graphql-outputs.db"
    return Settings(database_url=url, app_key=SECRET, **overrides)


@pytest.fixture
async def app_for(tmp_path: Path) -> AsyncIterator[Any]:
    """Builds the shop app with the actions the test declared, its tables created; yields a client factory."""
    built: list[Bast] = []

    async def make(**kwargs: Any) -> httpx.AsyncClient:
        sys.modules.pop(APP_MODULE, None)
        app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path), **kwargs)
        built.append(app)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    try:
        yield make
    finally:
        for app in built:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
        bast_db.reset()
        registry.configure(features=frozenset(ALL_FEATURES))


async def gql(client: httpx.AsyncClient, query: str, headers: dict[str, str] | None = None, **variables: Any) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables}, headers=headers or {})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def codes(body: dict[str, Any]) -> list[str]:
    errors: list[dict[str, Any]] = body.get("errors") or []
    return [error["extensions"]["code"] for error in errors]


async def make_member(email: str, role: str = "owner", org: Any = None) -> tuple[Any, dict[str, str]]:
    from bast.auth import User, access_subject, hash_password, issue_access_token
    from bast.organizations import Membership, Organization

    async with context(actor=SYSTEM, org=None):
        if org is None:
            org = Organization(name=email, slug=email.split("@")[0])
            await org.save()
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role=role).save()
    org_key = str(getattr(org, "uid", None) or org.id)
    return org, {"Authorization": f"Bearer {issue_access_token(access_subject(user))}", "X-Organization": org_key}


async def test_select_into_both(app_for: Any) -> None:
    """A mutation selects into the record and the errors; with public ids the record's `id` is its `ID`."""

    class ShowCustomer(Action):  # pyright: ignore[reportUnusedClass]
        """Show a customer with a problem."""

        policy = "customers.get"

        async def handle(self, ctx: Context, customer: Customer) -> CustomerPayload:
            return CustomerPayload(customer=customer, errors=[UserError(code="taken", field="name", message="Name taken")])

    client = await app_for(public_ids="uid")
    async with client:
        org, auth = await make_member("owner@shop.io")
        async with context(actor=SYSTEM, org=org.id):
            customer = Customer(name="Ada", email="ada@x.io")
            await customer.save()
        public = str(getattr(customer, "uid"))
        body = await gql(
            client,
            "mutation($id: ID!) { showCustomer(customerId: $id) { customer { id name } errors { code field message } } }",
            auth, id=public,
        )
        assert "errors" not in body, body
        assert body["data"]["showCustomer"] == {
            "customer": {"id": public, "name": "Ada"},
            "errors": [{"code": "taken", "field": "name", "message": "Name taken"}],
        }
        introspected = await gql(client, '{ __type(name: "Customer") { fields { name type { name ofType { name } } } } }', auth)
        types = {f["name"]: f["type"]["name"] or f["type"]["ofType"]["name"] for f in introspected["data"]["__type"]["fields"]}
        assert types["id"] == "ID"


async def test_nested_relation_uses_policies(app_for: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class ShowOrder(Action):  # pyright: ignore[reportUnusedClass]
        """Show an order."""

        policy = "orders.get"
        mutates = False

        async def handle(self, ctx: Context, order: Order) -> OrderPayload:
            return OrderPayload(order=order)

    client = await app_for()
    async with client:
        org, owner = await make_member("owner@shop.io")
        _, viewer = await make_member("viewer@shop.io", "viewer", org)
        async with context(actor=SYSTEM, org=org.id):
            customer = Customer(name="Ada", email="ada@x.io")
            await customer.save()
            order = Order(customer_id=customer.id, total=Decimal("12.50"))
            await order.save()

        def owners_only(actor: Actor, record: Any | None) -> bool:
            return "owner" in actor.roles

        monkeypatch.setitem(policies._policies, "customers.get", owners_only)  # pyright: ignore[reportPrivateUsage]
        query = "query($id: Int!) { showOrder(orderId: $id) { order { id total customer { name } } errors { code } } }"
        allowed = await gql(client, query, owner, id=order.id)
        assert allowed["data"]["showOrder"] == {
            "order": {"id": order.id, "total": "12.50", "customer": {"name": "Ada"}}, "errors": [],
        }
        denied = await gql(client, query, viewer, id=order.id)
        assert denied["data"]["showOrder"] == {"order": {"id": order.id, "total": "12.50", "customer": None}, "errors": []}
        assert codes(denied) == ["forbidden"]
        assert denied["errors"][0]["path"] == ["showOrder", "order", "customer"]


async def test_hidden_field_never_leaves_and_values_match_rest(app_for: Any, warehouse_model: Any) -> None:
    class Stocked(TypedDict):
        warehouse: warehouse_model  # pyright: ignore[reportInvalidTypeForm]
        ping: Ping
        summary: Summary
        missing: NotRequired[str]

    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    record = warehouse_model(id=3, name="North", secret_code="s3cr3t", created_at=at, updated_at=at)
    value: Any = {
        "warehouse": record,
        "ping": Ping(ok=True, at=at, amount=Decimal("1.50"), meta={"k": [1]}),
        "summary": {"count": Count(total=4), "tags": ["a"]},
        "extra": "undeclared",
    }
    action("ShowStock", Stocked, value)
    client = await app_for()
    async with client:
        body = await gql(
            client,
            "{ showStock { warehouse { id name } ping { ok at amount meta doubled } "
            "summary { count { total note } label tags } missing } }",
        )
        assert "errors" not in body, body
        shown = body["data"]["showStock"]
        assert shown["warehouse"] == {"id": 3, "name": "North"}
        assert shown["missing"] is None and shown["summary"]["label"] is None
        rest = (await client.post("/api/show-stock", json={})).json()
        assert shown["ping"] == {k: rest["ping"][k] for k in ("ok", "at", "amount", "meta", "doubled")}
        assert shown["summary"]["count"] == rest["summary"]["count"]
        introspected = await gql(client, '{ __type(name: "Warehouse") { fields { name } } }')
        names = {f["name"] for f in introspected["data"]["__type"]["fields"]}
        assert "secretCode" not in names
        assert "s3cr3t" not in str(body)


async def test_a_value_of_the_wrong_shape_fails_the_root_field(app_for: Any) -> None:
    action("Broken", Count, {"note": "no total"})
    client = await app_for()
    async with client:
        body = await gql(client, "{ broken { total } }")
        assert body["data"] == {"broken": None}
        assert len(body["errors"]) == 1


async def test_a_recursive_value_answers(app_for: Any) -> None:
    action("Grow", Treenode, Treenode(label="root", children=[Treenode(label="leaf")]))
    client = await app_for()
    async with client:
        body = await gql(client, "{ grow { label children { label children { label } } } }")
        assert body["data"]["grow"] == {"label": "root", "children": [{"label": "leaf", "children": []}]}


async def test_an_undeclared_key_never_reaches_graphql(app_for: Any, caplog: pytest.LogCaptureFixture) -> None:
    class Base(BaseModel):
        name: str

    class Wider(Base):
        secret: str

    class Box(TypedDict):
        item: Base

    dict_for_model: Any = {"code": "x", "field": None, "message": "m", "extra": "undeclared"}
    action("DictForModel", UserError, dict_for_model)
    action("DictForDataclass", Count, {"total": 1})
    action("RecordForDict", OrderPayload, OrderPayload.model_construct(order={"id": 1, "secret": "undeclared"}))  # pyright: ignore[reportArgumentType]
    action("WrongLeaf", Count, Count(total="many"))  # pyright: ignore[reportArgumentType]
    action("IntAtStr", Leaves, Leaves.model_construct(s=5, i=1, f=1.5, b=True))
    action("BoolAtInt", Leaves, Leaves.model_construct(s="x", i=True, f=1.5, b=True))
    action("StrAtInt", Leaves, Leaves.model_construct(s="x", i="1", f=1.5, b=True))
    action("StrAtFloat", Leaves, Leaves.model_construct(s="x", i=1, f="1.5", b=True))
    action("IntAtBool", Leaves, Leaves.model_construct(s="x", i=1, f=1.5, b=1))
    action("IntAtFloat", Leaves, Leaves.model_construct(s="x", i=1, f=2, b=True))
    looped = Linked(label="a")
    looped.nxt = looped
    action("Looped", Linked, looped)
    action("Boxed", Box, {"item": Wider(name="North", secret="undeclared"), "extra": "undeclared"})
    client = await app_for()
    async with client:
        for name, selection in (
            ("dictForModel", "{ code }"), ("dictForDataclass", "{ total }"), ("recordForDict", "{ order { id } }"),
            ("wrongLeaf", "{ total }"), ("intAtStr", LEAVES), ("strAtInt", LEAVES), ("strAtFloat", LEAVES),
            ("intAtBool", LEAVES), ("looped", "{ label nxt { label } }"),
        ):
            body = await gql(client, f"{{ {name} {selection} }}")
            assert body["data"] == {name: None}, body
            assert codes(body) == ["internal_error"], body
            assert "undeclared" not in str(body) and "many" not in str(body)
            rest = await client.post(f"/api/{kebab(name)}", json={})
            assert rest.status_code == 500 and rest.json()["error"]["code"] == "internal_error", (name, rest.text)
            assert "undeclared" not in rest.text and "many" not in rest.text
        # What Pydantic's serializer takes without a warning, both doors take, and answer alike: a bool at an int
        # is 1, an int at a float a float.
        for name, expected in (("boolAtInt", {"s": "x", "i": 1, "f": 1.5, "b": True}), ("intAtFloat", {"s": "x", "i": 1, "f": 2.0, "b": True})):
            body = await gql(client, f"{{ {name} {LEAVES} }}")
            assert body == {"data": {name: expected}}, body
            rest = await client.post(f"/api/{kebab(name)}", json={})
            assert rest.status_code == 200 and rest.json() == expected, rest.text
            assert type(rest.json()["f"]) is type(body["data"][name]["f"]) is float
            assert type(rest.json()["i"]) is type(body["data"][name]["i"]) is int  # not `true` (True == 1)
        boxed = await gql(client, "{ boxed { item { name } } }")
        assert boxed == {"data": {"boxed": {"item": {"name": "North"}}}}
        introspected = await gql(client, '{ __type(name: "Base") { fields { name } } }')
        assert [f["name"] for f in introspected["data"]["__type"]["fields"]] == ["name"]
    logged = "\n".join(f"{r.getMessage()} {r.exc_info[1] if r.exc_info else ''}" for r in caplog.records)
    assert "action dict_for_model" in logged and "expected UserError, got dict" in logged
    assert "undeclared" not in logged and "many" not in logged


class Thing:
    """A plain class: Pydantic builds no adapter for it alone."""


class Holding(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    thing: Thing


async def test_a_leaf_of_an_arbitrary_type_answers_as_rest_does(app_for: Any) -> None:
    assert "  thing: JSON!\n" in block(sdl_for(action("Held", Holding)), "type Holding") + "\n"
    action("HeldThing", Holding, Holding(thing=Thing()))
    action("HeldDict", Holding, Holding.model_construct(thing={"secret": "undeclared"}))  # pyright: ignore[reportArgumentType]
    client = await app_for()
    async with client:
        # A value Pydantic cannot serialize: refused on both doors.
        body = await gql(client, "{ heldThing { thing } }")
        assert body["data"] == {"heldThing": None} and codes(body) == ["internal_error"], body
        assert (await client.post("/api/held-thing", json={})).status_code == 500
        # Pydantic's serializer for an arbitrary type checks no instance and dumps by inference, on REST as here:
        # both doors answer alike (a field of an arbitrary type is the app's own to fill).
        body = await gql(client, "{ heldDict { thing } }")
        rest = await client.post("/api/held-dict", json={})
        assert rest.status_code == 200 and body == {"data": {"heldDict": rest.json()}}, (body, rest.text)
