"""A mutation whose answer GraphQL cannot send saves nothing (17tnw2bwg0v): GraphQL builds and checks what the client
selected before the action commits. The app: tests/apps/answer_before_commit.py."""

import logging
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, update

from bast import Bast
from bast._context import context, system
from bast.database import engine as bast_db
from bast.testing import TestClient, assert_audited, assert_not_audited
from bast.testing.database import create_tables, drop_tables, test_database_url

MODULE = "tests.apps.answer_before_commit"
BIG = 3_000_000_000
REFUSED = {
    "big_int": "",
    "big_maybe_int": "",
    "big_in_int_list": "",
    "big_in_model": "{ total }",
    "big_in_model_list": "{ total }",
    "big_in_optional_field": "{ label total }",
    "big_in_dataclass": "{ total }",
    "big_in_typed_dict": "{ total }",
    "big_in_record": "{ number }",
    "big_in_record_list": "{ number }",
    "big_in_nested_record": "{ bill { number } }",
    "big_in_record_page": "{ items { number } }",
    "big_in_record_offset_page": "{ items { number } }",
    "big_in_row_page": "{ items { total } }",
    "big_in_row_offset_page": "{ items { total } }",
    "big_total_of_records": "{ totalCount }",
    "big_total_of_rows": "{ totalCount }",
    "big_deep_down": "{ size inside { size inside { size inside { size } } } }",
    "wide_big_int": "",
    "wide_big_int_field": "{ count }",
    "nan_float": "",
    "infinite_field": "{ size }",
    "nan_decimal": "",
    "long_decimal": "",
    "long_decimal_field": "{ price }",
    "not_a_member": "",
    "not_a_member_in_list": "",
    "none_in_int_list": "",
    "none_in_record_list": "{ number }",
    "none_in_record_page": "{ items { number } }",
    "none_total": "{ totalCount }",
    "text_total": "{ totalCount }",
    "text_for_int": "",
    "text_for_bool": "",
    "dict_for_text": "",
    "number_for_datetime": "",
    "text_for_list": "",
    "empty_text_for_list": "",
    "dict_for_list": "",
    "text_for_inner_list": "",
    "number_for_list": "",
    "text_for_record": "{ number }",
    "list_for_page": "{ items { number } }",
    "plain_uuid": "",
    "plain_time": "",
    "plain_duration": "",
    "plain_set": "",
    "plain_bytes": "",
    "numbered_keys": "",
}
"""Each action whose answer GraphQL refuses, with what the client selects of it."""
calls: list[Any] = []


async def record_result(call: Any, call_next: Any) -> Any:
    result = await call_next()
    calls.append(result)
    return result


@pytest.fixture
async def client(tmp_path: Path, settings: Any, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(MODULE, None)
    calls.clear()
    app = Bast(
        modules=[MODULE], features=("database", "audit", "mcp", "realtime"), action_middleware=[record_result],
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as test_client:
            yield test_client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def saved() -> int:
    bill = sys.modules[MODULE].Bill
    async with context(actor=system("test"), org=None):
        return await bill.query().count()


def camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(part.title() for part in rest)


def only_error(body: dict[str, Any]) -> dict[str, Any]:
    [error] = body["errors"]
    return error


# --- refused before the commit --------------------------------------------------------------------


async def test_every_refused_answer_of_the_app_is_tested(client: TestClient) -> None:
    assert sys.modules[MODULE].refused == list(REFUSED)


@pytest.mark.parametrize("action", REFUSED)
async def test_a_mutation_graphql_cannot_answer_saves_nothing(client: TestClient, action: str) -> None:
    body = await client.graphql(f"mutation {{ answer: {camel(action)} {REFUSED[action]} }}")
    assert body["data"] == {"answer": None}
    error = only_error(body)
    assert error["extensions"] == {"code": "internal_error"}
    assert error["path"][0] == "answer"
    assert await saved() == 0
    assert sys.modules[MODULE].seen == []  # its event is not sent
    await assert_audited(action=action, outcome="failed", via="graphql", count=1)
    await assert_not_audited(action=action, outcome="succeeded")


@pytest.mark.parametrize(
    ("action", "path", "column", "coordinate", "scalar"),
    [
        ("big_int", ["answer"], 12, "Mutation.bigInt", "Int"),
        ("big_in_model", ["answer", "total"], 33, "Receipt.total", "Int"),
        ("big_in_int_list", ["answer", 1], 12, "Mutation.bigInIntList", "Int"),
        ("big_in_model_list", ["answer", 1, "total"], 37, "Receipt.total", "Int"),
        ("big_total_of_records", ["answer", "totalCount"], 40, "BillOffsetPage.totalCount", "Int"),
        ("wide_big_int", ["answer"], 12, "Mutation.wideBigInt", "BigInt"),
        ("not_a_member_in_list", ["answer", 1], 12, "Mutation.notAMemberInList", "Colour"),
    ],
)
async def test_the_error_names_the_field_and_its_place(
    client: TestClient, caplog: pytest.LogCaptureFixture, action: str, path: list[Any], column: int, coordinate: str, scalar: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        body = await client.graphql(f"mutation {{ answer: {camel(action)} {REFUSED[action]} }}")
    message = f"The value of {coordinate} does not fit {scalar}"
    error = only_error(body)
    assert error["message"] == message
    assert error["path"] == path
    assert error["locations"] == [{"line": 1, "column": column}]
    assert [record.getMessage() for record in caplog.records] == [message]
    assert str(BIG) not in caplog.text


@pytest.mark.parametrize(
    ("action", "path", "column"),
    [
        ("none_in_record_list", ["answer", 0, "number"], 39),
        ("none_in_record_page", ["answer", "items", 0, "number"], 47),
        ("text_for_record", ["answer", "number"], 36),
    ],
)
async def test_a_field_that_cannot_be_read_is_named_too(
    client: TestClient, caplog: pytest.LogCaptureFixture, action: str, path: list[str | int], column: int
) -> None:
    """The result is not a record at all, so reading its field raises: an unexpected error, at that field."""
    body = await client.graphql(f"mutation {{ answer: {camel(action)} {REFUSED[action]} }}")
    error = only_error(body)
    assert error["message"] == "Internal server error"
    assert (error["path"], error["locations"]) == (path, [{"line": 1, "column": column}])
    assert [r.getMessage() for r in caplog.records if r.name == "bast.graphql"] == [
        f"Unhandled error at {'.'.join(str(key) for key in path)}"
    ]


async def test_only_the_first_bad_value_is_reported_and_the_whole_field_is_null(client: TestClient) -> None:
    body = await client.graphql("mutation { twoBad { label other total } }")
    assert body["data"] == {"twoBad": None}
    error = only_error(body)
    assert (error["path"], error["message"]) == (["twoBad", 0, "other"], "The value of Maybe.other does not fit Int")
    assert await saved() == 0


async def test_each_mutation_of_a_request_is_saved_or_refused_on_its_own(client: TestClient) -> None:
    body = await client.graphql("mutation { first: fine { total } second: bigInModel { total } third: fine { total } }")
    assert body["data"] == {"first": {"total": 1}, "second": None, "third": {"total": 1}}
    assert only_error(body)["path"] == ["second", "total"]
    assert await saved() == 2


# --- only what the client selected ----------------------------------------------------------------


@pytest.mark.parametrize(
    "selection",
    [
        "{ label }",
        "{ __typename }",
        "{ label total @skip(if: $yes) }",
        "{ label total @include(if: $no) }",
        "{ label ... @include(if: $no) { total } }",
        "{ label ...Total @skip(if: $yes) }",
    ],
)
async def test_a_bad_value_the_client_did_not_select_is_saved_and_answered(client: TestClient, selection: str) -> None:
    document = (
        f"mutation Run($yes: Boolean = true, $no: Boolean = false) {{ bigInModel {selection} unused: fine {{ label @skip(if: $yes) label"
        " @include(if: $no) ...Total } } fragment Total on Receipt { total }"
    )
    body = await client.graphql(document)
    assert "errors" not in body, body
    expected = {"__typename": "Receipt"} if "__typename" in selection else {"label": "receipt"}
    assert body["data"]["bigInModel"] == expected
    assert await saved() == 2


@pytest.mark.parametrize(
    ("selection", "path"),
    [
        ("{ size: total }", ["bigInModel", "size"]),
        ("{ ...Total }", ["bigInModel", "total"]),
        ("{ ... { ... on Receipt { total } } }", ["bigInModel", "total"]),
        ("{ total @skip(if: false) @include(if: true) }", ["bigInModel", "total"]),
        ("{ ...Total ...Total label }", ["bigInModel", "total"]),
    ],
)
async def test_a_bad_value_is_found_however_it_is_selected(client: TestClient, selection: str, path: list[str]) -> None:
    body = await client.graphql(f"mutation {{ bigInModel {selection} fine {{ ...Total }} }} fragment Total on Receipt {{ total }}")
    assert body["data"] == {"bigInModel": None, "fine": {"total": 1}}
    assert only_error(body)["path"] == path
    assert await saved() == 1


async def test_a_field_selected_twice_is_checked_with_both_selections(client: TestClient) -> None:
    body = await client.graphql("mutation { bigInRowPage { items { label } items { total } } bigInRowPage { items { label } } }")
    assert body["data"] == {"bigInRowPage": None}
    assert only_error(body)["path"] == ["bigInRowPage", "items", 0, "total"]
    assert await saved() == 0


# --- a null variable in a directive: refused before the action runs --------------------------------

NULL_VARIABLE = "Variable '$yes': must not be null"


@pytest.mark.parametrize("pin", ["wrong", "right"])
@pytest.mark.parametrize(
    "selection",
    [
        "{ ok error { code @include(if: $yes) } }",
        "{ ok error { code @skip(if: $yes) } }",
        "{ ok error @include(if: $yes) { code } }",
        "{ ok error { ... @include(if: $yes) { code } } }",
        "{ ok error { ...Code @skip(if: $yes) } }",
        "{ ok error { ...Nested } }",
        "{ ok error @skip(if: true) { code @include(if: $yes) } }",
    ],
)
async def test_a_client_cannot_undo_a_recorded_attempt(client: TestClient, selection: str, pin: str) -> None:
    """The variable may be null and a directive's `if` may not, which GraphQL notices only at an object that is there:
    a client could undo its wrong attempts alone. So the action never runs, whatever it would answer."""
    document = f"mutation Try($yes: Boolean = true) {{ tryPin(pin: \"{pin}\") {selection} }}"
    if "...Code" in selection:
        document += " fragment Code on Wrong { code }"
    if "...Nested" in selection:
        document += " fragment Nested on Wrong { ... { code @include(if: $yes) } }"
    body = await client.graphql(document, {"yes": None})
    assert body["data"] == {"tryPin": None}
    error = only_error(body)
    assert (error["message"], error["path"]) == (NULL_VARIABLE, ["tryPin"])
    assert error["extensions"] == {"code": "bad_request"}
    assert sys.modules[MODULE].pins == []
    assert await saved() == 0


async def test_a_null_variable_in_the_second_selection_of_one_mutation_is_refused(client: TestClient) -> None:
    once, twice = 'tryPin(pin: "wrong") { ok }', 'tryPin(pin: "wrong") { error { code @include(if: $yes) } }'
    body = await client.graphql(f"mutation Try($yes: Boolean = true) {{ {once} {twice} }}", {"yes": None})
    assert only_error(body)["message"] == NULL_VARIABLE
    assert sys.modules[MODULE].pins == []


async def test_a_null_variable_in_a_relations_selection_is_refused_too(client: TestClient) -> None:
    document = "mutation Run($yes: Boolean = true) { paidBill { number payer { visits @include(if: $yes) } } }"
    body = await client.graphql(document, {"yes": None})
    assert only_error(body)["message"] == NULL_VARIABLE
    assert await saved() == 0


async def test_only_the_mutation_with_the_null_variable_is_refused(client: TestClient) -> None:
    document = """mutation Run($yes: Boolean = true) {
        first: fine { total } second: fine { total @include(if: $yes) } third: fine { total }
    }"""
    body = await client.graphql(document, {"yes": None})
    assert body["data"] == {"first": {"total": 1}, "second": None, "third": {"total": 1}}
    error = only_error(body)
    assert (error["message"], error["path"]) == (NULL_VARIABLE, ["second"])
    assert await saved() == 2


async def test_a_null_variable_on_a_mutation_itself_runs_none_of_the_request(client: TestClient) -> None:
    """GraphQL refuses the whole request there, before any of its mutations."""
    document = "mutation Run($yes: Boolean = true) { fine { total } other: fine @include(if: $yes) { total } }"
    body = await client.graphql(document, {"yes": None})
    assert body["data"] is None
    assert await saved() == 0


@pytest.mark.parametrize("variables", [{}, {"yes": True}, {"yes": False}])
async def test_a_directive_variable_with_a_value_or_its_default_is_accepted(
    client: TestClient, variables: dict[str, Any]
) -> None:
    document = "mutation Run($yes: Boolean = true) { fine { label total @include(if: $yes) } }"
    body = await client.graphql(document, variables)
    shown = {"label": "receipt", "total": 1} if variables.get("yes", True) else {"label": "receipt"}
    assert body == {"data": {"fine": shown}}


async def test_a_null_the_result_type_allows_does_not_undo_a_recorded_attempt(client: TestClient) -> None:
    """`data: Any = None` is `JSON`, not `JSON!`: `None` in it is an answer, not a value GraphQL cannot send."""
    body = await client.graphql('mutation { checkPin(pin: "wrong") { ok data } }')
    assert body == {"data": {"checkPin": {"ok": False, "data": None}}}
    assert await saved() == 1


async def test_every_null_a_result_type_allows_is_answered(client: TestClient) -> None:
    body = await client.graphql(
        "mutation { answersEmpty { anything either oneOf things eithers level root computed } answersNoneItems }"
    )
    empty = dict.fromkeys(("anything", "either", "oneOf", "level", "root", "computed"))
    empty |= {"things": [None, 1], "eithers": [None, "a"]}
    assert body == {"data": {"answersEmpty": empty, "answersNoneItems": [None, 1]}}
    assert await saved() == 2


# --- unchanged ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "answer"),
    [
        ("mutation { a: fine { total } }", {"total": 1}),
        ("mutation { a: answersNothing { number } }", None),
        ("mutation { a: returnsNone }", True),
    ],
)
async def test_an_answer_graphql_can_send_is_saved(client: TestClient, query: str, answer: Any) -> None:
    assert await client.graphql(query) == {"data": {"a": answer}}
    assert await saved() == 1


async def test_a_relation_is_loaded_after_the_commit_and_fails_alone(client: TestClient) -> None:
    body = await client.graphql("mutation { paidBill { number payer { visits } } }")
    assert body["data"] == {"paidBill": {"number": 1, "payer": None}}
    assert only_error(body)["path"] == ["paidBill", "payer", "visits"]
    assert await saved() == 1


async def test_a_null_directive_variable_in_a_query_is_answered_as_before(client: TestClient) -> None:
    body = await client.graphql("query Read($yes: Boolean = true) { readBig { label @include(if: $yes) } }", {"yes": None})
    assert body["data"] == {"readBig": None}
    assert only_error(body)["extensions"] == {"code": "internal_error"}


async def test_a_read_only_action_still_answers_the_rest_of_the_object(client: TestClient) -> None:
    body = await client.graphql("{ readBig { label total } }")
    assert body["data"] == {"readBig": {"label": "maybe", "total": None}}
    assert only_error(body)["path"] == ["readBig", "total"]


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])
async def test_the_other_doors_send_the_number_and_save(client: TestClient, via: Any) -> None:
    result = await client.call("big_in_model", {}, via=via)
    assert result.ok, result
    assert result.data == {"label": "receipt", "total": BIG}
    assert await saved() == 1


async def test_action_middleware_sees_the_actions_own_result(client: TestClient) -> None:
    await client.graphql("mutation { fine { total } }")
    [result] = calls
    assert type(result) is sys.modules[MODULE].Receipt


# --- the answer is the record as saved ------------------------------------------------------------


async def test_values_filled_in_on_flush_reach_the_client(client: TestClient) -> None:
    bill = sys.modules[MODULE].Bill

    @event.listens_for(bill, "before_insert")
    def fill(mapper: Any, connection: Any, row: Any) -> None:
        if row.note == "fill me":
            row.note = "from before_insert"

    body = await client.graphql("mutation { unsaved { id note createdAt updatedAt } }")
    answer = body["data"]["unsaved"]
    async with context(actor=system("test"), org=None):
        [stored] = await bill.query().get()
    assert answer["id"] == stored.id
    assert answer["note"] == stored.note == "from before_insert"
    assert answer["createdAt"] and answer["updatedAt"]


async def test_the_update_time_set_on_flush_reaches_the_client(client: TestClient) -> None:
    bill = sys.modules[MODULE].Bill
    async with context(actor=system("test"), org=None) as ctx:
        old = bill(number=1)
        await old.save()
        await ctx.session.execute(update(bill).values(updated_at=datetime(2020, 1, 1, tzinfo=UTC)))
        key = old.id
    body = await client.graphql(f"mutation {{ renumber(billId: {key}) {{ number updatedAt }} }}")
    assert body["data"]["renumber"]["number"] == 2
    assert not body["data"]["renumber"]["updatedAt"].startswith("2020")


async def test_a_change_an_event_handler_makes_is_not_in_the_answer(client: TestClient) -> None:
    body = await client.graphql("mutation { handlerChangesRecord { note } handlerChangesDict }")
    assert body == {"data": {"handlerChangesRecord": {"note": "from handle"}, "handlerChangesDict": {"saved": True}}}


async def test_a_computed_field_runs_inside_the_action(client: TestClient) -> None:
    body = await client.graphql("mutation { whereAmI { inAction } }")
    assert body == {"data": {"whereAmI": {"inAction": True}}}
    assert (await client.call("where_am_i", {}, via="rest")).data["in_action"] is True
