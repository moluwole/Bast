"""MCP with public ids: tool arguments name records by their UUID, the schemas say so, and no primary key
is ever answered."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Action, Bast, Context, Page
from tests.conftest import ALL_FEATURES
from tests.support.mcp import body, error, mcp_client, running
from tests.support.public_ids import Member, every_pk, ints_in, make_member, make_order, public_shop, uid
from tests.support.shop_models import Customer, Order



def _define_tools() -> None:
    """Tools over the shop's models, registered inside the test's registry snapshot."""

    class ToolAddCustomer(Action):
        """Add a customer."""

        policy = "orders.create"
        tool = True

        async def handle(self, ctx: Context, name: str) -> Customer:
            customer = Customer(name=name, email=f"{name.lower()}@x.io")
            await customer.save()
            return customer

    class ToolListCustomers(Action):
        """List the customers."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, first: int | None = None, after: str | None = None) -> Page[Customer]:
            return await Customer.query().order_by("id").paginate(first=first, after=after)

    class ToolPeekOrder(Action):
        """Read one order."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, order: Order) -> Order:
            return order

    class ToolRenameCustomer(Action):
        """Rename a customer."""

        policy = "orders.create"
        tool = True

        async def handle(self, ctx: Context, customer: Customer, name: str) -> Customer:
            customer.name = name
            await customer.save()
            return customer

    class ToolDropCustomer(Action):
        """Delete a customer."""

        policy = "orders.create"
        tool = True

        async def handle(self, ctx: Context, customer: Customer) -> dict[str, bool]:
            await customer.delete()
            return {"deleted": True}

    class ToolApproveOrder(Action):
        """Approve an order (a record action)."""

        policy = "orders.approve"
        tool = True

        async def handle(self, ctx: Context, order: Order) -> Order:
            order.status = "approved"
            await order.save()
            return order

    del ToolAddCustomer, ToolListCustomers, ToolPeekOrder, ToolRenameCustomer, ToolDropCustomer, ToolApproveOrder


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    _define_tools()
    async with public_shop(tmp_path, (*ALL_FEATURES, "mcp")) as built, running(built):
        yield built


async def _call(app: Bast, member: Member, name: str, arguments: dict[str, Any]) -> Any:
    async with mcp_client(app, member.headers) as client:
        return await client.call_tool(name, arguments)


async def test_the_tool_schemas_take_a_uuid(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    async with mcp_client(app, member.headers) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    order_id = tools["tool_peek_order"].input_schema["properties"]["order_id"]
    assert order_id["type"] == "string" and order_id["format"] == "uuid"
    assert tools["tool_rename_customer"].input_schema["properties"]["customer_id"]["format"] == "uuid"


async def test_a_record_round_trips_through_tools_with_the_uuid_only(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    added = body(await _call(app, member, "tool_add_customer", {"name": "Ada"}))
    ada = added["id"]
    assert isinstance(ada, str) and len(ada) == 36 and "uid" not in added
    assert added["organization_id"] == member.org_uid
    bob = body(await _call(app, member, "tool_add_customer", {"name": "Bob"}))["id"]

    page = body(await _call(app, member, "tool_list_customers", {"first": 1}))
    assert [c["id"] for c in page["items"]] == [ada]
    rest = body(await _call(app, member, "tool_list_customers", {"first": 1, "after": page["next_cursor"]}))
    assert [c["id"] for c in rest["items"]] == [bob]

    renamed = body(await _call(app, member, "tool_rename_customer", {"customer_id": ada, "name": "Ada L"}))
    assert (renamed["id"], renamed["name"]) == (ada, "Ada L")
    assert body(await _call(app, member, "tool_drop_customer", {"customer_id": ada})) == {"deleted": True}
    assert error(await _call(app, member, "tool_rename_customer", {"customer_id": ada, "name": "x"}))["code"] == "not_found"

    pks = await every_pk()
    for answered in (added, page, rest, renamed):
        assert not ints_in(answered) & pks


async def test_a_record_action_takes_the_uuid_and_answers_no_pk(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    customer, order = await make_order(member)
    approved = body(await _call(app, member, "tool_approve_order", {"order_id": uid(order)}))
    assert (approved["id"], approved["status"], approved["customer_id"]) == (uid(order), "approved", uid(customer))
    peeked = body(await _call(app, member, "tool_peek_order", {"order_id": uid(order)}))
    assert peeked["id"] == uid(order)
    assert not ints_in([approved, peeked]) & await every_pk()


async def test_a_guessed_integer_id_is_refused(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    _, order = await make_order(member)
    as_int = error(await _call(app, member, "tool_peek_order", {"order_id": order.id}))
    as_text = error(await _call(app, member, "tool_peek_order", {"order_id": str(order.id)}))
    assert as_int["code"] == as_text["code"] == "validation_error"
    assert str(order.id) not in str(as_int) + str(as_text)


async def test_another_organizations_uuid_is_the_same_not_found(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    foreign = error(await _call(app, member, "tool_peek_order", {"order_id": uid(theirs)}))
    unknown = error(await _call(app, member, "tool_peek_order", {"order_id": "00000000-0000-4000-8000-000000000000"}))
    assert foreign == unknown
    assert foreign["code"] == "not_found"


async def test_a_tampered_cursor_is_refused(app: Bast) -> None:
    member = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        await _call(app, member, "tool_add_customer", {"name": name})
    cursor = body(await _call(app, member, "tool_list_customers", {"first": 1}))["next_cursor"]
    from tests.support.public_ids import tampered

    flipped = tampered(cursor)
    for after in (flipped, "1", "zz"):
        refused = error(await _call(app, member, "tool_list_customers", {"first": 1, "after": after}))
        assert refused["code"] == "validation_error", (after, refused)
