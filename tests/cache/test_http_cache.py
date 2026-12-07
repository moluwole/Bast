"""HTTP caching on the REST `get` and `list` routes, with the `cache` feature on: a strong ETag and
Cache-Control on every 200, `304 Not Modified` for a matching If-None-Match (after the policy ran), answers
private to the caller unless the action says `public`, and nothing of the sort on errors or other routes."""

import httpx
import pytest

from bast.cache import Cached
from bast.cache.http import cache_control
from tests.cache.test_action_cache import add_memo, app, client, shop  # noqa: F401  # the fixtures
from tests.support.cache_app import make_member

pytestmark = pytest.mark.usefixtures("shop")


async def first_read(client: httpx.AsyncClient, url: str) -> tuple[dict[str, str], httpx.Response]:  # noqa: F811
    org, auth = await make_member("ada@x.io")
    await add_memo(__import__("sys").modules["tests.apps.cachememos"], org, "a")
    answer = await client.get(url, headers=auth)
    assert answer.status_code == 200, answer.text
    return auth, answer


@pytest.mark.parametrize("path", ["/api/memos", "/api/notes", "/api/bulletins"])
async def test_a_read_carries_a_strong_etag_and_cache_control(client: httpx.AsyncClient, path: str):  # noqa: F811
    _, answer = await first_read(client, path)
    etag = answer.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"') and not etag.startswith("W/")
    assert "private" in answer.headers["cache-control"]
    vary = [part.strip().lower() for part in answer.headers["vary"].split(",")]
    assert {"authorization", "x-api-key", "x-organization"} <= set(vary)


async def test_the_same_body_has_the_same_etag(client: httpx.AsyncClient):  # noqa: F811
    auth, answer = await first_read(client, "/api/memos")
    again = await client.get("/api/memos", headers=auth)
    assert again.headers["etag"] == answer.headers["etag"]
    assert again.content == answer.content


async def test_by_default_a_browser_must_revalidate(client: httpx.AsyncClient):  # noqa: F811
    _, answer = await first_read(client, "/api/memos")
    assert answer.headers["cache-control"] == "private, no-cache"


async def test_http_max_age_lets_a_browser_keep_it(client: httpx.AsyncClient):  # noqa: F811
    _, answer = await first_read(client, "/api/bulletins")
    assert answer.headers["cache-control"] == "private, max-age=30"


@pytest.mark.parametrize("form", ["{etag}", "W/{etag}", '"other", {etag}', "*"])
async def test_a_matching_if_none_match_is_not_modified(client: httpx.AsyncClient, form: str):  # noqa: F811
    auth, answer = await first_read(client, "/api/memos")
    etag = answer.headers["etag"]
    again = await client.get("/api/memos", headers={**auth, "If-None-Match": form.format(etag=etag)})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag
    assert again.headers["cache-control"] == "private, no-cache"


async def test_a_changed_body_is_sent_again(client: httpx.AsyncClient):  # noqa: F811
    auth, answer = await first_read(client, "/api/memos")
    assert (await client.post("/api/memos", json={"title": "b"}, headers=auth)).status_code == 201
    again = await client.get("/api/memos", headers={**auth, "If-None-Match": answer.headers["etag"]})
    assert again.status_code == 200
    assert again.headers["etag"] != answer.headers["etag"]


async def test_the_policy_runs_before_a_not_modified(client: httpx.AsyncClient, shop):  # noqa: F811
    auth, answer = await first_read(client, "/api/memos")
    shop.SWITCH["deny"] = True
    refused = await client.get("/api/memos", headers={**auth, "If-None-Match": answer.headers["etag"]})
    assert refused.status_code == 403
    assert "etag" not in refused.headers
    assert "cache-control" not in refused.headers


async def test_errors_and_writes_carry_no_cache_headers(client: httpx.AsyncClient):  # noqa: F811
    auth, _ = await first_read(client, "/api/memos")
    missing = await client.get("/api/memos/999", headers=auth)
    created = await client.post("/api/memos", json={"title": "b"}, headers=auth)
    stats = await client.post("/api/memo-stats", json={}, headers=auth)
    for answer in (missing, created, stats):
        assert "etag" not in answer.headers
        assert "cache-control" not in answer.headers


def test_cache_control_for_each_declaration():
    assert cache_control(None) == "private, no-cache"
    assert cache_control(Cached(ttl=60)) == "private, no-cache"
    assert cache_control(Cached(ttl=60, http_max_age=30)) == "private, max-age=30"
    assert cache_control(Cached(ttl=60, public=True)) == "public, no-cache"
    assert cache_control(Cached(ttl=60, public=True, http_max_age=300)) == "public, max-age=300"


async def test_head_answers_like_get_without_a_body(client: httpx.AsyncClient):  # noqa: F811
    auth, answer = await first_read(client, "/api/memos")
    head = await client.head("/api/memos", headers=auth)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["etag"] == answer.headers["etag"]
    again = await client.head("/api/memos", headers={**auth, "If-None-Match": answer.headers["etag"]})
    assert again.status_code == 304


@pytest.mark.parametrize("value", ["", " ", '""', "W/", "garbage", '"a", "b"', ","])
async def test_an_if_none_match_that_names_another_etag_gets_the_body(client: httpx.AsyncClient, value: str):  # noqa: F811
    auth, _ = await first_read(client, "/api/memos")
    again = await client.get("/api/memos", headers={**auth, "If-None-Match": value})
    assert again.status_code == 200
    assert again.content


async def test_each_page_of_a_cached_list_is_its_own_entry(client: httpx.AsyncClient, shop):  # noqa: F811
    auth, _ = await first_read(client, "/api/memos")
    org = int(auth["X-Organization"])
    await add_memo(shop, org, "b")
    whole = await client.get("/api/memos", headers=auth)
    first = await client.get("/api/memos?first=1", headers=auth)
    assert [m["title"] for m in whole.json()["items"]] == ["a", "b"]
    assert [m["title"] for m in first.json()["items"]] == ["a"]
    assert first.headers["etag"] != whole.headers["etag"]
    refused = await client.get("/api/memos?first=0", headers=auth)
    assert refused.status_code == 422
    assert "etag" not in refused.headers


def test_a_public_answer_still_varies_on_credentials():
    """`public` lets shared caches keep it, but never hands an answer made for a signed-in caller to another."""
    from bast.cache.http import vary

    assert vary(Cached(ttl=60, public=True), "X-Organization") == "Authorization, X-API-Key"
    assert vary(Cached(ttl=60), "X-Organization") == "Authorization, X-API-Key, X-Organization"
    assert vary(None, "X-Tenant") == "Authorization, X-API-Key, X-Tenant"
