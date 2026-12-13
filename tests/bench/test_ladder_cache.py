"""The cache rung (`bench.ladder.cache_app`): rung 4's shop twice, `Meta.cached` off and on, Bast against Bast.

The app builds in both variants, its list and get answer 200 the same way, and the cached one serves hits (an
order changed behind its back, in the database, still reads the old way; the uncached one reads it fresh). The
rung's runner and report pieces are checked too, and that it stays out of the ladder and the gate."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import Settings
from bast.database import engine as bast_db
from bast.models import registry
from bench.ladder import cache_app, common, report, run
from bench.ladder.seed import seed

APP_KEY = "ladder-parity-secret-key-at-least-32-bytes"
LIST_ORDERS = 30


class Shop:
    def __init__(self, url: str, client: httpx.AsyncClient, headers: dict[str, str]) -> None:
        self.url, self.client, self.headers = url, client, headers

    async def get(self, path: str, **extra: str) -> httpx.Response:
        return await self.client.get(path, headers={**self.headers, **extra})

    async def set_status(self, order_id: int, status: str) -> None:
        """Change an order straight in the database: no model write, so nothing invalidates the cache."""
        engine = create_async_engine(self.url)
        try:
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE orders SET status = :s WHERE id = :i"), {"s": status, "i": order_id})
        finally:
            await engine.dispose()


@pytest.fixture(params=common.CACHE_VARIANTS)
async def shop(request: pytest.FixtureRequest, tmp_path: Path, fresh_process: None) -> AsyncIterator[tuple[str, Shop]]:
    variant: str = request.param
    url = f"sqlite+aiosqlite:///{tmp_path}/cache.db"
    settings = Settings(database_url=url, app_key=SecretStr(APP_KEY), cache_store="memory")
    app = cache_app.create_app(variant, settings)
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        info = await seed(url, 4, app_key=APP_KEY, list_orders=LIST_ORDERS, approve_orders=10)
        headers = {"Authorization": f"Bearer {info['manager_token']}", "X-Organization": str(common.LIST_ORG)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield variant, Shop(url, client, headers)
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_the_app_builds_and_its_routes_answer_200(shop: tuple[str, Shop]) -> None:
    _, s = shop
    listed = await s.get("/api/orders?first=25")
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 25
    one = await s.get("/api/orders/1")
    assert one.status_code == 200
    assert one.json()["id"] == 1
    for response in (listed, one):
        assert response.headers["etag"]  # the cache feature is on in both variants


async def test_a_signed_out_caller_is_refused_in_both_variants(shop: tuple[str, Shop]) -> None:
    _, s = shop
    assert (await s.client.get("/api/orders?first=25")).status_code in (401, 403)


async def test_the_cached_app_serves_hits_and_the_uncached_one_reads_the_database(shop: tuple[str, Shop]) -> None:
    variant, s = shop
    assert (await s.get("/api/orders/1")).json()["status"] == "pending"
    assert (await s.get("/api/orders?first=25")).json()["items"][0]["status"] == "pending"
    await s.set_status(1, "approved")
    one = (await s.get("/api/orders/1")).json()["status"]
    first = (await s.get("/api/orders?first=25")).json()["items"][0]["status"]
    expected = "pending" if variant == "on" else "approved"  # a hit is the answer from before the change
    assert (one, first) == (expected, expected)


async def test_a_cached_hit_answers_a_matching_etag_with_304(shop: tuple[str, Shop]) -> None:
    _, s = shop
    etag = (await s.get("/api/orders/1")).headers["etag"]
    assert (await s.get("/api/orders/1", **{"If-None-Match": etag})).status_code == 304


def test_the_variants_differ_only_in_their_model_module() -> None:
    assert cache_app.MODULES["off"][1:] == cache_app.MODULES["on"][1:]
    assert cache_app.MODULES["off"][0] != cache_app.MODULES["on"][0]
    assert common.CACHE_FEATURES == (*common.FEATURES[4], "cache")


def test_an_unknown_variant_is_refused() -> None:
    with pytest.raises(ValueError, match="variants"):
        cache_app.create_app("maybe")


def test_the_cache_rung_is_not_a_rung_of_the_ladder() -> None:
    assert common.RUNGS == (1, 2, 3, 4, 5, 6, 7)
    assert set(common.FEATURES) == set(common.RUNGS)


def test_the_runner_measures_the_list_and_a_get_as_the_manager_of_the_first_organization() -> None:
    first, second = run.cache_endpoints({"manager_token": "tok"})
    for endpoint in (first, second):
        assert endpoint.method == "GET"
        assert "Authorization: Bearer tok" in endpoint.headers
        assert f"X-Organization: {common.LIST_ORG}" in endpoint.headers
    assert first.path == "/api/orders?first=25" and not first.random_path
    assert second.path.startswith("/api/orders/") and second.random_path


def test_the_runner_compares_cache_off_with_the_memory_and_the_redis_store() -> None:
    apps = {spec.name: dict(spec.env) for spec in run.cache_apps()}
    assert apps == {
        "off": {"LADDER_CACHE": "off", "CACHE_STORE": "memory"},
        "on-memory": {"LADDER_CACHE": "on", "CACHE_STORE": "memory"},
        "on-redis": {"LADDER_CACHE": "on", "CACHE_STORE": "redis"},
    }
    assert all(spec.serve == "--factory bench.ladder.cache_app:from_env" for spec in run.cache_apps())


def _runs(rps: float, p99: float) -> dict[str, Any]:
    return {"runs": [{"rps": rps, "p50": p99 / 4, "p99": p99, "status": {"200": 1000}}]}


def cache_results() -> dict[str, Any]:
    return {
        "meta": {
            "kind": "cache", "date": "2026-12-06", "commit": "abc1234", "runs": 1, "duration": 5, "connections": 8,
            "machine": "aarch64, 2 CPUs and 4.0 GiB in the Docker VM", "versions": {"Bast": "2.0.0"},
        },
        "results": {
            "cache": {
                "GET /api/orders?first=25": {"off": _runs(1000, 40), "on-memory": _runs(3000, 12), "on-redis": _runs(2000, 20)},
            }
        },
    }


def test_the_report_renders_each_app_against_the_uncached_one() -> None:
    block = report.render_cache(cache_results())
    assert "| GET /api/orders?first=25 | off | 1,000 | 40.0 | 1.00 | 1.00 | 0.0% |" in block
    assert "| GET /api/orders?first=25 | on-memory | 3,000 | 12.0 | 3.00 | 0.30 | 0.0% |" in block
    assert "| GET /api/orders?first=25 | on-redis | 2,000 | 20.0 | 2.00 | 0.50 | 0.0% |" in block


def test_write_puts_the_cache_rung_in_its_own_block_and_leaves_the_ladder_block(tmp_path: Path) -> None:
    results = tmp_path / "RESULTS.md"
    results.write_text("# R\n\n<!-- ladder:start -->\nladder numbers\n<!-- ladder:end -->\n")
    data = tmp_path / "cache.json"
    data.write_text(json.dumps(cache_results()))
    assert report.main(["write", str(data), "--results", str(results)]) == 0
    text_ = results.read_text()
    assert "ladder numbers" in text_
    assert "<!-- cache:start -->" in text_ and "on-memory" in text_


def test_the_gate_refuses_the_cache_rung(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "cache.json"
    data.write_text(json.dumps(cache_results()))
    assert report.main(["check", str(data), str(data)]) == 1
    assert "not part of the gate" in capsys.readouterr().out
