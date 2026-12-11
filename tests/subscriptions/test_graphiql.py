"""GraphiQL at GET /graphql (`GRAPHQL_IDE`) with subscriptions: the page is served, and it reaches the
subscription endpoint through the page's own URL. That a header-style `connection_init`, which is what GraphiQL
sends, is acked is tests/subscriptions/test_protocol.py::test_connection_init_with_graphiql_headers_is_acked."""

import json
import re
import shutil
import subprocess
from typing import Any

import pytest

from bast.errors import ConfigurationError
from bast.graphql import PATH, _headers_not_kept, _STORAGE_SCRIPT  # pyright: ignore[reportPrivateUsage]
from tests.subscriptions.conftest import AppFactory


async def test_graphiql_is_served_and_derives_its_subscription_url_from_the_page(served: AppFactory) -> None:
    async with served(graphql_ide=True) as client:
        page = await client.rest.get(PATH, headers={"Accept": "text/html"})
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        # Strawberry's template turns the page's own URL into the ws one, so the subscription endpoint is /graphql.
        assert "subscriptionUrl = httpUrlToWeb" in page.text and "fetchURL" in page.text


async def test_graphiql_keeps_the_headers_editor_out_of_local_storage(served: AppFactory) -> None:
    """The headers editor holds the credential (`Authorization`, `X-API-Key`). The page Bast serves tells GraphiQL
    not to persist it (Strawberry's template says `true`, which writes it to `localStorage`), and hands GraphiQL a
    storage that drops the headers it writes with its history, favourites and tabs. A Strawberry upgrade that
    changes either line fails here rather than keeping the credential again. What the storage does is
    `test_the_storage_graphiql_is_given_keeps_no_headers`."""
    async with served(graphql_ide=True) as client:
        text = (await client.rest.get(PATH, headers={"Accept": "text/html"})).text
    assert re.findall(r"shouldPersistHeaders\s*:\s*(\w+)", text) == ["false"]
    assert re.findall(r"\bstorage\s*:\s*([^,\n]+)", text) == ["bastStorage"]
    # Made once, in <head>, before GraphiQL's script runs (not on every render of GraphiQL's component).
    assert _STORAGE_SCRIPT in text.split("</head>")[0]
    assert text.count("bastStorageWithoutHeaders()") == 2  # its definition and the one call
    # The subscription URL is built from the page's URL alone: no header or credential text goes into it.
    # (`httpUrlToWebSockeUrl` is Strawberry's spelling: a release that renames it fails here, so look again.)
    assert 'const fetchURL = window.location.href.split("?")[0];' in text
    assert "const subscriptionUrl = httpUrlToWebSockeUrl(fetchURL);" in text


async def test_graphiql_is_off_by_default(served: AppFactory) -> None:
    async with served() as client:
        assert (await client.rest.get(PATH, headers={"Accept": "text/html"})).status_code == 405


async def test_the_websocket_the_page_derives_is_the_page_path(served: AppFactory) -> None:
    """The page turns its own URL (`http://host/graphql`) into the ws one; opening that path as the page would
    speaks the protocol."""
    from bast.testing.websocket import connect_graphql

    async with served(graphql_ide=True) as client:
        page_url = str(client.rest.base_url).rstrip("/") + PATH
        derived = "ws" + page_url.removeprefix("http")  # httpUrlToWebSocketUrl: http -> ws, https -> wss
        assert derived.endswith(PATH)
        async with connect_graphql(client.app, "/" + derived.split("/", 3)[3]) as socket:
            assert socket.subprotocol == "graphql-transport-ws"
            ack = await socket.init({})
        assert isinstance(ack, dict) and ack["type"] == "connection_ack"


@pytest.mark.parametrize(
    "template",
    [
        "<html><head></head><body>GraphiQL</body></html>",  # the props line gone
        "<html><body>shouldPersistHeaders: true,</body></html>",  # no </head> to put the storage in
        "<head></head>shouldPersistHeaders: true, shouldPersistHeaders: true,",  # more than one GraphiQL
    ],
)
def test_a_graphiql_page_bast_cannot_change_is_refused(template: str) -> None:
    """A Strawberry upgrade whose GraphiQL page Bast cannot rewrite is a `ConfigurationError` (raised when the
    app is built, with `GRAPHQL_IDE` on), not a page that keeps the credential in `localStorage`."""
    with pytest.raises(ConfigurationError, match="GRAPHQL_IDE=false"):
        _headers_not_kept(template)


_TOKEN = "Bearer SENTINEL-TOKEN"
# Runs the page's script under node against a Map-backed `window.localStorage` seeded with `saved` (what an
# earlier page left), then makes GraphiQL's writes through the storage it returns, and prints what is stored.
_NODE_HARNESS = """
const stored = new Map(Object.entries(JSON.parse(process.argv[1])));
// Like a browser's Storage: its keys are its own properties (what `Object.keys(localStorage)` lists).
const failing = new Set(JSON.parse(process.argv[4] || "[]"));  // keys whose setItem throws (a full quota)
class FakeStorage {
  getItem(key) { return stored.has(key) ? stored.get(key) : null; }
  setItem(key, value) {
    if (failing.has(key)) throw new Error("QuotaExceededError");
    stored.set(key, String(value));
    this.#own();
  }
  removeItem(key) { stored.delete(key); this.#own(); }
  clear() { stored.clear(); this.#own(); }
  get length() { return stored.size; }
  #own() {
    for (const key of Object.keys(this)) delete this[key];
    for (const [key, value] of stored) {
      Object.defineProperty(this, key, { value, enumerable: true, configurable: true });
    }
  }
  constructor() { this.#own(); }
}
globalThis.window = { localStorage: new FakeStorage() };
%s
const storage = bastStorage;  // the page's own, made when its script ran
for (const [key, value] of JSON.parse(process.argv[2])) storage.setItem(key, value);
const read = storage.getItem("graphiql:query");
const length = storage.length;
const first = storage.key(0);
if (process.argv[3] === "clear") storage.clear();
console.log(JSON.stringify({ stored: Object.fromEntries(stored), length, first, read, kind: typeof storage }));
"""


def _run_storage(
    saved: dict[str, str], writes: list[tuple[str, str]], *, clear: bool = False, failing: tuple[str, ...] = ()
) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _NODE_HARNESS % _STORAGE_SCRIPT.replace("<script>", "").replace("</script>", "")
    result = subprocess.run(  # noqa: S603 - node with the page's own script and JSON arguments
        [node, "-e", script, json.dumps(saved), json.dumps(writes), "clear" if clear else "", json.dumps(failing)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def _query(headers: str, variables: str = "") -> dict[str, str]:
    return {"query": "{ __typename }", "variables": variables, "headers": headers}


def test_the_storage_graphiql_is_given_keeps_no_headers() -> None:
    """GraphiQL 3.8 writes each query's headers into its history and favourites (and tabs), whatever
    `shouldPersistHeaders` says. The page's storage drops them on the way in; any other key and the reads pass
    through. Skipped where node is not installed (GitHub's runners have it)."""
    headers = json.dumps({"Authorization": _TOKEN})
    out = _run_storage(
        {},
        [
            ("graphiql:query", "{ __typename }"),
            ("graphiql:queries", json.dumps({"queries": [_query(headers, variables='{"headers": "kept"}')]})),
            ("graphiql:favorites", json.dumps({"favorites": [{**_query(headers), "favorite": True}]})),
            ("graphiql:tabState", json.dumps({"activeTabIndex": 0, "tabs": [{"id": "1", **_query(headers)}]})),
            ("graphiql:headers", headers),
        ],
    )
    stored: dict[str, str] = out["stored"]
    assert _TOKEN not in json.dumps(stored)
    assert "graphiql:headers" not in stored
    kept = {"query": "{ __typename }", "variables": '{"headers": "kept"}'}  # a "headers" in the text stays
    assert json.loads(stored["graphiql:queries"]) == {"queries": [kept]}
    assert "headers" not in json.loads(stored["graphiql:favorites"])["favorites"][0]
    assert json.loads(stored["graphiql:tabState"])["tabs"][0]["headers"] is None  # GraphiQL's own "no headers"
    assert out["read"] == "{ __typename }" and out["length"] == 4


def test_the_storage_removes_the_headers_an_earlier_page_saved() -> None:
    """Bast 2.0.0a1 served GraphiQL with `shouldPersistHeaders: true`: the token is already in the browser. The
    page removes it when it loads, before GraphiQL reads anything; a value it cannot read is removed too."""
    headers = json.dumps({"Authorization": _TOKEN})
    saved = {
        "graphiql:headers": headers,
        "graphiql:queries": json.dumps({"queries": [_query(headers)]}),
        "graphiql:favorites": "not json " + _TOKEN,
        "graphiql:tabState": json.dumps({"activeTabIndex": 0, "tabs": [{"id": "1", **_query(headers)}]}),
        "graphiql:theme": "dark",
    }
    stored: dict[str, str] = _run_storage(saved, [])["stored"]
    assert _TOKEN not in json.dumps(stored)
    assert set(stored) == {"graphiql:queries", "graphiql:tabState", "graphiql:theme"}
    assert json.loads(stored["graphiql:queries"]) == {"queries": [{"query": "{ __typename }", "variables": ""}]}


def test_clear_data_removes_graphiql_keys_only() -> None:
    """GraphiQL's "Clear data" goes through the page's storage: it removes GraphiQL's keys, not the app's own
    (a front end served on the same origin), and the count GraphiQL sees is of its keys only."""
    saved = {"graphiql:query": "{ __typename }", "graphiql:theme": "dark", "app:session": "keep me"}
    out = _run_storage(saved, [], clear=True)
    assert out["length"] == 2 and out["first"].startswith("graphiql:")
    assert out["stored"] == {"app:session": "keep me"}


def test_a_key_the_page_cannot_clean_is_removed_and_its_storage_still_used() -> None:
    """A write that throws while the page cleans what an earlier page saved (a full quota) removes that key, and
    GraphiQL still gets the page's storage, never its own unfiltered one: later writes drop the headers."""
    headers = json.dumps({"Authorization": _TOKEN})
    saved = {"graphiql:headers": headers, "graphiql:queries": json.dumps({"queries": [_query(headers)]})}
    out = _run_storage(
        saved, [("graphiql:favorites", json.dumps({"favorites": [_query(headers)]}))], failing=("graphiql:queries",)
    )
    assert out["kind"] == "object"
    assert _TOKEN not in json.dumps(out["stored"])
    assert set(out["stored"]) == {"graphiql:favorites"}
