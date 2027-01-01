"""`document_for`: the GraphQL document and variables for an action, read from the app's built schema
(tests/apps/testing_app.py, and the example shop for relations and its `CheckoutItemInput`)."""

import gc
import weakref
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import graphql
import pytest
from pydantic import BaseModel

from bast import Action, Bast, Context, Settings
from bast.actions import spec_for
from bast.database import engine as bast_db
from bast.graphql import build_schema, root_field
from bast.testing import graphql_docs
from bast.testing.doors import doors_for, find_spec
from bast.testing.graphql_docs import document_for

SHOP_MODULES = ["examples.shop.models", "examples.shop.policies", "examples.shop.actions"]


@pytest.fixture
def shop(settings: Settings, fresh_process: None, tmp_path: Path) -> Iterator[Bast]:
    """The example shop, built (not run): only its schema is read."""
    built = Bast(
        modules=SHOP_MODULES,
        config_package="examples.shop.config",
        settings=settings.model_copy(update={"queue_driver": "memory", "storage_root": str(tmp_path)}),
    )
    try:
        yield built
    finally:
        bast_db.reset()


def test_document_for_crud_get_uses_id_argument(app: Bast) -> None:
    document, variables = document_for(app.graphql_schema, find_spec(app, "get_gizmo"), {"gizmo_id": 3}, select=None)
    assert document == "query($id: Int!) { gizmo(id: $id) { id name createdAt updatedAt } }"
    assert variables == {"id": 3}


def test_document_for_list_selects_items_and_next_cursor(app: Bast) -> None:
    document, variables = document_for(app.graphql_schema, find_spec(app, "list_gizmos"), {"first": 2}, select=None)
    assert document == "query($first: Int) { gizmos(first: $first) { items { id name createdAt updatedAt } nextCursor } }"
    assert variables == {"first": 2}


def test_document_for_mutation_declares_only_given_inputs(app: Bast) -> None:
    spec = find_spec(app, "update_gizmo")
    document, variables = document_for(app.graphql_schema, spec, {"gizmo_id": 1}, select=None)
    assert document == "mutation($id: Int!) { updateGizmo(id: $id) { id name createdAt updatedAt } }"
    assert variables == {"id": 1}
    document, variables = document_for(app.graphql_schema, spec, {"gizmo_id": 1, "name": "cog"}, select=None)
    assert document.startswith("mutation($id: Int!, $name: String) { updateGizmo(id: $id, name: $name) {")
    assert variables == {"id": 1, "name": "cog"}


def test_document_for_a_scalar_result_has_no_selection(app: Bast) -> None:
    document, _ = document_for(app.graphql_schema, find_spec(app, "shout"), {"text": "hi"}, select=None)
    assert document == "query($text: String!) { shout(text: $text) }"
    document, _ = document_for(app.graphql_schema, find_spec(app, "delete_gizmo"), {"gizmo_id": 1}, select=None)
    assert document == "mutation($id: Int!) { deleteGizmo(id: $id) }"


def test_default_selection_has_no_relation_fields(shop: Bast) -> None:
    document, _ = document_for(shop.graphql_schema, find_spec(shop, "get_order"), {"order_id": 1}, select=None)
    selection = document.split("order(id: $id) { ", 1)[1].removesuffix(" } }").split()
    assert {"id", "customerId", "total", "status"} <= set(selection)
    order = graphql.build_schema(shop.graphql_schema.as_str()).get_type("Order")
    assert isinstance(order, graphql.GraphQLObjectType)
    relations = {name for name, field in order.fields.items() if isinstance(graphql.get_named_type(field.type), graphql.GraphQLObjectType)}
    assert relations, "the shop's Order has relation fields: the test needs one"
    assert not relations & set(selection)


def test_select_overrides_selection(app: Bast) -> None:
    document, _ = document_for(app.graphql_schema, find_spec(app, "list_gizmos"), {}, select="items { id } nextCursor")
    assert document == "query { gizmos { items { id } nextCursor } }"


def test_object_input_keys_are_camelcased(shop: Bast) -> None:
    inputs = {"customer_id": 1, "items": [{"sku": "TEA", "quantity": 3, "unit_price": Decimal("4.50")}]}
    document, variables = document_for(shop.graphql_schema, find_spec(shop, "checkout"), inputs, select="id")
    assert document == (
        "mutation($customerId: Int!, $items: [CheckoutItemInput!]!) { checkout(customerId: $customerId, items: $items) { id } }"
    )
    assert variables == {"customerId": 1, "items": [{"sku": "TEA", "quantity": 3, "unitPrice": "4.50"}]}


def test_object_input_keys_come_from_the_input_type_not_camel(app: Bast) -> None:
    """`Part.count` is sent as `qty` over REST (its alias): `camel("qty")` is not its GraphQL name, `count` is."""
    inputs = {"parts": [{"unit_price": Decimal("1.5"), "qty": 2}], "at": "2026-01-02T03:04:05Z"}
    _, variables = document_for(app.graphql_schema, find_spec(app, "price_parts"), inputs, select=None)
    assert variables == {"parts": [{"unitPrice": "1.5", "count": 2}], "at": "2026-01-02T03:04:05Z"}


def test_unknown_input_raises_value_error(app: Bast) -> None:
    with pytest.raises(ValueError, match=r"get_gizmo.*'colour'"):
        document_for(app.graphql_schema, find_spec(app, "get_gizmo"), {"gizmo_id": 1, "colour": "red"}, select=None)


def test_doors_for_lists_graphql_exactly_when_the_schema_has_the_field(app: Bast) -> None:
    """Every action of the test app: "graphql" is among its doors exactly when its root field is in the schema."""
    core = graphql.build_schema(app.graphql_schema.as_str())
    names = [*(spec.name for spec in app.specs), "count_gizmos"]
    assert len(names) == 9
    for name in names:
        field = root_field(find_spec(app, name))
        root = core.mutation_type if field.root == "mutation" else core.query_type
        in_schema = root is not None and field.name in root.fields
        assert ("graphql" in doors_for(app, name)) == in_schema, name
    assert doors_for(app, "count_gizmos") == ("internal",)


def test_a_schema_is_not_kept_alive_by_its_cached_view(app: Bast) -> None:
    """The view cache is weak: once the last reference to a schema goes, the schema and its view go too."""
    schema = build_schema(app.specs)
    document_for(schema, find_spec(app, "get_gizmo"), {"gizmo_id": 1}, select=None)
    assert schema in graphql_docs._VIEWS  # pyright: ignore[reportPrivateUsage]
    gone = weakref.ref(schema)
    del schema
    gc.collect()
    assert gone() is None


class Node(BaseModel):
    label: str
    children: list["Node"]


class DefaultSelectionTree(Action):
    """A self-referencing result."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Node:
        return Node(label="root", children=[Node(label="leaf", children=[])])


def test_default_selection_of_a_self_referencing_output_ends_in_typename() -> None:
    spec = spec_for(DefaultSelectionTree)
    document, _ = document_for(build_schema([spec]), spec, {}, select=None)
    assert document == "query { defaultSelectionTree { label children { __typename } } }"
