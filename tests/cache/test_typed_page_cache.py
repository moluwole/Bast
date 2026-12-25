"""A cached action returning a page of a result class (17tnw2bwetg): cached for GraphQL and calls from code as a list of
the class is, unless a row can hold a record or a secret (tests/apps/cached_pages.py)."""

import dataclasses
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

from bast import OffsetPage, Page, Settings
from bast.actions import registry
from bast.cache.actions import FORM_VALUE, form_for
from bast.hooks import get_hooks
from bast.serialization import ResultMismatch
from bast.testing import TestClient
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


def _stored() -> bytes:
    runtime = get_hooks().cache
    assert runtime is not None
    entries = cast(dict[str, tuple[bytes, Any]], getattr(runtime.stores["memory"], "_entries"))  # noqa: B009
    return b"".join(value for value, _ in entries.values())


@pytest.mark.parametrize("name", ["row_scores", "data_scores", "key_scores"])
@pytest.mark.parametrize("via", ["graphql", "rest"])
async def test_a_hit_equals_a_miss(client: TestClient, scores: ModuleType, name: str, via: Any) -> None:
    miss = (await client.call(name, {}, via=via)).ok()
    hit = (await client.call(name, {}, via=via)).ok()
    assert miss == hit and miss["items"][0]["points"] == "1.50"
    assert scores.CALLS[name] == 1
    assert b"never-stored" not in _stored()


async def test_a_hit_from_code_is_the_same_page_of_the_same_rows(client: TestClient, scores: ModuleType) -> None:
    from bast._context import system
    from bast.pipeline import run_action

    async def run() -> Any:
        return await run_action(registry["row_scores"], {}, actor=system("test"), organization_id=None, via="internal")

    miss, hit = await run(), await run()
    assert miss == hit and miss is not hit
    assert type(hit) is OffsetPage and type(hit.items[0]) is scores.ScoreRow
    assert scores.CALLS["row_scores"] == 1


async def test_a_wrong_row_is_never_stored(client: TestClient, scores: ModuleType) -> None:
    for _ in range(2):
        with pytest.raises(ResultMismatch):
            await client.call("wrong_scores", {}, via="internal")
        assert (await client.call("wrong_scores", {}, via="graphql")).failed_with("internal_error")
    assert scores.CALLS["wrong_scores"] == 4
    assert b"never-stored" not in _stored()


async def test_rows_that_can_hold_a_record_or_a_secret_run_uncached(client: TestClient, scores: ModuleType) -> None:
    for _ in range(2):
        assert (await client.call("medals", {}, via="graphql")).ok() is not None
    assert scores.CALLS["medals"] == 2
    spec = registry["row_scores"]

    def form(tp: Any) -> str | None:
        return form_for(dataclasses.replace(spec, output_type=tp), None)

    for cached in (Page[scores.ScoreRow], OffsetPage[scores.ScoreKeys] | None):
        assert form(cached) == FORM_VALUE, cached
    row = scores.ScoreRow
    for uncached in (Page[scores.MedalRow], Page[scores.SecretRow], Page[scores.Medal], Page, Page[Any], Page[int], list[Page[row]]):
        assert form(uncached) is None, uncached


async def test_a_row_the_store_cannot_give_back_whole_runs_uncached(client: TestClient, scores: ModuleType) -> None:
    """Read back, a value left out of the dump would be its default, and a masked secret its mask."""
    spec = registry["row_scores"]
    for row in scores.NOT_WHOLE:
        for page in (Page[row], OffsetPage[row], Page[row] | None):
            assert form_for(dataclasses.replace(spec, output_type=page), None) is None, row
    for via in ("internal", "graphql"):
        first = (await client.call("flags", {}, via=via)).ok()
        assert (await client.call("flags", {}, via=via)).ok() == first
    assert scores.CALLS["flags"] == 4


async def test_a_list_of_such_rows_is_cached_as_before(client: TestClient, scores: ModuleType) -> None:
    """Lists are 17tnw2bwg0h's."""
    listed = dataclasses.replace(registry["row_scores"], output_type=list[scores.FlagRow])
    assert form_for(listed, None) == FORM_VALUE
