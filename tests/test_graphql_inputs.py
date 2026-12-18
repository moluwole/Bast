"""Typed GraphQL input objects for object (and list-of-object) action inputs.

An action input annotated with a Pydantic model (not a Bast `Model`) or a TypedDict, alone or in
a list, is a generated `<ClassName>Input` type; the resolver turns the value back into the plain
dict REST would have sent, so `run_action` validates it exactly as for REST.
"""

import os
import subprocess
import sys
import types
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

import httpx
import pytest
from pydantic import (
    ModelWrapValidatorHandler,
    model_validator,
    AliasChoices,
    AliasGenerator,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    SecretStr,
    with_config,
)
from pydantic.alias_generators import to_camel

from bast import Action, Bast, Context, Settings
from bast import graphql as graphql_door
from bast.actions import spec_for
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import Model, registry
from tests.conftest import ALL_FEATURES

SECRET = SecretStr("graphql-inputs-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


# --- input classes --------------------------------------------------------------------------------


class LineItem(BaseModel):
    """One line of an order."""

    model_config = ConfigDict(extra="forbid")

    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    unit_price: Decimal = Field(validation_alias="price", decimal_places=2)
    gift_note: str | None = Field(default=None, alias="giftWrapNote")
    colour: Literal["red", "blue"] = "red"
    wanted_by: datetime | None = None
    tags: list[str] = []
    extra: dict[str, Any] | None = None


class Address(BaseModel):
    street: str
    city: str = "London"


class Parcel(BaseModel):
    weight: int


class Shipment(BaseModel):
    address: Address
    parcels: list[list[Parcel]]
    backup: Address | None = None


class Node(BaseModel):
    label: str
    children: list["Node"] = []


class Totals(TypedDict):
    amount: int
    currency: NotRequired[str]


class Priced(TypedDict):
    unit_price: Annotated[int, Field(alias="price", gt=0)]
    code: NotRequired[Annotated[str, Field(validation_alias=AliasChoices("sku", "code"), min_length=2)]]


@with_config(ConfigDict(alias_generator=to_camel))
class CamelPriced(TypedDict):
    unit_price: Annotated[int, Field(gt=0)]
    sku_code: NotRequired[str]


@with_config(ConfigDict(alias_generator=AliasGenerator(validation_alias=str.upper)))
class Shouted(TypedDict):
    unit_price: Annotated[int, Field(gt=0)]


@with_config(ConfigDict(alias_generator=str.upper, validate_by_alias=False, validate_by_name=True))
class Named(TypedDict):
    unit_price: int


class Tree(TypedDict):
    label: str
    kids: list["Tree"]


class Options(TypedDict, total=False):
    express: bool
    note: str | None


class Box[T](BaseModel):
    value: T


class Skus(RootModel[list[str]]):
    pass


Headers = TypedDict("Headers", {"content-type": str})  # a key that is no GraphQL name


class Clashing(BaseModel):
    unit_price: int
    unitPrice: int  # both are `unitPrice` in GraphQL


def sdl_for(*actions: type[Action]) -> str:
    return str(graphql_door.build_schema([spec_for(action) for action in actions]))


def block(sdl: str, header: str) -> str:
    """The body of `header {` ... `}` in an SDL string."""
    return sdl.split(header + " {\n", 1)[1].split("\n}", 1)[0]


# --- the schema -----------------------------------------------------------------------------------


def test_list_of_models_is_a_list_of_input_objects() -> None:
    class PlaceOrder(Action):
        """Place an order."""

        policy = "public"

        async def handle(self, ctx: Context, items: list[LineItem], note: str | None = None) -> None:
            return None

    sdl = sdl_for(PlaceOrder)
    assert "placeOrder(items: [LineItemInput!]!, note: String): Boolean" in sdl
    fields = block(sdl, "input LineItemInput")
    for line in (
        "sku: String!",
        "quantity: Int!",
        "unitPrice: Decimal!",
        "giftNote: String",
        "colour: String",
        "wantedBy: DateTime",
        "tags: [String!]",
        "extra: JSON",
    ):
        assert f"  {line}\n" in fields + "\n", line
    assert '"""One line of an order."""\ninput LineItemInput {' in sdl


def test_nullable_items_and_nested_objects() -> None:
    class Ship(Action):
        """Ship parcels."""

        policy = "public"

        async def handle(
            self, ctx: Context, shipments: list[Shipment | None], grid: list[list[Parcel]], tree: Node
        ) -> None:
            return None

    sdl = sdl_for(Ship)
    assert "ship(shipments: [ShipmentInput]!, grid: [[ParcelInput!]!]!, tree: NodeInput!): Boolean" in sdl
    shipment = block(sdl, "input ShipmentInput")
    assert "  address: AddressInput!" in shipment
    assert "  parcels: [[ParcelInput!]!]!" in shipment
    assert "  backup: AddressInput\n" in shipment + "\n"
    assert "  street: String!" in block(sdl, "input AddressInput")
    assert "  city: String\n" in block(sdl, "input AddressInput") + "\n"
    assert "  children: [NodeInput!]\n" in block(sdl, "input NodeInput") + "\n"


def test_typed_dicts_respect_required_keys() -> None:
    class Pay(Action):
        """Pay."""

        policy = "public"

        async def handle(self, ctx: Context, totals: list[Totals], options: Options | None = None) -> None:
            return None

    sdl = sdl_for(Pay)
    assert "pay(totals: [TotalsInput!]!, options: OptionsInput): Boolean" in sdl
    totals = block(sdl, "input TotalsInput") + "\n"
    assert "  amount: Int!\n" in totals and "  currency: String\n" in totals
    options = block(sdl, "input OptionsInput") + "\n"
    assert "  express: Boolean\n" in options and "  note: String\n" in options


def test_dicts_generics_and_root_models_stay_json() -> None:
    class Loose(Action):
        """Loose inputs."""

        policy = "public"

        async def handle(
                        self,
            ctx: Context,
            meta: dict[str, Any],
            boxes: list[Box[int]],
            skus: Skus | None = None,
            headers: Headers | None = None,
            clashing: Clashing | None = None,
        ) -> None:
            return None

    sdl = sdl_for(Loose)
    assert "loose(meta: JSON!, boxes: [JSON!]!, skus: JSON, headers: JSON, clashing: JSON): Boolean" in sdl
    assert "input " not in sdl


def test_one_shared_input_type_and_a_stable_schema() -> None:
    class AddItems(Action):
        """Add items."""

        policy = "public"

        async def handle(self, ctx: Context, items: list[LineItem]) -> None:
            return None

    class PriceItem(Action):
        """Price one item."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, item: LineItem, alternatives: list[LineItem] | None = None) -> int:
            return 0

    sdl = sdl_for(AddItems, PriceItem)
    assert sdl.count("input LineItemInput {") == 1
    assert "priceItem(item: LineItemInput!, alternatives: [LineItemInput!]): Int" in sdl
    assert sdl_for(AddItems, PriceItem) == sdl


def test_two_classes_with_one_name_are_a_configuration_error() -> None:
    first = LineItem

    class LineItem2(BaseModel):
        sku: str

    LineItem2.__name__ = "LineItem"

    class Mixed(Action):
        """Mixed."""

        policy = "public"

        async def handle(self, ctx: Context, a: list[first], b: list[LineItem2]) -> None:  # pyright: ignore[reportInvalidTypeForm]
            return None

    with pytest.raises(ConfigurationError, match="LineItemInput"):
        sdl_for(Mixed)


def test_input_name_clashing_with_a_model_type_is_a_configuration_error() -> None:
    class Widget(BaseModel):
        size: int

    class WidgetInput(Model):
        size: int

    try:

        class MakeWidget(Action):
            """Make a widget."""

            policy = "public"

            async def handle(self, ctx: Context, widget: Widget) -> WidgetInput:
                return WidgetInput(size=widget.size)

        with pytest.raises(ConfigurationError, match="WidgetInput"):
            sdl_for(MakeWidget)
    finally:
        registry.unregister("WidgetInput")


class Aliased(BaseModel):
    """Aliases REST accepts in other ways."""

    first: int = Field(validation_alias=AliasChoices("one", "uno"))
    second: int = Field(alias="two")


class ByName(BaseModel):
    model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)

    third: int = Field(alias="three")


class Pathed(BaseModel):
    deep: int = Field(validation_alias=AliasPath("a", 0))


def test_rest_keys_follow_what_pydantic_accepts() -> None:
    class Keys(Action):
        """Keys."""

        policy = "public"

        async def handle(self, ctx: Context, aliased: Aliased, by_name: ByName, pathed: Pathed) -> None:
            return None

    builder = graphql_door._Builder((spec_for(Keys),))  # pyright: ignore[reportPrivateUsage]
    assert [f.key for f in builder.input_fields[builder.input_class(Aliased)]] == ["one", "two"]  # pyright: ignore[reportArgumentType]
    assert [f.key for f in builder.input_fields[builder.input_class(ByName)]] == ["third"]  # pyright: ignore[reportArgumentType]
    # An AliasPath has no flat key: the class stays JSON.
    assert builder.input_class(Pathed) is None
    for model, values in ((Aliased, {"one": 1, "two": 2}), (ByName, {"third": 3})):
        model.model_validate(values)  # the keys really are what Pydantic accepts


# --- execution ------------------------------------------------------------------------------------


def _settings(tmp_path: Path) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/inputs.db"
    return Settings(database_url=url, app_key=SECRET)


received: list[Any] = []


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    received.clear()

    class TakeItems(Action):
        """Take items (and report what the action received)."""

        policy = "public"

        async def handle(
            self, ctx: Context, items: list[LineItem], shipment: Shipment | None = None, totals: list[Totals] | None = None,
            options: Options | None = None,
            priced: list[Priced] | None = None,
            camel_priced: list[CamelPriced] | None = None,
            shouted: Shouted | None = None,
            named: Named | None = None,
        ) -> int:
            received.append({"items": items, "shipment": shipment, "totals": totals, "options": options, "priced": priced, "generated": (camel_priced, shouted, named)})
            return len(items)

    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


TAKE = (
    "mutation($items: [LineItemInput!]!, $shipment: ShipmentInput, $totals: [TotalsInput!], $options: OptionsInput,"
    " $priced: [PricedInput!], $camelPriced: [CamelPricedInput!], $shouted: ShoutedInput, $named: NamedInput)"
    " { takeItems(items: $items, shipment: $shipment, totals: $totals, options: $options, priced: $priced,"
    " camelPriced: $camelPriced, shouted: $shouted, named: $named) }"
)


async def gql(client: httpx.AsyncClient, query: str, **variables: Any) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def codes(body: dict[str, Any]) -> list[str]:
    return [error["extensions"]["code"] for error in body.get("errors") or []]


async def test_valid_nested_lists_reach_the_action_as_validated_models(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        TAKE,
        items=[
            {"sku": "a", "quantity": 2, "unitPrice": "3.10", "giftNote": "hi", "wantedBy": "2026-01-02T03:04:05Z"},
            {"sku": "b", "quantity": 1, "unitPrice": "1", "giftNote": None, "colour": "blue", "extra": {"k": [1]}},
        ],
        shipment={"address": {"street": "1 Road"}, "parcels": [[{"weight": 1}], [{"weight": 2}, {"weight": 3}]]},
        totals=[{"amount": 5}, {"amount": 6, "currency": "GBP"}],
    )
    assert body == {"data": {"takeItems": 2}}, body
    [got] = received
    first, second = got["items"]
    assert isinstance(first, LineItem) and isinstance(second, LineItem)
    assert first.unit_price == Decimal("3.10") and first.gift_note == "hi"
    assert first.wanted_by is not None and first.wanted_by.year == 2026
    assert first.colour == "red" and first.tags == [] and first.extra is None  # omitted: Pydantic defaults
    assert second.gift_note is None and second.colour == "blue" and second.extra == {"k": [1]}
    shipment = got["shipment"]
    assert isinstance(shipment, Shipment) and shipment.address.city == "London" and shipment.backup is None
    assert [[p.weight for p in row] for row in shipment.parcels] == [[1], [2, 3]]
    assert got["totals"] == [{"amount": 5}, {"amount": 6, "currency": "GBP"}]


async def test_explicit_null_is_passed_as_none(client: httpx.AsyncClient) -> None:
    body = await gql(client, TAKE, items=[{"sku": "a", "quantity": 1, "unitPrice": "1"}], options={"note": None})
    assert body == {"data": {"takeItems": 1}}, body
    assert received[0]["options"] == {"note": None}  # sent as null: present; `express` omitted: absent

    body = await gql(client, TAKE, items=[{"sku": "a", "quantity": 1, "unitPrice": "1", "extra": None, "colour": None}])
    # `colour` is not nullable in the model: null reaches Pydantic (exactly as over REST) and fails there.
    assert codes(body) == ["validation_error"]
    details = body["errors"][0]["extensions"]["details"]
    assert [d["loc"] for d in details] == [["items", 0, "colour"]]


async def test_invalid_item_is_a_validation_error_at_its_index(client: httpx.AsyncClient) -> None:
    body = await gql(
        client, TAKE, items=[{"sku": "a", "quantity": 1, "unitPrice": "1"}, {"sku": "b", "quantity": 0, "unitPrice": "1.234"}]
    )
    assert codes(body) == ["validation_error"]
    details = body["errors"][0]["extensions"]["details"]
    assert sorted(tuple(d["loc"]) for d in details) == [("items", 1, "price"), ("items", 1, "quantity")]
    assert received == []


async def test_schema_type_errors_are_bad_request(client: httpx.AsyncClient) -> None:
    for item in (
        {"sku": "a", "quantity": "many", "unitPrice": "1"},  # wrong scalar
        {"sku": "a", "unitPrice": "1"},  # missing non-null field
        {"sku": "a", "quantity": 1, "unitPrice": "1", "colur": "red"},  # unknown field
    ):
        body = await gql(client, TAKE, items=[item])
        assert codes(body) == ["bad_request"], item
    assert received == []


async def test_rest_and_graphql_give_the_same_details(client: httpx.AsyncClient) -> None:
    rest_items = [
        {"sku": "", "quantity": 1, "price": "1"},
        {"sku": "b", "quantity": -1, "price": "1.001", "giftWrapNote": None},
    ]
    graphql_items = [
        {"sku": "", "quantity": 1, "unitPrice": "1"},
        {"sku": "b", "quantity": -1, "unitPrice": "1.001", "giftNote": None},
    ]
    rest = await client.post("/api/take-items", json={"items": rest_items})
    assert rest.status_code == 422, rest.text
    rest_details = rest.json()["error"]["details"]
    body = await gql(client, TAKE, items=graphql_items)
    assert codes(body) == ["validation_error"]
    assert body["errors"][0]["extensions"]["details"] == rest_details
    assert sorted(tuple(d["loc"]) for d in rest_details) == [
        ("items", 0, "sku"),
        ("items", 1, "price"),
        ("items", 1, "quantity"),
    ]


async def test_typed_dict_aliases_behave_as_over_rest(client: httpx.AsyncClient) -> None:
    """A Pydantic alias on a TypedDict key (through `Annotated`) is the key REST sends."""
    item = {"sku": "a", "quantity": 1, "unitPrice": "1"}
    rest_item = {"sku": "a", "quantity": 1, "price": "1"}
    valid = await gql(client, TAKE, items=[item], priced=[{"unitPrice": 3, "code": "ab"}, {"unitPrice": 4}])
    assert valid == {"data": {"takeItems": 1}}, valid
    rest_valid = await client.post("/api/take-items", json={"items": [rest_item], "priced": [{"price": 3, "sku": "ab"}, {"price": 4}]})
    assert rest_valid.status_code == 200, rest_valid.text
    assert received[0]["priced"] == received[1]["priced"] == [{"unit_price": 3, "code": "ab"}, {"unit_price": 4}]

    invalid = await gql(client, TAKE, items=[item], priced=[{"unitPrice": 0, "code": "x"}])
    rest_invalid = await client.post("/api/take-items", json={"items": [rest_item], "priced": [{"price": 0, "sku": "x"}]})
    assert rest_invalid.status_code == 422, rest_invalid.text
    rest_details = rest_invalid.json()["error"]["details"]
    assert codes(invalid) == ["validation_error"]
    assert invalid["errors"][0]["extensions"]["details"] == rest_details
    assert sorted(tuple(d["loc"]) for d in rest_details) == [("priced", 0, "price"), ("priced", 0, "sku")]


def test_typed_dict_alias_path_stays_json() -> None:
    class Deep(TypedDict):
        value: Annotated[int, Field(validation_alias=AliasPath("a", 0))]

    class TakeDeep(Action):
        """Take a deep value."""

        policy = "public"

        async def handle(self, ctx: Context, deep: Deep) -> None:
            return None

    assert "takeDeep(deep: JSON!): Boolean" in sdl_for(TakeDeep)


async def test_typed_dict_alias_generators_behave_as_over_rest(client: httpx.AsyncClient) -> None:
    """Keys come from what Pydantic validates: a callable or `AliasGenerator` alias generator, and
    `validate_by_alias=False`, give the key REST sends."""
    item = {"sku": "a", "quantity": 1, "unitPrice": "1"}
    rest_item = {"sku": "a", "quantity": 1, "price": "1"}
    graphql_values = {
        "camelPriced": [{"unitPrice": 3, "skuCode": "ab"}, {"unitPrice": 4}],
        "shouted": {"unitPrice": 5},
        "named": {"unitPrice": 6},
    }
    rest_values = {
        "camel_priced": [{"unitPrice": 3, "skuCode": "ab"}, {"unitPrice": 4}],
        "shouted": {"UNIT_PRICE": 5},
        "named": {"unit_price": 6},
    }
    valid = await gql(client, TAKE, items=[item], **graphql_values)
    assert valid == {"data": {"takeItems": 1}}, valid
    rest_valid = await client.post("/api/take-items", json={"items": [rest_item], **rest_values})
    assert rest_valid.status_code == 200, rest_valid.text
    expected = ([{"unit_price": 3, "sku_code": "ab"}, {"unit_price": 4}], {"unit_price": 5}, {"unit_price": 6})
    assert received[0]["generated"] == received[1]["generated"] == expected

    invalid = await gql(client, TAKE, items=[item], camelPriced=[{"unitPrice": 0}], shouted={"unitPrice": 0})
    rest_invalid = await client.post(
        "/api/take-items", json={"items": [rest_item], "camel_priced": [{"unitPrice": 0}], "shouted": {"UNIT_PRICE": 0}}
    )
    assert rest_invalid.status_code == 422, rest_invalid.text
    rest_details = rest_invalid.json()["error"]["details"]
    assert codes(invalid) == ["validation_error"]
    assert invalid["errors"][0]["extensions"]["details"] == rest_details
    assert sorted(tuple(d["loc"]) for d in rest_details) == [("camel_priced", 0, "unitPrice"), ("shouted", "UNIT_PRICE")]


def test_recursive_typed_dict_is_an_input_object() -> None:
    class Plant(Action):
        """Plant a tree."""

        policy = "public"

        async def handle(self, ctx: Context, tree: Tree) -> None:
            return None

    sdl = sdl_for(Plant)
    assert "plant(tree: TreeInput!): Boolean" in sdl
    assert "  kids: [TreeInput!]!" in block(sdl, "input TreeInput")



# --- TypedDicts without a config inherit the enclosing one ----------------------------------------


class Plain(TypedDict):
    """No config of its own: Pydantic validates it with the enclosing config."""

    unit_price: Annotated[int, Field(gt=0)]


@with_config(ConfigDict(extra="forbid"))
class Wrapper(TypedDict):
    """Its own config (default aliasing), passed on to `Plain`."""

    plain: Plain


@with_config(ConfigDict(alias_generator=to_camel))
class CamelWrapper(TypedDict):
    plain: Plain


class CamelParent(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel)

    first_plain: Plain
    more_plains: list[Plain]
    wrapped: Wrapper | None = None


class PlainParent(BaseModel):
    first_plain: Plain


@dataclass
class Holder:
    """A dataclass without a config passes the enclosing one on, as a TypedDict does."""

    plain: Plain


class CamelHolderParent(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel)

    holder: Holder


def test_aliasing_inherited_through_a_dataclass_leaves_the_typed_dict_json() -> None:
    class Hold(Action):
        """Hold."""

        policy = "public"

        async def handle(self, ctx: Context, parent: CamelHolderParent, plain: Plain) -> None:
            return None

    assert "hold(parent: CamelHolderParentInput!, plain: JSON!): Boolean" in sdl_for(Hold)
    CamelHolderParent.model_validate({"holder": {"plain": {"unitPrice": 1}}})  # what Pydantic really does


def test_inherited_aliasing_leaves_the_typed_dict_json() -> None:
    class Inherit(Action):
        """`CamelParent`'s alias generator reaches its `Plain` fields."""

        policy = "public"

        async def handle(self, ctx: Context, parent: CamelParent) -> None:
            return None

    class Elsewhere(Action):
        """The same classes under default configs only keep their input types."""

        policy = "public"

        async def handle(self, ctx: Context, other: PlainParent, plain: Plain, wrapper: Wrapper) -> None:
            return None

    class Mixed(Action):
        """Pydantic shares one definition of `Plain` across the whole input model, nested models
        included: next to `CamelParent`, every `Plain` may be validated camelCase."""

        policy = "public"

        async def handle(self, ctx: Context, parent: CamelParent, other: PlainParent, plain: Plain) -> None:
            return None

    class Cached(Action):
        """A camel TypedDict holding `Plain` taints every `Plain` of the same input model."""

        policy = "public"

        async def handle(self, ctx: Context, camel: CamelWrapper, plain: list[Plain]) -> None:
            return None

    sdl = sdl_for(Inherit, Elsewhere, Mixed, Cached)
    assert "inherit(parent: CamelParentInput!): Boolean" in sdl
    parent = block(sdl, "input CamelParentInput") + "\n"
    assert "  firstPlain: JSON!\n" in parent and "  morePlains: [JSON!]!\n" in parent and "  wrapped: JSON\n" in parent
    assert "elsewhere(other: PlainParentInput!, plain: PlainInput!, wrapper: WrapperInput!): Boolean" in sdl
    assert "  firstPlain: PlainInput!\n" in block(sdl, "input PlainParentInput") + "\n"
    assert "  plain: PlainInput!\n" in block(sdl, "input WrapperInput") + "\n"
    assert "mixed(parent: CamelParentInput!, other: JSON!, plain: JSON!): Boolean" in sdl
    assert "cached(camel: CamelWrapperInput!, plain: [JSON!]!): Boolean" in sdl
    assert "  plain: JSON!\n" in block(sdl, "input CamelWrapperInput") + "\n"


@pytest.fixture
async def inherit_client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    received.clear()

    class TakeParent(Action):
        """Take a parent whose alias generator reaches its TypedDicts."""

        policy = "public"

        async def handle(self, ctx: Context, parent: CamelParent, plain: Plain | None = None) -> int:
            received.append({"parent": parent, "plain": plain})
            return 1

    class TakeDefault(Action):
        """Take `Plain` under default configs only."""

        policy = "public"

        async def handle(self, ctx: Context, other: PlainParent, plain: list[Plain]) -> int:
            received.append({"other": other, "plain": plain})
            return 2

    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


TAKE_PARENT = "mutation($parent: CamelParentInput!, $plain: JSON) { takeParent(parent: $parent, plain: $plain) }"
TAKE_DEFAULT = "mutation($other: PlainParentInput!, $plain: [PlainInput!]!) { takeDefault(other: $other, plain: $plain) }"


async def test_inherited_aliasing_behaves_as_over_rest(inherit_client: httpx.AsyncClient) -> None:
    client = inherit_client
    # Pydantic validates every `Plain` of this input model camelCase (the generator reaches it
    # through `CamelParent`, and the definition is shared); GraphQL sends them as JSON, unchanged.
    parent = {"firstPlain": {"unitPrice": 1}, "morePlains": [{"unitPrice": 2}], "wrapped": {"plain": {"unitPrice": 3}}}
    valid = await gql(client, TAKE_PARENT, parent=parent, plain={"unitPrice": 4})
    assert valid == {"data": {"takeParent": 1}}, valid
    rest_valid = await client.post("/api/take-parent", json={"parent": parent, "plain": {"unitPrice": 4}})
    assert rest_valid.status_code == 200, rest_valid.text
    assert len(received) == 2
    for got in received:
        assert got["parent"].first_plain == {"unit_price": 1} and got["parent"].more_plains == [{"unit_price": 2}]
        assert got["plain"] == {"unit_price": 4}

    bad = {"firstPlain": {"unitPrice": 0}, "morePlains": [{"unit_price": 2}]}
    invalid = await gql(client, TAKE_PARENT, parent=bad, plain={"unitPrice": 0})
    rest_invalid = await client.post("/api/take-parent", json={"parent": bad, "plain": {"unitPrice": 0}})
    assert rest_invalid.status_code == 422, rest_invalid.text
    rest_details = rest_invalid.json()["error"]["details"]
    assert codes(invalid) == ["validation_error"]
    assert invalid["errors"][0]["extensions"]["details"] == rest_details
    assert {tuple(d["loc"]) for d in rest_details} >= {("parent", "firstPlain", "unitPrice"), ("plain", "unitPrice")}


async def test_default_config_keeps_the_typed_dict_typed(inherit_client: httpx.AsyncClient) -> None:
    client = inherit_client
    valid = await gql(client, TAKE_DEFAULT, other={"firstPlain": {"unitPrice": 1}}, plain=[{"unitPrice": 2}])
    assert valid == {"data": {"takeDefault": 2}}, valid
    rest_valid = await client.post("/api/take-default", json={"other": {"first_plain": {"unit_price": 1}}, "plain": [{"unit_price": 2}]})
    assert rest_valid.status_code == 200, rest_valid.text
    for got in received:
        assert got["other"].first_plain == {"unit_price": 1} and got["plain"] == [{"unit_price": 2}]

    invalid = await gql(client, TAKE_DEFAULT, other={"firstPlain": {"unitPrice": 0}}, plain=[{"unitPrice": 0}])
    rest_invalid = await client.post("/api/take-default", json={"other": {"first_plain": {"unit_price": 0}}, "plain": [{"unit_price": 0}]})
    assert rest_invalid.status_code == 422, rest_invalid.text
    rest_details = rest_invalid.json()["error"]["details"]
    assert codes(invalid) == ["validation_error"]
    assert invalid["errors"][0]["extensions"]["details"] == rest_details
    assert sorted(tuple(d["loc"]) for d in rest_details) == [("other", "first_plain", "unit_price"), ("plain", 0, "unit_price")]


# --- cycles of required input objects -------------------------------------------------------------
#
# GraphQL refuses an input object that cannot be given a finite value: one reaching itself through
# fields that are each a non-null input object (a list, even non-null, can be empty; a nullable
# field can be null). The field closing such a cycle is `JSON` (still non-null) instead.


class CycleA(BaseModel):
    """Reaches itself through `CycleB.a`."""

    name: str = Field(validation_alias="title")
    b: "CycleB"


class CycleB(BaseModel):
    a: CycleA
    note: str | None = None


class Chain(BaseModel):
    label: str
    next: "Chain"


class Ping(BaseModel):
    pong: "Pong"


class Pong(BaseModel):
    ping: Ping | None = None  # the nullable link: a finite value exists


class Branch(BaseModel):
    label: str
    children: list["Branch"]  # an empty list ends it


CycleA.model_rebuild()  # resolve the forward references, as an app would before using them
Ping.model_rebuild()


class IntoCycle(BaseModel):
    """Not on the cycle itself, only pointing into it."""

    a: CycleA


class AaaInto(BaseModel):
    """Points into the A/B cycle from the other side, and its type name sorts before both."""

    b: CycleB


class Tri1(BaseModel):
    to2: "Tri2"


class Tri2(BaseModel):
    to3: "Tri3"
    back1: Tri1  # a second cycle through the same types


class Tri3(BaseModel):
    to1: Tri1


Tri1.model_rebuild()
Tri2.model_rebuild()


class Knot(BaseModel):
    """A required cycle with a finite value after all: `{"title": ...}` without `loop` is a leaf."""

    label: str = Field(validation_alias="title")
    loop: "Loop"

    @model_validator(mode="wrap")
    @classmethod
    def leaf(cls, data: Any, handler: ModelWrapValidatorHandler["Knot"]) -> "Knot":
        if isinstance(data, dict) and "loop" not in data and isinstance(data.get("title"), str):  # pyright: ignore[reportUnknownMemberType]
            return cls.model_construct(label=cast(str, data["title"]))
        return handler(data)


class Loop(BaseModel):
    knot: Knot


Knot.model_rebuild()


def test_a_required_cycle_is_closed_by_a_json_field() -> None:
    class Loop(Action):
        """Loop."""

        policy = "public"

        async def handle(self, ctx: Context, a: CycleA, into: IntoCycle | None = None) -> None:
            return None

    sdl = sdl_for(Loop)
    assert "loop(a: CycleAInput!, into: IntoCycleInput): Boolean" in sdl
    assert "  b: CycleBInput!\n" in block(sdl, "input CycleAInput") + "\n"
    cycle_b = block(sdl, "input CycleBInput") + "\n"
    assert "  a: JSON!\n" in cycle_b and "  note: String\n" in cycle_b
    assert "  a: CycleAInput!\n" in block(sdl, "input IntoCycleInput") + "\n"
    assert sdl_for(Loop) == sdl


def test_the_closing_field_does_not_depend_on_the_actions() -> None:
    class LoopFromA(Action):
        """Enters the cycle at `CycleA`."""

        policy = "public"

        async def handle(self, ctx: Context, a: CycleA) -> None:
            return None

    class LoopFromB(Action):
        """Enters the cycle at `CycleB`."""

        policy = "public"

        async def handle(self, ctx: Context, b: CycleB) -> None:
            return None

    # Walked from the types sorted by name: `CycleAInput` first, so `CycleBInput.a` closes it,
    # whichever end an action enters at (entered at `CycleB` only, `CycleAInput` is then unused).
    for sdl in (sdl_for(LoopFromA), sdl_for(LoopFromB), sdl_for(LoopFromA, LoopFromB)):
        assert "  a: JSON!\n" in block(sdl, "input CycleBInput") + "\n"
    assert "  b: CycleBInput!\n" in block(sdl_for(LoopFromA), "input CycleAInput") + "\n"
    assert "input CycleAInput" not in sdl_for(LoopFromB)
    both = sdl_for(LoopFromA, LoopFromB)
    assert "  b: CycleBInput!\n" in block(both, "input CycleAInput") + "\n"
    reordered = sdl_for(LoopFromB, LoopFromA)  # root fields follow the actions; the input types do not
    for header in ("input CycleAInput", "input CycleBInput"):
        assert block(reordered, header) == block(both, header)
    assert reordered.split("type Mutation", 1)[0] == both.split("type Mutation", 1)[0]


def test_an_unrelated_type_pointing_into_the_cycle_does_not_move_the_closing_field() -> None:
    class UsesA(Action):
        """Uses A."""

        policy = "public"

        async def handle(self, ctx: Context, a: CycleA) -> None:
            return None

    class UsesAaaInto(Action):
        """`AaaIntoInput` sorts first and enters the cycle at `CycleB`."""

        policy = "public"

        async def handle(self, ctx: Context, into: AaaInto) -> None:
            return None

    for sdl in (sdl_for(UsesA), sdl_for(UsesA, UsesAaaInto), sdl_for(UsesAaaInto, UsesA)):
        assert "  b: CycleBInput!\n" in block(sdl, "input CycleAInput") + "\n"
        assert "  a: JSON!\n" in block(sdl, "input CycleBInput") + "\n"
    assert "  b: CycleBInput!\n" in block(sdl_for(UsesA, UsesAaaInto), "input AaaIntoInput") + "\n"


def test_a_required_self_reference_is_json() -> None:
    class Follow(Action):
        """Follow."""

        policy = "public"

        async def handle(self, ctx: Context, chain: Chain) -> None:
            return None

    sdl = sdl_for(Follow)
    assert "follow(chain: ChainInput!): Boolean" in sdl
    chain = block(sdl, "input ChainInput") + "\n"
    assert "  label: String!\n" in chain and "  next: JSON!\n" in chain


def test_cycles_a_finite_value_can_end_stay_typed() -> None:
    class Bounce(Action):
        """Bounce."""

        policy = "public"

        async def handle(self, ctx: Context, ping: Ping, branch: Branch) -> None:
            return None

    sdl = sdl_for(Bounce)
    assert "bounce(ping: PingInput!, branch: BranchInput!): Boolean" in sdl
    assert "  pong: PongInput!\n" in block(sdl, "input PingInput") + "\n"
    assert "  ping: PingInput\n" in block(sdl, "input PongInput") + "\n"
    assert "  children: [BranchInput!]!\n" in block(sdl, "input BranchInput") + "\n"
    assert "JSON" not in sdl


def test_the_schema_with_cycles_is_the_same_under_every_hash_seed() -> None:
    """Stability, not a probe for one mechanism: two overlapping cycles, a self-reference and types
    pointing into a cycle from either side, built in separate interpreters with different seeds."""
    script = (
        "from bast import Action, Context\n"
        "from bast import graphql as g\n"
        "from bast.actions import spec_for\n"
        "from tests.test_graphql_inputs import AaaInto, Chain, CycleA, IntoCycle, Tri1, Tri3\n"
        "class Seeded(Action):\n"
        "    'Seeded.'\n"
        "    policy = 'public'\n"
        "    async def handle(self, ctx: Context, into: IntoCycle, tri: Tri3, aaa: AaaInto, chain: Chain, a: CycleA, tri1: Tri1) -> None:\n"
        "        return None\n"
        "print(g.build_schema([spec_for(Seeded)]))\n"
    )
    root = Path(__file__).resolve().parent.parent
    outputs: set[str] = set()
    for seed in ("0", "1", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run([sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
        outputs.add(done.stdout)
    assert len(outputs) == 1
    [sdl] = outputs
    assert "  a: JSON!\n" in block(sdl, "input CycleBInput") + "\n"
    # Walked from `Tri1Input`, the smallest name in its component, whichever type the action names.
    assert "  to2: Tri2Input!\n" in block(sdl, "input Tri1Input") + "\n"
    tri2 = block(sdl, "input Tri2Input") + "\n"
    assert "  to3: Tri3Input!\n" in tri2 and "  back1: JSON!\n" in tri2
    assert "  to1: JSON!\n" in block(sdl, "input Tri3Input") + "\n"


@pytest.fixture
async def cycle_client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    received.clear()

    class TakeCycle(Action):
        """Take a value of a required cycle (none is finite: every value is invalid)."""

        policy = "public"

        async def handle(self, ctx: Context, a: CycleA, chain: Chain | None = None) -> int:
            received.append({"a": a, "chain": chain})
            return 1

    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


TAKE_CYCLE = "mutation($a: CycleAInput!, $chain: ChainInput) { takeCycle(a: $a, chain: $chain) }"


async def test_a_json_closing_field_behaves_as_over_rest(cycle_client: httpx.AsyncClient) -> None:
    client = cycle_client
    # Inside the JSON field the client writes REST keys (`title`, not `name`), as it would over REST.
    for inner, chain in (
        ({"title": 1, "b": {"a": {"title": "deep"}}}, {"label": "x", "next": {"label": 2}}),
        ({"name": "not a REST key"}, None),
        ("not an object", {"label": "x", "next": ["not an object"]}),
    ):
        graphql_a = {"name": "top", "b": {"a": inner, "note": "n"}}
        rest_a = {"title": "top", "b": {"a": inner, "note": "n"}}
        rest_body: dict[str, Any] = {"a": rest_a} if chain is None else {"a": rest_a, "chain": chain}
        rest = await client.post("/api/take-cycle", json=rest_body)
        assert rest.status_code == 422, rest.text
        rest_details = rest.json()["error"]["details"]
        body = await gql(client, TAKE_CYCLE, a=graphql_a, chain=chain)
        assert codes(body) == ["validation_error"], body
        assert body["errors"][0]["extensions"]["details"] == rest_details
        assert any(tuple(d["loc"][:3]) == ("a", "b", "a") for d in rest_details), rest_details
    assert received == []


@pytest.fixture
async def knot_client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    received.clear()

    class TakeKnot(Action):
        """Take a knot (a required cycle a finite value fills)."""

        policy = "public"

        async def handle(self, ctx: Context, knot: Knot) -> str:
            received.append(knot)
            return f"{knot.label}/{knot.loop.knot.label}"

    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_a_json_closing_field_reaches_the_action_as_over_rest(knot_client: httpx.AsyncClient) -> None:
    client = knot_client
    introspect = '{ __type(name: "LoopInput") { inputFields { name type { kind ofType { name } } } } }'
    schema = await gql(client, introspect)
    assert schema["data"]["__type"]["inputFields"] == [{"name": "knot", "type": {"kind": "NON_NULL", "ofType": {"name": "JSON"}}}]
    # The JSON field carries the leaf with its REST key (`title`), as the REST body does.
    body = await gql(
        client, "mutation($knot: KnotInput!) { takeKnot(knot: $knot) }", knot={"label": "top", "loop": {"knot": {"title": "leaf"}}}
    )
    rest = await client.post("/api/take-knot", json={"knot": {"title": "top", "loop": {"knot": {"title": "leaf"}}}})
    assert rest.status_code == 200, rest.text
    assert body == {"data": {"takeKnot": "top/leaf"}}, body
    over_graphql, over_rest = received
    assert (over_graphql.label, over_graphql.loop.knot.label) == (over_rest.label, over_rest.loop.knot.label) == ("top", "leaf")


# --- string forward references Pydantic has not resolved yet ---------------------------------------
#
# A model annotated with a string naming a class defined after it stays incomplete until it is
# rebuilt (Pydantic does that lazily, at its first validation). The schema resolves it as Pydantic
# would, so the field is typed whether or not the app happened to rebuild the model. Each test runs
# the classes in a fresh module, so no other test can have rebuilt them first.

FORWARD_SOURCE = '''
from typing import TypedDict

from pydantic import BaseModel, Field

from bast import Action, Context

received = []


class Basket(TypedDict):
    """A TypedDict whose key names a model defined after it."""

    order: "Order"


class Order(BaseModel):
    """Names `Customer` before it exists, and is never rebuilt."""

    reference: str = Field(validation_alias="ref", min_length=2)
    customer: "Customer"
    gift: "Customer | None" = None


class Customer(BaseModel):
    name: str = Field(min_length=1)
    last_order: Order | None = None


class Alpha(BaseModel):
    """A required cycle through a forward reference: `Alpha.beta` -> `Beta.alpha` -> `Alpha`."""

    beta: "Beta"


class Beta(BaseModel):
    alpha: Alpha


class TakeOrder(Action):
    """Take an order (and report what the action received)."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order, basket: Basket | None = None) -> str:
        received.append((order, basket))
        return order.customer.name


class Spin(Action):
    """Spin."""

    policy = "public"

    async def handle(self, ctx: Context, alpha: Alpha) -> None:
        return None
'''

BROKEN_SOURCE = '''
from pydantic import BaseModel

from bast import Action, Context


class Dangling(BaseModel):
    """Names a class that does not exist anywhere."""

    label: str
    ghost: "Nowhere"
    maybe: "Nowhere | None" = None


class Dangle(Action):
    """Dangle."""

    policy = "public"

    async def handle(self, ctx: Context, dangling: Dangling | None = None) -> int:
        return 0


class Partial(BaseModel):
    """One reference that resolves (later) and one that never does."""

    good: "LaterNG"
    bad: "Nowhere"


class Unparametrizable(BaseModel):
    """Names `LaterNG[int]`, but `LaterNG` (defined after the action) is not generic."""

    value: "LaterNG[int]"


class Odds(Action):
    """Odds."""

    policy = "public"

    async def handle(self, ctx: Context, partial: Partial | None = None, odd: Unparametrizable | None = None) -> int:
        return 0


class LaterNG(BaseModel):
    v: int
'''

_forward_modules = iter(range(1_000_000))


def forward_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`FORWARD_SOURCE` run as a new module (so its models have never been rebuilt)."""
    name = f"tests._forward_refs_{next(_forward_modules)}"
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    exec(FORWARD_SOURCE, module.__dict__)  # noqa: S102
    assert not module.Order.__pydantic_complete__ and not module.Alpha.__pydantic_complete__
    return module


def broken_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`BROKEN_SOURCE` run as a new module: actions whose inputs Pydantic can never validate, kept
    apart from `FORWARD_SOURCE`'s because an app refuses to start with one of them registered."""
    name = f"tests._broken_refs_{next(_forward_modules)}"
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    exec(BROKEN_SOURCE, module.__dict__)  # noqa: S102
    assert not module.Dangling.__pydantic_complete__
    return module


def test_mutually_referencing_models_are_typed_without_a_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    module = forward_module(monkeypatch)
    sdl = sdl_for(module.TakeOrder)
    assert "takeOrder(order: OrderInput!, basket: BasketInput): String" in sdl
    order = block(sdl, "input OrderInput") + "\n"
    assert "  customer: CustomerInput!\n" in order and "  gift: CustomerInput\n" in order
    assert "  lastOrder: OrderInput\n" in block(sdl, "input CustomerInput") + "\n"
    assert "JSON" not in sdl


def test_a_typed_dict_key_naming_a_later_model_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    module = forward_module(monkeypatch)
    sdl = sdl_for(module.TakeOrder)
    assert "  order: OrderInput!\n" in block(sdl, "input BasketInput") + "\n"
    assert "  customer: CustomerInput!\n" in block(sdl, "input OrderInput") + "\n"


def test_a_required_cycle_through_a_forward_reference_is_closed_by_the_name_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    module = forward_module(monkeypatch)
    sdl = sdl_for(module.Spin)
    # `AlphaInput` has the smallest name: walked from it, `BetaInput.alpha` closes the cycle.
    assert "  beta: BetaInput!\n" in block(sdl, "input AlphaInput") + "\n"
    assert "  alpha: JSON!\n" in block(sdl, "input BetaInput") + "\n"


def test_an_unresolvable_reference_stays_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The schema built directly types the field `JSON`; an app refuses to start on such an action
    (tests/test_input_completeness.py), before it builds its schema."""
    module = broken_module(monkeypatch)
    sdl = sdl_for(module.Dangle)
    dangling = block(sdl, "input DanglingInput") + "\n"
    assert "  label: String!\n" in dangling and "  ghost: JSON!\n" in dangling and "  maybe: JSON\n" in dangling
    assert not module.Dangling.__pydantic_complete__  # the failed rebuild left it as it was
    sys.modules.pop(APP_MODULE, None)
    with pytest.raises(ConfigurationError, match="Action Dangle: Dangling refers to 'Nowhere'"):
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))


class Odd(BaseModel):
    opaque: "Opaque"  # resolves (later), but to a type Pydantic cannot validate


class Opaque:
    """A plain class: Pydantic has no schema for it."""


def test_a_reference_to_a_type_pydantic_cannot_validate_does_not_crash() -> None:
    """An action using `Odd` is refused when it is defined; describing the class directly must
    still not raise. The failed rebuild leaves the model incomplete, but Pydantic has already
    swapped the resolved `Opaque` into the field, a type with no GraphQL shape: so `JSON`."""
    fields = graphql_door._model_fields(Odd)  # pyright: ignore[reportPrivateUsage]
    assert not Odd.__pydantic_complete__ and list(fields) == ["opaque"]
    builder = graphql_door._Builder(())  # pyright: ignore[reportPrivateUsage]
    assert builder.input_type(fields["opaque"].annotation) is graphql_door.JSON


def test_one_missing_name_leaves_every_unresolved_reference_of_the_model_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pydantic resolves a model's forward references all at once: one name it cannot find keeps
    the others unresolved too (it cannot validate the model either)."""
    module = broken_module(monkeypatch)
    partial = block(sdl_for(module.Odds), "input PartialInput") + "\n"
    assert "  good: JSON!\n" in partial and "  bad: JSON!\n" in partial


def test_a_rebuild_raising_anything_leaves_the_field_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """`LaterNG[int]` raises a plain `TypeError` when Pydantic evaluates it: the schema still builds,
    the field stays `JSON` (an app refuses to start on the action)."""
    module = broken_module(monkeypatch)
    sdl = sdl_for(module.Odds)
    assert "  value: JSON!\n" in block(sdl, "input UnparametrizableInput") + "\n"


def test_a_rebuild_refusing_the_namespace_argument_leaves_the_fields_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Should a Pydantic release drop the private `_types_namespace` argument, the field falls back to
    `JSON`, and the rebuild is not retried without it (that would resolve names in Bast's frame)."""
    module = forward_module(monkeypatch)
    calls: list[dict[str, Any]] = []

    def refuse(**kwargs: Any) -> None:
        calls.append(kwargs)
        raise TypeError("model_rebuild() got an unexpected keyword argument '_types_namespace'")

    monkeypatch.setattr(module.Order, "model_rebuild", refuse)
    order = block(sdl_for(module.TakeOrder), "input OrderInput") + "\n"
    assert "  customer: JSON!\n" in order and "  gift: JSON\n" in order
    assert calls and all(call.get("_types_namespace") == {} for call in calls)  # never without it


def test_a_local_class_named_before_it_exists_stays_json() -> None:
    """Pydantic keeps the namespace of the function a model is defined in as it was then, so a
    local class defined after it cannot be found later (Pydantic itself cannot validate the model
    until it is rebuilt where that name exists): the field stays `JSON`."""

    class Early(BaseModel):
        late: "Late"

    class Late(BaseModel):
        value: int

    class Hold(Action):
        """Hold."""

        policy = "public"

        async def handle(self, ctx: Context, early: Early) -> None:
            return None

    assert Late.model_fields  # defined, but after `Early`
    sdl = sdl_for(Hold)
    assert "  late: JSON!\n" in block(sdl, "input EarlyInput") + "\n"


def test_forward_references_give_the_same_schema_on_every_build(monkeypatch: pytest.MonkeyPatch) -> None:
    module, broken = forward_module(monkeypatch), broken_module(monkeypatch)
    first = sdl_for(module.TakeOrder, module.Spin, broken.Dangle)
    assert sdl_for(module.TakeOrder, module.Spin, broken.Dangle) == first
    reordered = sdl_for(broken.Dangle, module.Spin, module.TakeOrder)
    assert reordered.split("type Mutation", 1)[0] == first.split("type Mutation", 1)[0]
    script = (
        "import sys, types\n"
        "from bast import graphql as g\n"
        "from bast.actions import spec_for\n"
        "from tests.test_graphql_inputs import BROKEN_SOURCE, FORWARD_SOURCE\n"
        "module = types.ModuleType('forward'); sys.modules['forward'] = module\n"
        "exec(FORWARD_SOURCE, module.__dict__)\n"
        "broken = types.ModuleType('broken'); sys.modules['broken'] = broken\n"
        "exec(BROKEN_SOURCE, broken.__dict__)\n"
        "print(g.build_schema([spec_for(module.TakeOrder), spec_for(module.Spin), spec_for(broken.Dangle)]))\n"
    )
    root = Path(__file__).resolve().parent.parent
    outputs: set[str] = set()
    for seed in ("0", "1", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run([sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
        outputs.add(done.stdout)
    assert outputs == {first + "\n"}


@pytest.fixture
async def forward_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    module = forward_module(monkeypatch)
    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c, module
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


TAKE_ORDER = "mutation($order: OrderInput!, $basket: BasketInput) { takeOrder(order: $order, basket: $basket) }"


async def test_forward_referenced_inputs_behave_as_over_rest(forward_client: tuple[httpx.AsyncClient, Any]) -> None:
    client, module = forward_client
    graphql_order = {"reference": "r1", "customer": {"name": "Ada", "lastOrder": {"reference": "r0", "customer": {"name": "Bo"}}}}
    rest_order = {"ref": "r1", "customer": {"name": "Ada", "last_order": {"ref": "r0", "customer": {"name": "Bo"}}}}
    body = await gql(client, TAKE_ORDER, order=graphql_order, basket={"order": {"reference": "r2", "customer": {"name": "Cy"}}})
    assert body == {"data": {"takeOrder": "Ada"}}, body
    rest = await client.post(
        "/api/take-order", json={"order": rest_order, "basket": {"order": {"ref": "r2", "customer": {"name": "Cy"}}}}
    )
    assert rest.status_code == 200, rest.text
    (over_graphql, graphql_basket), (over_rest, rest_basket) = module.received
    assert over_graphql == over_rest and graphql_basket == rest_basket
    assert isinstance(over_graphql.customer, module.Customer) and over_graphql.customer.last_order.reference == "r0"

    invalid = await gql(client, TAKE_ORDER, order={"reference": "x", "customer": {"name": "", "lastOrder": None}})
    rest_invalid = await client.post("/api/take-order", json={"order": {"ref": "x", "customer": {"name": "", "last_order": None}}})
    assert rest_invalid.status_code == 422, rest_invalid.text
    rest_details = rest_invalid.json()["error"]["details"]
    assert codes(invalid) == ["validation_error"]
    assert invalid["errors"][0]["extensions"]["details"] == rest_details
    assert sorted(tuple(d["loc"]) for d in rest_details) == [("order", "customer", "name"), ("order", "ref")]
