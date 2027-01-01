"""A cached action returning a page of a result class (17tnw2bwetg) is cached on REST and MCP, and runs every time on
GraphQL and for calls from code, until that cache path returns every row exactly (17tnw2bwg0h)."""

import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

from bast import Settings
from bast._context import system
from bast.actions import registry
from bast.pipeline import run_action
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.cached_pages"


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    with_cache = settings.model_copy(update={"cache_store": "memory"})
    async with built_app(APP, ("database", "cache"), tmp_path, with_cache) as built, TestClient(built) as c:
        yield c


@pytest.fixture
def scores(client: TestClient) -> ModuleType:
    module = sys.modules[APP]
    module.CALLS.clear()
    return module


@pytest.mark.parametrize("name", ["scores", "numbered_scores"])
@pytest.mark.parametrize(("via", "runs"), [("rest", 1), ("graphql", 2)])
async def test_a_typed_page_is_cached_on_rest_and_not_on_graphql(
    client: TestClient, scores: ModuleType, name: str, via: Via, runs: int
) -> None:
    for _ in range(2):
        assert (await client.call(name, {}, via=via)).ok()["items"] == [{"points": "1.50"}]
    assert scores.CALLS[name] == runs


@pytest.mark.parametrize("name", ["scores", "numbered_scores"])
async def test_a_typed_page_is_not_cached_for_calls_from_code(client: TestClient, scores: ModuleType, name: str) -> None:
    for _ in range(2):
        page = await run_action(registry[name], {}, actor=system("test"), organization_id=None, via="internal")
        assert page.items == [scores.ScoreRow(points=Decimal("1.50"))]
    assert scores.CALLS[name] == 2
