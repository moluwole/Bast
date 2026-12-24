"""Offset pagination on every door (17tnw2btzez): REST, GraphQL, the MCP tool door, the `/realtime` WebSocket and an
internal call answer the same numbered page with its total, scoped to the caller's organization and narrowed by the
policy scope, and refuse a bad page or page size as `validation_error` naming it (tests/apps/offset_doors.py)."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import context, system
from bast.organizations.models import Organization
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.offset_doors"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(APP, FEATURES, tmp_path, settings) as built, TestClient(built) as c:
        yield c


async def _dockets(org: Organization, open_count: int, drafts: int = 0) -> list[int]:
    """`open_count` open dockets then `drafts` drafts in `org`; their ids, in that order."""
    from tests.apps.offset_doors import Docket

    async with context(actor=SYSTEM, org=org.id):
        made = [Docket(title=f"d{n}") for n in range(open_count)] + [Docket(title=f"x{n}", status="draft") for n in range(drafts)]
        for docket in made:
            await docket.save()
        return [docket.id for docket in made]


async def _world(client: TestClient) -> tuple[TestClient, TestClient, list[int]]:
    """Acme holds 30 open dockets and 4 drafts, Globex 5; a member and a manager of Acme."""
    acme = await client.orgs.create("Acme")
    globex = await client.orgs.create("Globex")
    ids = await _dockets(acme, 30, drafts=4)
    await _dockets(globex, 5)
    member = await client.users.create(email="ada@example.test", org=acme, role="member")
    manager = await client.users.create(email="bob@example.test", org=acme, role="manager")
    return client.as_user(member, acme), client.as_user(manager, acme), ids


def _ids(page: dict[str, Any]) -> list[int]:
    return [item["id"] for item in page["items"]]


def _meta(page: dict[str, Any]) -> tuple[Any, ...]:
    return (page["total_count"], page["page"], page["page_size"], page["has_next_page"])


@EVERY_DOOR
async def test_page_two_answers_the_organization_rows_and_their_total(client: TestClient, via: Via) -> None:
    member, _, ids = await _world(client)
    page = (await member.call("list_dockets", {"page": 2, "page_size": 25}, via=via)).ok()
    assert set(page) == {"items", "total_count", "page", "page_size", "has_next_page"}
    assert _ids(page) == ids[25:30]  # the drafts are scoped away, Globex's are another organization's
    assert _meta(page) == (30, 2, 25, False)
    first = (await member.call("list_dockets", {}, via=via)).ok()
    assert (_ids(first), _meta(first)) == (ids[:25], (30, 1, 25, True))


@EVERY_DOOR
async def test_the_policy_scope_counts_too(client: TestClient, via: Via) -> None:
    _, manager, ids = await _world(client)
    page = (await manager.call("list_dockets", {"page": 4, "page_size": 10}, via=via)).ok()
    assert (_ids(page), _meta(page)) == (ids[30:], (34, 4, 10, False))


@EVERY_DOOR
async def test_a_page_past_the_last_is_empty_with_the_real_total(client: TestClient, via: Via) -> None:
    member, _, _ = await _world(client)
    page = (await member.call("list_dockets", {"page": 9, "page_size": 25}, via=via)).ok()
    assert (page["items"], _meta(page)) == ([], (30, 9, 25, False))


@EVERY_DOOR
@pytest.mark.parametrize(
    ("inputs", "key", "code"),
    [
        ({"page": 0}, "page", "must_be_positive"),
        ({"page": -2}, "page", "must_be_positive"),
        ({"page_size": 0}, "page_size", "must_be_positive"),
        ({"page_size": 101}, "page_size", "above_maximum"),
    ],
)
async def test_a_bad_page_or_page_size_is_a_validation_error_naming_it(
    client: TestClient, via: Via, inputs: dict[str, int], key: str, code: str
) -> None:
    member, _, _ = await _world(client)
    result = await member.call("list_dockets", inputs, via=via)
    assert result.failed_with("validation_error")
    assert [item["code"] for item in (result.details or {})[key]] == [code]


@EVERY_DOOR
async def test_an_action_returning_an_offset_page_renders_the_same_body(client: TestClient, via: Via) -> None:
    member, _, ids = await _world(client)
    page = (await member.call("dockets_by_number", {"page": 2, "page_size": 20}, via=via)).ok()
    assert (_ids(page), _meta(page)) == (list(reversed(ids[:10])), (30, 2, 20, False))


async def test_the_graphql_type_is_the_model_offset_page(client: TestClient) -> None:
    schema = client.app.graphql_schema.as_str()
    assert "type DocketOffsetPage {" in schema
    block = schema.split("type DocketOffsetPage {", 1)[1].split("}", 1)[0]
    lines = sorted(line.strip() for line in block.strip().splitlines() if line.strip() and not line.strip().startswith('"'))
    assert lines == ["hasNextPage: Boolean!", "items: [Docket!]!", "page: Int!", "pageSize: Int!", "totalCount: Int!"]
    assert "dockets(page: Int, pageSize: Int, title: String, status: String): DocketOffsetPage\n" in schema
    assert "docketsByNumber(page: Int, pageSize: Int): DocketOffsetPage\n" in schema


async def test_graphql_camel_case_on_the_wire(client: TestClient) -> None:
    member, _, _ = await _world(client)
    result = await member.call("list_dockets", {"page": 1, "page_size": 2}, via="graphql", select="totalCount pageSize hasNextPage page")
    assert result.ok() == {"total_count": 30, "page_size": 2, "has_next_page": True, "page": 1}
    assert result.raw is not None
    assert result.raw.json()["data"]["dockets"] == {"totalCount": 30, "pageSize": 2, "hasNextPage": True, "page": 1}
