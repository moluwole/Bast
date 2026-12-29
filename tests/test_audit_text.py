"""Values a database's JSON column refuses, in the audit log and the change log (17tnw2bwj4f): a NUL character, a lone
surrogate, a NaN or an infinity, and a whole number past the float range. Each is stored in a form every database
takes, so the caller always gets the action's own answer and the entry is always written, on every door
(tests/apps/audit_text.py). Which database refuses which differs, so these run on all of them."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings, record_event
from bast._context import context, system
from bast.audit import AuditEntry, redact
from bast.change_log import ChangeEntry
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.audit_text"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")
NUL = "a\x00b"
SURROGATE = "a\ud800b"
SURROGATE_JSON = '"a\\ud800b"'  # a JSON escape: the text itself is plain ASCII, as a client sends it
HUGE = 10**400


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(APP, ("database", "audit", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as c:
        yield c


async def _entries() -> list[tuple[str, str, Any]]:
    async with context(actor=SYSTEM, org=None):
        return [(entry.action, entry.outcome, entry.inputs) for entry in await AuditEntry.query().order_by("id").get()]


async def _changes() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _graphql(client: TestClient, field: str, argument: str, kind: str, value: str) -> dict[str, Any]:
    """Call `field` with `value`, raw JSON, as a GraphQL variable."""
    query = f"mutation($v: {kind}!) {{ {field}({argument}: $v) }}"
    body = f'{{"query": {json.dumps(query)}, "variables": {{"v": {value}}}}}'
    response = await client.rest.post("/graphql", content=body.encode(), headers={"Content-Type": "application/json"})
    return response.json()


# --- the audit log, on every door -------------------------------------------------------------------------------


@EVERY_DOOR
async def test_a_nul_the_action_refuses_gets_its_answer_and_an_entry(client: TestClient, via: Via) -> None:
    result = await client.call("refuse_text", {"text": NUL}, via=via)
    assert (result.error, result.message) == ("validation_error", "not this text")
    assert await _entries() == [("refuse_text", "failed", {"text": "a\\u0000b"})]


@EVERY_DOOR
async def test_a_nul_in_a_key_gets_the_actions_answer_and_an_entry(client: TestClient, via: Via) -> None:
    result = await client.call("refuse_data", {"data": {NUL: [{NUL: NUL}]}}, via=via)
    assert (result.error, result.message) == ("validation_error", "not this data")
    assert await _entries() == [("refuse_data", "failed", {"data": {"a\\u0000b": [{"a\\u0000b": "a\\u0000b"}]}})]


@EVERY_DOOR
async def test_an_action_that_succeeds_beside_a_nul_says_so_and_leaves_an_entry(client: TestClient, via: Via) -> None:
    assert (await client.call("save_beside_text", {"text": NUL}, via=via)).ok() == {"ok": True}
    assert await _entries() == [("save_beside_text", "succeeded", {"text": "a\\u0000b"})]
    assert [entry.action for entry in await _changes()] == ["created"]


@pytest.mark.parametrize("via", [via for via in ALL_DOORS if via != "graphql"])  # GraphQL's Float takes no text
@pytest.mark.parametrize(("sent", "stored"), [("NaN", "nan"), ("1e999", "inf"), ("-1e999", "-inf")])
async def test_a_number_that_is_not_finite_is_stored_as_its_name(client: TestClient, via: Via, sent: str, stored: str) -> None:
    assert (await client.call("take_number", {"number": sent}, via=via)).ok() == {"ok": True}
    assert await _entries() == [("take_number", "succeeded", {"number": stored})]


# --- a lone surrogate: sent raw, since no JSON writer of ours writes one -----------------------------------------


async def test_graphql_a_lone_surrogate_in_a_variable_gets_the_actions_answer_and_an_entry(client: TestClient) -> None:
    answer = await _graphql(client, "refuseText", "text", "String", SURROGATE_JSON)
    assert [error["message"] for error in answer["errors"]] == ["not this text"]
    assert await _entries() == [("refuse_text", "failed", {"text": "a\\ud800b"})]


async def test_graphql_a_lone_surrogate_does_not_fail_an_action_that_succeeds(client: TestClient) -> None:
    assert await _graphql(client, "saveBesideText", "text", "String", SURROGATE_JSON) == {"data": {"saveBesideText": {"ok": True}}}
    assert await _entries() == [("save_beside_text", "succeeded", {"text": "a\\ud800b"})]


async def test_graphql_a_lone_surrogate_inside_json_is_stored(client: TestClient) -> None:
    answer = await _graphql(client, "refuseData", "data", "JSON", f'{{"v": [{SURROGATE_JSON}]}}')
    assert [error["message"] for error in answer["errors"]] == ["not this data"]
    assert await _entries() == [("refuse_data", "failed", {"data": {"v": ["a\\ud800b"]}})]


async def test_an_internal_call_with_a_lone_surrogate_leaves_an_entry(client: TestClient) -> None:
    result = await client.call("refuse_text", {"text": SURROGATE}, via="internal")
    assert (result.error, result.message) == ("validation_error", "not this text")
    assert await _entries() == [("refuse_text", "failed", {"text": "a\\ud800b"})]


async def test_the_realtime_door_refuses_a_raw_lone_surrogate_before_the_action(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as socket:
        await socket.send_json({"type": "auth"})
        assert (await socket.receive_json())["type"] == "ready"
        await socket.send_text('{"type": "call", "id": "1", "action": "refuse_text", "input": {"text": ' + SURROGATE_JSON + "}}")
        answer = await socket.receive_json()
    assert (answer["type"], answer["error"]["code"]) == ("error", "bad_request"), answer
    assert await _entries() == []  # nothing was attempted


async def test_rest_refuses_a_raw_lone_surrogate_before_the_action(client: TestClient) -> None:
    body = f'{{"text": {SURROGATE_JSON}}}'.encode()
    response = await client.rest.post("/api/refuse-text", content=body, headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()["error"]["message"]) == (422, "The request body is not valid JSON")
    assert await _entries() == []


# --- a whole number past the float range -------------------------------------------------------------------------


async def test_graphql_a_whole_number_past_the_float_range_is_stored_as_its_digits(client: TestClient) -> None:
    answer = await _graphql(client, "refuseData", "data", "JSON", f'{{"v": {HUGE}, "w": -{HUGE}}}')
    assert [error["message"] for error in answer["errors"]] == ["not this data"]
    assert await _entries() == [("refuse_data", "failed", {"data": {"v": str(HUGE), "w": f"-{HUGE}"}})]


# --- the change log -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "stored"),
    [
        ({"v": NUL}, {"v": "a\\u0000b"}),
        ({NUL: {NUL: 1}}, {"a\\u0000b": {"a\\u0000b": 1}}),
        ({"v": SURROGATE}, {"v": "a\\ud800b"}),
        ({SURROGATE: {SURROGATE: 1}}, {"a\\ud800b": {"a\\ud800b": 1}}),
        ({"v": [float("nan"), float("-inf")]}, {"v": ["nan", "-inf"]}),
        ({"v": HUGE}, {"v": str(HUGE)}),
    ],
    ids=["nul", "nul-key", "surrogate", "surrogate-key", "not-finite", "huge"],
)
async def test_record_event_stores_a_safe_form(client: TestClient, data: dict[str, Any], stored: dict[str, Any]) -> None:
    async with context(actor=SYSTEM, org=None):
        await record_event("memo.noted", before={}, after=data, metadata=data)
    [entry] = await _changes()
    assert (entry.metadata, entry.changes["after"]) == (stored, stored)


@EVERY_DOOR
async def test_record_event_of_a_nul_succeeds_on_every_door(client: TestClient, via: Via) -> None:
    assert (await client.call("note_event", {"data": {NUL: NUL}}, via=via)).ok() == {"ok": True}
    assert [entry.metadata for entry in await _changes()] == [{"a\\u0000b": "a\\u0000b"}]
    assert [outcome for _, outcome, _ in await _entries()] == ["succeeded"]


@EVERY_DOOR
async def test_a_row_the_database_refuses_answers_so_and_leaves_an_entry(client: TestClient, via: Via) -> None:
    result = await client.call("save_memo", {"data": {"v": NUL}}, via=via)
    refused = client.app.database.engine.dialect.name == "postgresql"  # the row's own JSON column takes no NUL there
    assert result.error == ("validation_error" if refused else None), result.message
    assert await _entries() == [("save_memo", "failed" if refused else "succeeded", {"data": {"v": "a\\u0000b"}})]
    assert [entry.changes["after"]["data"] for entry in await _changes()] == ([] if refused else [{"v": "a\\u0000b"}])


# --- the stored form ---------------------------------------------------------------------------------------------


def test_other_text_is_stored_as_it_is() -> None:
    kept = {"v": "tab\t line\n \x01 \\ C:\\u0000 é \U0001f600 �", "é": 1.5, "n": 2**64, "f": int(1.7e308)}
    assert redact(kept) == kept


def test_every_nul_and_surrogate_is_written_out() -> None:
    assert redact({"v": "\x00\x00\ud800\udfff\U0001f600"}) == {"v": "\\u0000\\u0000\\ud800\\udfff\U0001f600"}


def test_keys_that_become_the_same_text_are_all_kept() -> None:
    assert redact({NUL: 1, "a\\u0000b": 2, "a\\u0000b (2)": 3}) == {"a\\u0000b": 1, "a\\u0000b (2)": 2, "a\\u0000b (2) (2)": 3}


def test_many_keys_that_become_the_same_text_take_linear_time() -> None:
    parts = ("\x00", "\\u0000")
    keys = ["".join(parts[n >> bit & 1] for bit in range(14)) for n in range(2**14)]  # 16,384 keys, one text
    stored = redact(dict.fromkeys(keys, 1))
    assert len(stored) == len(keys)


def test_a_secret_key_holding_a_nul_is_still_redacted() -> None:
    assert redact({"password\x00": "p"}) == {"password\\u0000": "[redacted]"}


def test_a_whole_number_too_long_to_print_is_stored_in_hexadecimal() -> None:
    """Python refuses to write a number of over 4,300 digits in decimal; only the app's own code can hold one."""
    assert redact({"v": 16**5000, "w": -(16**5000)}) == {"v": "0x1" + "0" * 5000, "w": "-0x1" + "0" * 5000}
