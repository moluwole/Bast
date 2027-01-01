"""`bast.testing`'s upload helpers: `upload_reference` mints a reference for any actor but the anonymous
one, and `TestFile` inputs go as multipart over REST and GraphQL, and are refused over MCP; the same
action gets the same result through every door (tests/apps/testing_upload_app.py)."""

import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import ANONYMOUS, Actor, system
from bast.hooks import get_hooks
from bast.testing import TestClient, TestFile, Via, doors_for, upload_reference
from bast.uploads.references import read_reference
from tests.testing.conftest import built_app

APP_MODULE = "tests.apps.testing_upload_app"
CSV = b"name,email\nAda,ada@example.com\n"
EVERY_DOOR: tuple[Via, ...] = ("rest", "graphql", "tool", "internal")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    features = ("database", "auth", "organizations", "storage", "mcp")
    upload_settings = settings.model_copy(update={"storage_root": str(tmp_path / "store")})
    async with built_app(APP_MODULE, features, tmp_path, upload_settings) as built, TestClient(built) as c:
        yield c


@pytest.fixture
async def capped(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    """`client`, with REQUEST_UPLOAD_MAX_BYTES at 2048."""
    features = ("database", "auth", "organizations", "storage", "mcp")
    update = {"storage_root": str(tmp_path / "store"), "request_upload_max_bytes": 2048, "request_max_bytes": 2048}
    async with built_app(APP_MODULE, features, tmp_path, settings.model_copy(update=update)) as built, TestClient(built) as c:
        yield c


async def _member(client: TestClient, org: str = "Acme") -> tuple[TestClient, Actor, int]:
    """A user in a new organization: their view of `client`, their actor, and the organization's id."""
    acme = await client.orgs.create(org)
    ada = await client.users.create(org=acme, role="admin")
    assert acme.id is not None and ada.id is not None
    return client.as_user(ada, acme), Actor(type="user", id=str(ada.id)), acme.id


async def test_reference_through_every_door(client: TestClient) -> None:
    view, actor, org = await _member(client)
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    results = {via: (await view.call("read_upload", {"file": token, "note": "n"}, via=via)).ok() for via in EVERY_DOOR}
    expected = {
        "filename": None,
        "content_type": "text/csv",
        "size": len(CSV),
        "text": CSV.decode(),
        "note": "n",
        "organization_id": org,
    }
    assert results == {via: expected for via in EVERY_DOOR}


async def test_reference_binds_the_organization_view_and_lifetime(client: TestClient) -> None:
    _, actor, org = await _member(client)
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    claim = read_reference(token)
    assert (claim.disk, claim.path, claim.organization_id) == ("local", f"org-{org}/in/people.csv", org)
    assert (claim.actor_type, claim.actor_id, claim.content_type) == ("user", actor.id, "text/csv")
    assert claim.max_bytes == client.app.settings.upload_max_bytes
    now = int(time.time())
    assert now - 5 <= claim.expires - client.app.settings.upload_reference_lifetime <= now


async def test_reference_for_another_actor_is_refused(client: TestClient) -> None:
    view, _, org = await _member(client)
    other = Actor(type="user", id="999999")
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=other, organization_id=org)
    for via in EVERY_DOOR:
        result = await view.call("read_upload", {"file": token}, via=via)
        assert result.error == "validation_error", (via, result)


async def test_reference_for_a_system_actor(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    assert acme.id is not None
    actor = system("importer")
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=acme.id)
    result = await client.as_system("importer").in_org(acme).call("read_upload", {"file": token}, via="internal")
    assert result.ok()["text"] == CSV.decode()


async def test_reference_for_anonymous_refused(client: TestClient) -> None:
    with pytest.raises(ValueError, match="anonymous"):
        await upload_reference("in/a.csv", CSV, content_type="text/csv", actor=ANONYMOUS, organization_id=None)


async def test_reference_bad_path_refused(client: TestClient) -> None:
    _, actor, org = await _member(client)
    with pytest.raises(ValueError, match=r"a storage path cannot contain a '\.\.' segment"):
        await upload_reference("../x", CSV, content_type="text/csv", actor=actor, organization_id=org)


async def test_reference_max_bytes_and_disk(client: TestClient) -> None:
    _, actor, org = await _member(client)
    token = await upload_reference(
        "in/a.csv", CSV, content_type="text/csv", actor=actor, organization_id=org, disk="local", max_bytes=100
    )
    assert read_reference(token).max_bytes == 100
    with pytest.raises(ValueError, match="max_bytes"):
        await upload_reference("in/a.csv", CSV, content_type="text/csv", actor=actor, organization_id=org, max_bytes=0)


async def test_testfile_through_rest_and_graphql(client: TestClient) -> None:
    view, _, org = await _member(client)
    named = TestFile(CSV, "text/csv", "people.csv")
    results: dict[str, Any] = {}
    for via in ("rest", "graphql"):
        results[via] = (await view.call("read_upload", {"file": named, "note": "n"}, via=via)).ok()
    expected = {
        "filename": "people.csv",
        "content_type": "text/csv",
        "size": len(CSV),
        "text": CSV.decode(),
        "note": "n",
        "organization_id": org,
    }
    assert results == {"rest": expected, "graphql": expected}


async def test_testfile_without_a_filename(client: TestClient) -> None:
    view, _, _ = await _member(client)
    for via in ("rest", "graphql"):
        data = (await view.call("read_upload", {"file": TestFile(CSV, "text/csv")}, via=via)).ok()
        assert (data["filename"], data["text"]) == (None, CSV.decode()), via


async def test_testfile_list_through_rest_and_graphql(client: TestClient) -> None:
    view, _, _ = await _member(client)
    files = [
        TestFile(b"a", "text/plain", "a.txt"),
        TestFile(b"b", "text/plain", 'b "q"\\c.txt'),
        TestFile(b"c", "text/csv", "\u00e9.csv"),
    ]
    expected = [
        {"filename": "a.txt", "text": "a"},
        {"filename": 'b "q"\\c.txt', "text": "b"},
        {"filename": "\u00e9.csv", "text": "c"},
    ]
    for via in ("rest", "graphql"):
        assert (await view.call("read_uploads", {"files": files}, via=via)).ok() == expected, via


async def test_empty_file_list_through_rest_and_graphql(client: TestClient) -> None:
    view, _, _ = await _member(client)
    for via in ("rest", "graphql"):
        assert (await view.call("read_uploads", {"files": []}, via=via)).ok() == [], via


async def test_list_of_only_empty_file_inputs_is_empty_on_rest_and_graphql(client: TestClient) -> None:
    # A browser's `<input type="file" multiple>` left empty: one part, no filename, no bytes. Each
    # empty input counts as not sent, but a list was sent: the action gets [] through both doors.
    view, _, _ = await _member(client)
    for files in ([TestFile(b"", "application/octet-stream")], [TestFile(b"", "application/octet-stream")] * 2):
        for via in ("rest", "graphql"):
            assert (await view.call("read_uploads", {"files": files}, via=via)).ok() == [], (via, len(files))


async def test_list_dropping_empty_file_inputs_keeps_the_rest_on_rest_and_graphql(client: TestClient) -> None:
    view, _, _ = await _member(client)
    files = [TestFile(b"", "application/octet-stream"), TestFile(b"a", "text/plain", "a.txt")]
    for via in ("rest", "graphql"):
        assert (await view.call("read_uploads", {"files": files}, via=via)).ok() == [{"filename": "a.txt", "text": "a"}], via


async def test_refused_caller_is_refused_before_the_content_type(client: TestClient) -> None:
    # A body the route does not take is 415, but only once the caller passes: credentials that are
    # not valid get 401 first, as with any other refused input.
    refused = await client.rest.post(
        "/api/read-upload", content=b"x", headers={"Content-Type": "text/plain", "Authorization": "Bearer not-a-token"}
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == (401, "unauthenticated"), refused.text
    view, _, _ = await _member(client)
    member = await view.rest.post("/api/read-upload", content=b"x", headers={"Content-Type": "text/plain"})
    assert (member.status_code, member.json()["error"]["code"]) == (415, "unsupported_media_type"), member.text


async def test_testfile_over_the_cap_is_too_large_on_rest_and_graphql(capped: TestClient) -> None:
    # Both doors answer 413 with Bast's error body: one test can loop over them.
    view, _, _ = await _member(capped)
    big = TestFile(b"x" * 2058, "text/csv", "big.csv")
    for via in ("rest", "graphql"):
        result = await view.call("read_upload", {"file": big}, via=via)
        assert (result.error, result.status) == ("too_large", 413), (via, result)
        assert result.message == "The request body is larger than allowed (2048 bytes)", via


async def test_no_reference_reaches_a_log_line(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    # An anti-goal: no reference in any log line, whatever the door and whatever the outcome.
    view, actor, org = await _member(client)
    good = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    other = await upload_reference(
        "in/people.csv", CSV, content_type="text/csv", actor=Actor(type="user", id="999999"), organization_id=org
    )
    missing = await upload_reference("in/gone.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    storage = get_hooks().storage
    assert storage is not None
    await storage.get().for_organization(org).delete("in/gone.csv")
    _, payload, signature = good.split(".")
    forged = f"v1.{payload}.{'A' * len(signature)}"
    with caplog.at_level(logging.DEBUG):
        for via in EVERY_DOOR:
            assert (await view.call("read_upload", {"file": good}, via=via)).ok()["text"] == CSV.decode()
            for bad in (other, missing, forged):
                assert (await view.call("read_upload", {"file": bad}, via=via)).error == "validation_error", via
    assert caplog.records, "nothing was logged: the check would prove nothing"
    shown = "\n".join(f"{record.getMessage()} {record.args!r} {record.exc_text or ''}" for record in caplog.records)
    for token in (good, other, missing, forged):
        for piece in token.split(".")[1:]:
            assert piece not in shown


async def _mixed_rest(view: TestClient, references: list[str], files: list[TestFile]) -> Any:
    """POST read_uploads over REST: `references` in `_json`, then `files` as parts named `files`."""
    import json

    from bast.testing.doors import multipart_body

    body, content_type = multipart_body([("_json", json.dumps({"files": references}))], [("files", f) for f in files])
    return await view.rest.post("/api/read-uploads", content=body, headers={"Content-Type": content_type})


async def _mixed_graphql(view: TestClient, references: list[str], files: list[TestFile]) -> Any:
    """read_uploads over GraphQL multipart: the references, then a mapped file per `files` item."""
    import json

    from bast.testing.doors import multipart_body

    query = "mutation($files: [Upload!]!) { readUploads(files: $files) }"
    variables = {"files": [*references, *([None] * len(files))]}
    paths = {str(i): [f"variables.files.{len(references) + i}"] for i in range(len(files))}
    body, content_type = multipart_body(
        [("operations", json.dumps({"query": query, "variables": variables})), ("map", json.dumps(paths))],
        [(str(i), f) for i, f in enumerate(files)],
    )
    return await view.rest.post("/graphql", content=body, headers={"Content-Type": content_type})


async def test_list_mixing_references_and_files_same_on_rest_and_graphql(client: TestClient) -> None:
    # References in `_json` and file parts under the same list name are one list: references first,
    # then the files in part order; GraphQL takes the same list.
    view, actor, org = await _member(client)
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    files = [TestFile(b"a", "text/plain", "a.txt"), TestFile(b"b", "text/plain", "b.txt")]
    expected = [{"filename": None, "text": CSV.decode()}, {"filename": "a.txt", "text": "a"}, {"filename": "b.txt", "text": "b"}]
    rest = await _mixed_rest(view, [token], files)
    assert rest.status_code == 200, rest.text
    assert rest.json() == expected
    graphql = await _mixed_graphql(view, [token], files)
    assert graphql.status_code == 200, graphql.text
    assert graphql.json() == {"data": {"readUploads": expected}}


async def test_json_list_and_an_empty_file_input_gives_the_references(client: TestClient) -> None:
    view, actor, org = await _member(client)
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    rest = await _mixed_rest(view, [token], [TestFile(b"", "application/octet-stream")])
    assert rest.status_code == 200, rest.text
    assert rest.json() == [{"filename": None, "text": CSV.decode()}]


async def test_combined_list_over_max_files_is_invalid(client: TestClient) -> None:
    view, actor, org = await _member(client)
    token = await upload_reference("in/people.csv", CSV, content_type="text/csv", actor=actor, organization_id=org)
    rest = await _mixed_rest(view, [token] * 19, [TestFile(b"a", "text/plain", "a.txt")] * 2)  # 21 > 20
    assert rest.status_code == 422, rest.text
    assert list(rest.json()["error"]["details"]) == ["files"]


async def test_testfile_refused_by_the_action_same_way(client: TestClient) -> None:
    view, _, _ = await _member(client)
    wrong = TestFile(b"x", "image/png", "x.png")
    for via in ("rest", "graphql"):
        result = await view.call("read_upload", {"file": wrong}, via=via)
        assert result.error == "validation_error", (via, result)


async def test_testfile_over_mcp_refused(client: TestClient) -> None:
    view, _, _ = await _member(client)
    with pytest.raises(ValueError, match="MCP takes upload references only"):
        await view.call("read_upload", {"file": TestFile(CSV, "text/csv")}, via="tool")
    with pytest.raises(ValueError, match="MCP takes upload references only"):
        await view.tool("read_upload", {"file": TestFile(CSV, "text/csv")})


async def test_testfile_internal_refused(client: TestClient) -> None:
    view, _, _ = await _member(client)
    with pytest.raises(ValueError, match="TestFile goes through REST and GraphQL only; use upload_reference for internal calls"):
        await view.call("read_upload", {"file": TestFile(CSV, "text/csv")}, via="internal")


@pytest.mark.parametrize(
    "inputs",
    [
        pytest.param({"files": [TestFile(b"a", "text/plain"), "v1.not.a-reference"]}, id="list mixing a TestFile"),
        pytest.param({"files": [{"file": TestFile(b"a", "text/plain")}]}, id="TestFile in a dict in a list"),
        pytest.param({"note": {"file": TestFile(b"a", "text/plain")}}, id="TestFile in a dict"),
    ],
)
async def test_testfile_out_of_place_refused(client: TestClient, inputs: dict[str, Any]) -> None:
    view, _, _ = await _member(client)
    action = "read_uploads" if "files" in inputs else "read_upload"
    for via in doors_for(view.app, action):
        with pytest.raises(ValueError, match="A TestFile must be an input's whole value"):
            await view.call(action, inputs, via=via)


async def test_testfile_with_a_line_break_refused(client: TestClient) -> None:
    view, _, _ = await _member(client)
    for bad in (TestFile(CSV, "text/csv", "a\r\nX-Injected: 1.csv"), TestFile(CSV, "text/csv\r\nX-Injected: 1")):
        with pytest.raises(ValueError, match="line break"):
            await view.call("read_upload", {"file": bad})


@pytest.mark.parametrize(
    "fields",
    [[("_json", '{"price": 12345678901234567.89}')], [("price", "12345678901234567.89")], [("price", "1.50")]],
)
async def test_a_decimal_number_in_a_multipart_body_is_read_exactly(client: TestClient, fields: list[tuple[str, str]]) -> None:
    """REST never reads a decimal through a float, in a multipart body too: in `_json` and as a form field."""
    from bast.testing.doors import multipart_body, rest_routes

    view, _, _ = await _member(client)
    route = rest_routes(client.app)["priced_upload"]
    body, content_type = multipart_body(fields, [("file", TestFile(CSV, "text/csv", "people.csv"))])
    response = await view.rest.request(route.method, route.path, content=body, headers={"Content-Type": content_type})
    assert response.status_code == 200, response.text
    assert response.json() == {"text": CSV.decode(), "price": fields[0][1].split(": ")[-1].rstrip("}")}


async def test_the_too_costly_refusal_in_a_multipart_body_repeats_no_value(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    from bast._json import TOO_COSTLY_MESSAGE
    from bast.testing.doors import multipart_body, rest_routes

    caplog.set_level("DEBUG")
    view, _, _ = await _member(client)
    route = rest_routes(client.app)["priced_upload"]
    costly = '{"price": 987654.321987, "pad": [' + ",".join(["[[0.5]]"] * 70000) + "]}"
    body, content_type = multipart_body([("_json", costly)], [("file", TestFile(CSV, "text/csv", "people.csv"))])
    response = await view.rest.request(route.method, route.path, content=body, headers={"Content-Type": content_type})
    assert response.status_code == 422, response.text[:300]
    assert response.json()["error"]["message"] == TOO_COSTLY_MESSAGE
    assert response.json()["error"]["details"] == {"_json": [{"code": "too_many_values", "message": "Too many values"}]}
    assert "987654" not in response.text
    assert "987654" not in caplog.text


@pytest.mark.parametrize("field", ["_json", "price"])
async def test_a_multipart_decimal_past_the_limit_is_refused_naming_no_value(client: TestClient, field: str) -> None:
    """A decimal is at most 1,000 characters written out, in a multipart body too: exactly 1,000 is read, 1,001 refused."""
    from bast.testing.doors import multipart_body, rest_routes

    view, _, _ = await _member(client)
    route = rest_routes(client.app)["priced_upload"]
    for price, status in (("0." + "1" * 998, 200), ("0." + "9876543210" * 99 + "987654321", 422), ("9876543210E+999999999", 422)):
        sent = '{"price": ' + price + "}" if field == "_json" and "E" not in price else '{"price": "' + price + '"}'
        fields = [("_json", sent)] if field == "_json" else [("price", price)]
        body, content_type = multipart_body(fields, [("file", TestFile(CSV, "text/csv", "people.csv"))])
        response = await view.rest.request(route.method, route.path, content=body, headers={"Content-Type": content_type})
        assert response.status_code == status, response.text[:300]
        assert "9876543210" not in response.text


@pytest.mark.parametrize("field", ["_json", "price"])
@pytest.mark.parametrize("price", ["1e-99999999999999999999", "1e99999999999999999999"])
async def test_a_multipart_number_decimal_cannot_hold_is_refused_naming_no_value(client: TestClient, field: str, price: str) -> None:
    """A number past `Decimal`'s range (review round 5, Shadow M1) is a 422, in `_json` and as a form field."""
    from bast.testing.doors import multipart_body, rest_routes

    view, _, _ = await _member(client)
    route = rest_routes(client.app)["priced_upload"]
    fields = [("_json", '{"price": ' + price + "}")] if field == "_json" else [("price", price)]
    body, content_type = multipart_body(fields, [("file", TestFile(CSV, "text/csv", "people.csv"))])
    response = await view.rest.request(route.method, route.path, content=body, headers={"Content-Type": content_type})
    assert response.status_code == 422, response.text[:300]
    assert "99999999999999999999" not in response.text
