"""Values a database's JSON column refuses, in the audit log and the change log (17tnw2bwj4f): a NUL character, a lone
surrogate, a NaN or an infinity, and a whole number past the float range. Each is stored in a form every database
takes, so the caller always gets the action's own answer and the entry is always written, on every door
(tests/apps/audit_text.py). Which database refuses which differs, so these run on all of them."""

import json
import sys
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, TypedDict

import pytest
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, RootModel, SecretStr, computed_field, field_serializer

from bast import Settings, record_event
from bast._context import context, system
from bast._redaction import dump_inputs
from bast.audit import AuditEntry, redact
from bast.change_log import ChangeEntry, diff
from bast.mcp import PATH as MCP_PATH
from bast.testing import ALL_DOORS, TestClient, Via
from bast.testing.doors import MCP_HEADERS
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


async def test_the_mcp_door_refuses_a_raw_lone_surrogate_before_the_action(client: TestClient) -> None:
    params = f'{{"name": "refuse_text", "arguments": {{"text": {SURROGATE_JSON}}}}}'
    body = f'{{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {params}}}'
    response = await client.rest.post(MCP_PATH, content=body.encode(), headers=MCP_HEADERS)
    assert response.json()["error"]["code"] == -32700, response.text  # JSON-RPC's parse error
    assert await _entries() == []


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ('{"a\\ud800": 1, "a\\ud801": 2}', {"a\\ud800": 1, "a\\ud801": 2}),
        ('{"v": [{"a\\ud800": {"a\\ud801": "\\ud802"}}]}', {"v": [{"a\\ud800": {"a\\ud801": "\\ud802"}}]}),
        ('{"password\\ud800": "p", "v": {"x\\ud800_mac": "m"}}', {"password\\ud800": "[redacted]", "v": {"x\\ud800_mac": "[redacted]"}}),
        ('{"v": NaN, "w": [1e999, {"x": -1e999}]}', {"v": "nan", "w": ["inf", {"x": "-inf"}]}),
    ],
    ids=["keys", "nested-keys", "secret-keys", "not-finite"],
)
async def test_graphql_json_holding_what_json_cannot_is_stored(client: TestClient, sent: str, stored: dict[str, Any]) -> None:
    answer = await _graphql(client, "refuseData", "data", "JSON", sent)
    assert [error["message"] for error in answer["errors"]] == ["not this data"]
    assert await _entries() == [("refuse_data", "failed", {"data": stored})]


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


@pytest.mark.parametrize(
    ("old", "new"),
    [(NUL, "a\\u0000b"), (SURROGATE, "a\\ud800b"), (HUGE, str(HUGE)), (float("nan"), "nan")],
    ids=["nul", "surrogate", "huge", "nan"],
)
def test_a_change_between_values_stored_alike_is_still_a_change(old: Any, new: Any) -> None:
    changes = diff(None, {"data": {"v": old}, "same": 1}, {"data": {"v": new}, "same": 1})
    assert changes == {"before": {"data": {"v": new}}, "after": {"data": {"v": new}}}


def test_a_nan_that_stays_a_nan_is_no_change() -> None:
    assert diff(None, {"v": float("nan"), "w": [float("nan")]}, {"v": float("nan"), "w": [float("nan")]}) == {"before": {}, "after": {}}


@EVERY_DOOR
async def test_an_update_between_values_stored_alike_leaves_a_change_entry(client: TestClient, via: Via) -> None:
    if client.app.database.engine.dialect.name == "postgresql":
        pytest.skip("the row's own JSON column takes no NUL")
    (await client.call("save_memo", {"data": {"v": NUL}}, via=via)).ok()
    (await client.call("change_memo", {"data": {"v": "a\\u0000b"}}, via=via)).ok()
    assert [entry.action for entry in await _changes()] == ["created", "updated"]


def test_a_numbered_secret_key_is_still_redacted_in_both_logs() -> None:
    data = {"x\\u0000_mac": "one", "x\x00_mac": "two"}
    masked = {"x\\u0000_mac": "[redacted]", "x\\u0000_mac (2)": "[redacted]"}
    assert redact(data) == masked
    assert diff(None, None, data) == {"after": masked}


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


def test_text_of_any_object_is_made_storable() -> None:
    class Shade(Enum):
        DARK = "a\x00"

    class Named:
        def __str__(self) -> str:
            return "a\ud800"

    assert redact({"enum": Shade.DARK, "object": Named(), "path": PurePosixPath("a\x00")}) == {
        "enum": "a\\u0000",
        "object": "a\\ud800",
        "path": "a\\u0000",
    }


def test_a_key_too_long_to_print_is_stored_in_hexadecimal() -> None:
    assert redact({16**5000: 1}) == {"0x1" + "0" * 5000: 1}  # pyright: ignore[reportArgumentType]


# --- the dump of an action's inputs -------------------------------------------------------------------------------


class Part(BaseModel):
    model_config = ConfigDict(extra="allow")

    data: Any = None


@dataclass
class Piece:
    data: Any


class Holder(BaseModel):
    part: Part
    piece: Piece
    pair: tuple[Any, ...]
    when: date
    secret: SecretStr


def test_the_dump_keeps_keys_and_numbers_at_any_depth() -> None:
    data = {SURROGATE: [HUGE, float("inf")]}
    held = Holder(part=Part.model_validate({"data": data, "more": data}), piece=Piece(data), pair=(data,), when=date(2026, 1, 2), secret=SecretStr("s"))
    assert dump_inputs(held) == {
        "part": {"data": data, "more": data}, "piece": {"data": data}, "pair": [data], "when": "2026-01-02", "secret": "**********",
    }  # fmt: skip
    assert held.part.data is data and data == {SURROGATE: [HUGE, float("inf")]}  # the action's own values are untouched


def test_the_dump_of_ordinary_inputs_is_pydantics() -> None:
    held = Holder(part=Part(data={"a": [1, 1.5, None, "é"]}), piece=Piece(2), pair=(), when=date(2026, 1, 2), secret=SecretStr("s"))
    assert dump_inputs(held) == held.model_dump(mode="json")


def test_a_serializer_that_needs_the_number_still_gets_it() -> None:
    class Rounded(BaseModel):
        data: dict[str, float]

        @field_serializer("data")
        def _round(self, data: dict[str, float]) -> dict[str, float]:
            return {key: value * 1.0 for key, value in data.items()}

    rounded = Rounded(data={"v": float("inf")})
    assert dump_inputs(rounded) == rounded.model_dump(mode="json")


def test_a_field_with_no_json_form_is_named_and_the_others_are_kept() -> None:
    class Sent(BaseModel):
        raw: Any
        note: dict[str, Any]

    assert dump_inputs(Sent(raw=b"\xff", note={SURROGATE: 1})) == {"raw": "[not JSON]", "note": {SURROGATE: 1}}


Masked = Annotated[str, PlainSerializer(lambda value: "***")]


class CardDict(TypedDict):
    card: Masked
    amount: float
    more: dict[str, Any]


class NoteDict(TypedDict):
    note: str


@dataclass
class CardPiece:
    card: Masked
    amount: float
    more: dict[str, Any]


class Charge(BaseModel):
    typed: CardDict | NoteDict
    pieces: list[CardPiece | Piece]
    pair: tuple[Masked, float, dict[str, Any]] | str


@pytest.mark.parametrize("amount", ["1", "NaN", "inf"])
@pytest.mark.parametrize("key", ["k", SURROGATE], ids=ascii)
def test_an_odd_value_never_turns_off_the_apps_own_masking(amount: str, key: str) -> None:
    card = {"card": "LEAK", "amount": amount, "more": {key: 1}}
    charge = Charge.model_validate({"typed": card, "pieces": [card], "pair": ("LEAK", amount, {key: 1})})
    dumped = dump_inputs(charge)
    assert "LEAK" not in repr(dumped)
    assert dumped["typed"]["card"] == dumped["pieces"][0]["card"] == dumped["pair"][0] == "***"
    assert repr(dumped["typed"]["amount"]) == repr(float(amount))
    assert dumped["typed"]["more"] == dumped["pieces"][0]["more"] == dumped["pair"][2] == {key: 1}


def _by_name(data: dict[str, Any]) -> dict[str, Any]:
    return {key: "***" if "card" in key else value for key, value in data.items()}


def _joined(data: dict[str, Any]) -> str:
    return ",".join(f"{key.upper()}={value}" for key, value in data.items())


def test_the_apps_serializers_see_the_values_as_sent_and_nothing_of_ours_is_stored() -> None:
    class Shown(BaseModel):
        weight: Annotated[float, PlainSerializer(lambda value: f"{value} kg")]
        none: Annotated[float, PlainSerializer(lambda value: None)]
        named: Annotated[dict[str, Any], PlainSerializer(_by_name)]
        joined: Annotated[dict[str, Any], PlainSerializer(_joined)]

        @computed_field
        @property
        def double(self) -> str:
            return f"{self.weight}{self.weight}"

    shown = Shown(weight=float("nan"), none=float("nan"), named={"card\ud800": "LEAK"}, joined={"a\ud800b": float("inf")})
    assert dump_inputs(shown) == {
        "weight": "nan kg", "none": None, "named": {"card\ud800": "***"}, "joined": "A\ud800B=inf", "double": "nannan",
    }  # fmt: skip


def test_the_dump_looks_into_a_deque_and_a_root_model() -> None:
    class Rooted(RootModel[dict[str, Any]]):
        pass

    class Sent(BaseModel):
        line: deque[Any]
        rooted: Rooted
        keyed: dict[int, Any]

    data = {SURROGATE: [float("inf"), None]}
    sent = Sent(line=deque([data]), rooted=Rooted(data), keyed={1: float("inf")})
    assert dump_inputs(sent) == {"line": [data], "rooted": data, "keyed": {"1": float("inf")}}


def test_a_key_too_long_to_print_does_not_fail_the_dump() -> None:
    class Sent(BaseModel):
        data: dict[int, Any]
        name: str

    assert dump_inputs(Sent(data={10**5000: 1}, name="a")) == {"data": "[not JSON]", "name": "a"}


@pytest.mark.parametrize("sign", [1, -1])
async def test_numbers_at_the_top_of_the_float_range_are_stored(client: TestClient, sign: int) -> None:
    """The largest whole number and float still stored as numbers, and the first stored as text."""
    top, past = 2**1024 - 2**970 - 1, 2**1024 - 2**970
    for value in (int(sys.float_info.max), top, sys.float_info.max, past):
        async with context(actor=SYSTEM, org=None):
            await record_event("memo.noted", metadata={"n": sign * value})
    *numbers, text = [entry.metadata["n"] for entry in await _changes()]
    # MySQL keeps a whole number past 64 bits as a float, and may round its last digit.
    assert [float(number) for number in numbers] == pytest.approx([sign * sys.float_info.max] * 3, rel=1e-15)
    assert text == str(sign * past)


class Kind(str, Enum):
    ONE = "one"


def test_an_untyped_nan_is_named_under_a_key_of_any_type() -> None:
    class Sent(BaseModel):
        model_config = ConfigDict(serialize_by_alias=True)

        kinds: dict[Kind, Any]
        flags: dict[bool, Any]
        days: dict[datetime, Any]
        renamed: Any = Field(serialization_alias="Renamed")

    nan = {"v": float("inf")}
    sent = Sent(kinds={Kind.ONE: nan}, flags={True: nan}, days={datetime(2026, 1, 2): nan}, renamed=nan)
    assert dump_inputs(sent) == {"kinds": {"one": nan}, "flags": {"true": nan}, "days": {"2026-01-02T00:00:00": nan}, "Renamed": nan}


def test_a_serializer_that_cuts_a_key_does_not_fail_the_dump() -> None:
    """Whatever it keeps of the key, the entry is written."""

    class Cut(BaseModel):
        data: Annotated[dict[str, Any], PlainSerializer(lambda data: [f"{key[:size]}..." for key in data for size in range(20)])]

    kept = dump_inputs(Cut(data={SURROGATE + "c" * 20: 1}))["data"]
    assert len(kept) == 20
    assert kept[1] == "a..."
