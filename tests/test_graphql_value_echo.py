"""A value GraphQL refuses is never repeated in the answer (17tnw2bu3tv, G31): a variable, a variable's default or a
literal of the wrong type, inside an input object or a list or not, is `bad_request` naming where it came and the
input field path inside it, with the rule it broke; a key the input does not take is named only when it is a
GraphQL-style name of at most 64 characters; a syntax error prints no string or number of the document. Nothing
Bast logs holds the value."""

import logging
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest

from bast import Bast
from bast.settings import Settings
from bast.testing import TestClient

APP = "tests.apps.value_echo"
MARKER = "hunter2SECRET"
INT_RULE = "an Int is a whole number from -2147483648 to 2147483647"
SEND = (
    "mutation($invite: InviteInput!, $flag: Boolean, $name: String, $f: Float, $n: Int) "
    "{ send(invite: $invite, flag: $flag, name: $name, f: $f, n: $n) }"
)
OK = {"email": "a@example.com"}


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("mcp", "realtime"), settings=settings)
    async with TestClient(app) as running:
        yield running


async def refused(client: TestClient, caplog: pytest.LogCaptureFixture, document: str, variables: Any = None) -> list[str]:
    """The messages of a request GraphQL refused: each `bad_request`, none holding the marker, nothing logged with it."""
    with caplog.at_level(logging.DEBUG):
        body = await client.graphql(document, variables)
    assert body.get("data") is None, body
    assert MARKER not in str(body), body
    assert MARKER not in caplog.text
    assert {error["extensions"]["code"] for error in body["errors"]} == {"bad_request"}, body
    return [error["message"] for error in body["errors"]]


@pytest.mark.parametrize(
    ("variables", "messages"),
    [
        ({"invite": OK, "flag": MARKER}, ["Variable '$flag': a Boolean is true or false"]),
        ({"invite": OK, "name": {"p": MARKER}}, ["Variable '$name': a String is a string"]),
        ({"invite": OK, "name": [MARKER]}, ["Variable '$name': a String is a string"]),
        ({"invite": OK, "f": MARKER}, ["Variable '$f': a Float is a number"]),
        ({"invite": OK, "n": MARKER}, [f"Variable '$n': {INT_RULE}"]),
        ({"invite": MARKER}, ["Variable '$invite': an InviteInput is an object"]),
        ({"invite": {"flag": True}}, ["Variable '$invite': InviteInput needs the field 'email'"]),
        ({"invite": OK | {"nickname": MARKER}}, ["Variable '$invite': InviteInput has no field 'nickname'"]),
        ({"invite": OK | {f"{MARKER}'. Did you mean 'email'?": 1}}, ["Variable '$invite': InviteInput has no such field"]),
        ({"invite": OK | {"owner@tenant.example": 1}}, ["Variable '$invite': InviteInput has no such field"]),
        ({"invite": OK | {"a" * 65: 1}}, ["Variable '$invite': InviteInput has no such field"]),
        ({"invite": OK | {"a" * 64: MARKER}}, [f"Variable '$invite': InviteInput has no field '{'a' * 64}'"]),
        (
            {"invite": OK | {"x": 1, "nick name": 2, "y": 3}},
            [
                "Variable '$invite': InviteInput has no field 'x'",
                "Variable '$invite': InviteInput has no such field",
                "Variable '$invite': InviteInput has no field 'y'",
            ],
        ),
        ({"invite": OK | {"flag": MARKER}}, ["Variable '$invite' at flag: a Boolean is true or false"]),
        ({"invite": OK | {"items": [{"name": "a", "qty": MARKER}]}}, [f"Variable '$invite' at items.0.qty: {INT_RULE}"]),
        (
            {"invite": OK | {"items": [{"name": "a", "qty": 1}, {"name": "b", "qty": 1, "tags": ["ok", {"x": MARKER}]}]}},
            ["Variable '$invite' at items.1.tags.1: a String is a string"],
        ),
        ({"invite": OK | {"items": [{"name": None, "qty": 1}]}}, ["Variable '$invite' at items.0.name: must not be null"]),
        ({"invite": OK | {"items": [MARKER]}}, ["Variable '$invite' at items.0: an ItemInput is an object"]),
        (
            {"invite": OK | {"items": [{"name": "a", "qty": 1, "colour": MARKER}]}},
            ["Variable '$invite' at items.0: ItemInput has no field 'colour'"],
        ),
        ({"invite": OK | {"role": MARKER}}, ["Variable '$invite' at role: not one of Role's values"]),
        ({"invite": OK | {"amount": MARKER}}, ["Variable '$invite' at amount: a Decimal is a decimal string or an integer"]),
    ],
)
async def test_a_variable_value_error_names_where_not_the_value(
    client: TestClient, caplog: pytest.LogCaptureFixture, variables: dict[str, Any], messages: list[str]
) -> None:
    found = await refused(client, caplog, SEND, variables)
    assert found == messages


async def test_a_key_shaped_like_the_marker_is_a_name_and_is_named(client: TestClient) -> None:
    """A key that is a GraphQL-style name is named, whatever it spells: the rule is about its shape."""
    body = await client.graphql(SEND, {"invite": OK | {"hunter2": 1}})
    assert [error["message"] for error in body["errors"]] == ["Variable '$invite': InviteInput has no field 'hunter2'"]


def send(arguments: str) -> str:
    return "mutation { send(" + arguments + ") }"


LONG = "a" * 65


@pytest.mark.parametrize(
    ("document", "messages"),
    [
        (send('invite: {email: "a"}, flag: "hunter2SECRET"'), ["Argument 'flag': a Boolean is true or false"]),
        (send('invite: {email: "a"}, name: hunter2SECRET'), ["Argument 'name': a String is a string"]),
        (send('invite: {email: "a"}, f: "hunter2SECRET"'), ["Argument 'f': a Float is a number"]),
        (send('invite: "hunter2SECRET"'), ["Argument 'invite': an InviteInput is an object"]),
        (send("invite: {flag: true}"), ["Argument 'invite': InviteInput needs the field 'email'"]),
        (send('invite: {email: "a", nickname: "hunter2SECRET"}'), ["Argument 'invite': InviteInput has no field 'nickname'"]),
        (send(f'invite: {{email: "a", {LONG}: "hunter2SECRET"}}'), ["Argument 'invite': InviteInput has no such field"]),
        (send('invite: {email: "a", flag: "hunter2SECRET"}'), ["Argument 'invite' at flag: a Boolean is true or false"]),
        (
            send('invite: {email: "a", items: [{name: "a", qty: 1}, {name: "b", qty: 1, tags: ["ok", {x: "hunter2SECRET"}]}]}'),
            ["Argument 'invite' at items.1.tags.1: a String is a string"],
        ),
        (send('invite: {email: "a", items: [{name: null, qty: 1}]}'), ["Argument 'invite' at items.0.name: must not be null"]),
        (send('invite: {email: "a", items: [{name: "a", qty: "hunter2SECRET"}]}'), [f"Argument 'invite' at items.0.qty: {INT_RULE}"]),
        (send('invite: {email: "a", role: hunter2SECRET}'), ["Argument 'invite' at role: not one of Role's values"]),
        (send('invite: {email: "a", amount: "hunter2SECRET"}'), ["Argument 'invite' at amount: a Decimal is a decimal string or an integer"]),
        (
            'mutation($f: Boolean = "hunter2SECRET") { send(invite: {email: "a"}, flag: $f) }',
            ["Variable '$f': a Boolean is true or false"],
        ),
        (
            'mutation($i: InviteInput = {email: "a", flag: "hunter2SECRET"}) { send(invite: $i) }',
            ["Variable '$i' at flag: a Boolean is true or false"],
        ),
    ],
)
async def test_a_literal_value_error_names_where_not_the_value(
    client: TestClient, caplog: pytest.LogCaptureFixture, document: str, messages: list[str]
) -> None:
    assert await refused(client, caplog, document) == messages


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ('{ health(x: "y" "hunter2SECRET") }', "Syntax Error: Expected Name, found String."),
        ('{ health(x: "hunter2SECRET\\q") }', "Syntax Error: Invalid character escape sequence."),
        ("{ health(x: 12hunter2SECRET) }", "Syntax Error: Invalid number, expected digit."),
        ('{ health(x: "hunter2SECRET', "Syntax Error: Unterminated string."),
        ("{ health(x: 'hunter2SECRET') }", "Syntax Error: Unexpected single quote character."),
        # punctuation is the document's syntax, never a value: it stays (review round 1)
        ("{ health(x: ) }", "Syntax Error: Unexpected ')'."),
        ("{ health } }", "Syntax Error: Unexpected '}'."),
        ("query ($x Int) { health }", "Syntax Error: Expected ':', found Name."),
        ("query (x: Int) { health }", "Syntax Error: Expected '$', found Name."),
        # a value that starts like a quoted punctuator is still a value (review round 2)
        ('{ health(x: 1 "!\'hunter2SECRET") }', "Syntax Error: Expected Name, found String."),
        ('{ health(x: 1 "$\'hunter2SECRET") }', "Syntax Error: Expected Name, found String."),
        ('{ health(x: 1 """:\' hunter2SECRET""") }', "Syntax Error: Expected Name, found BlockString."),
    ],
)
async def test_a_syntax_error_prints_no_string_or_number_of_the_document(
    client: TestClient, caplog: pytest.LogCaptureFixture, document: str, message: str
) -> None:
    assert await refused(client, caplog, document) == [message]


# --- graphql-core's wordings Bast reads (`bast.graphql._value_rule`) --------------------------------------------


def _core_refusals(value: Any, type_: Any) -> list[Any]:
    from graphql.utilities.validate_input_value import validate_input_value

    found: list[Any] = []
    validate_input_value(value, type_, lambda error, _path: found.append(error), True)
    return found


def test_graphql_core_wordings_bast_reads() -> None:
    """graphql-core rewording a refusal Bast reads fails here: Bast would answer "not a valid value", never its text."""
    from graphql import (
        GraphQLBoolean, GraphQLFloat, GraphQLID, GraphQLInputField, GraphQLInputObjectType, GraphQLNonNull, GraphQLString,
    )

    from bast.graphql import _value_rule  # pyright: ignore[reportPrivateUsage]

    typed = GraphQLInputObjectType("PointInput", {"x": GraphQLInputField(GraphQLNonNull(GraphQLString))})
    cases = [
        (MARKER, GraphQLBoolean, "a Boolean is true or false"),
        ({"p": MARKER}, GraphQLString, "a String is a string"),
        (MARKER, GraphQLFloat, "a Float is a number"),
        ({"p": MARKER}, GraphQLID, "an ID is a string or an integer"),
        (MARKER, typed, "a PointInput is an object"),
        ({}, typed, "PointInput needs the field 'x'"),
        ({"x": "a", "y": MARKER}, typed, "PointInput has no such field"),
        ({"x": None}, typed, "must not be null"),
    ]
    for value, type_, rule in cases:
        [refusal] = _core_refusals(value, type_)
        assert _value_rule(refusal, None) == rule, refusal.message


@pytest.mark.parametrize(
    "message",
    [
        "Variable '$flag' has an invalid value: hunter2SECRET",  # graphql-core rewording its prefix
        "Variable '$flag' got invalid value hunter2SECRET; Boolean cannot represent it",
        "Argument 'flag' has invalid value hunter2SECRET.",
    ],
)
def test_a_reworded_value_refusal_is_answered_without_its_text(message: str) -> None:
    """Review round 1: if graphql-core rewords "has invalid value", Bast fails closed, never passing the text on."""
    from graphql import GraphQLError

    from bast.graphql import _value_message  # pyright: ignore[reportPrivateUsage]

    answer = _value_message(GraphQLError(message))
    assert answer is not None and MARKER not in answer


def test_a_reworded_refusal_in_double_quotes_is_answered_without_its_text() -> None:
    """Review round 2: graphql-js 17 quotes with double quotes; a graphql-core that follows still fails closed."""
    from graphql import GraphQLError

    from bast.graphql import _value_message  # pyright: ignore[reportPrivateUsage]

    answer = _value_message(GraphQLError('Variable "$flag" got invalid value "hunter2SECRET"'))
    assert answer is not None and MARKER not in answer
