"""The realtime door's message format: what a client may send, and how it is refused."""

import pytest

from bast import _json
from bast.realtime.protocol import (
    MAX_ID_LENGTH,
    Auth,
    Call,
    ClientMessage,
    Ping,
    ProtocolError,
    Subscribe,
    Unsubscribe,
    error,
    message,
    parse as parse_message,
    result,
)


def parse(text: str | bytes) -> ClientMessage:
    return parse_message(text, max_depth=64)


def test_auth_with_a_token_and_an_organization() -> None:
    assert parse('{"type": "auth", "token": "t", "organization": 12}') == Auth(token="t", api_key=None, organization=12)


def test_auth_with_an_api_key() -> None:
    assert parse('{"type": "auth", "api_key": "k"}') == Auth(token=None, api_key="k", organization=None)


def test_auth_without_a_credential_is_anonymous() -> None:
    assert parse('{"type": "auth"}') == Auth(token=None, api_key=None, organization=None)


def test_call_subscribe_unsubscribe_ping() -> None:
    assert parse('{"type": "call", "id": "c1", "action": "a", "input": {"x": 1}}') == Call(id="c1", action="a", input={"x": 1})
    assert parse('{"type": "call", "id": "c1", "action": "a"}') == Call(id="c1", action="a", input={})
    assert parse('{"type": "subscribe", "id": "s", "channel": "orders.1"}') == Subscribe(id="s", channel="orders.1")
    assert parse('{"type": "unsubscribe", "id": "s", "channel": "orders.1"}') == Unsubscribe(id="s", channel="orders.1")
    assert parse('{"type": "ping", "id": "p"}') == Ping(id="p")
    assert parse('{"type": "ping"}') == Ping(id=None)


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("not json", "not valid JSON"),
        ("[1]", "a JSON object"),
        ('{"type": "nope"}', "Unknown message type"),
        ('{"id": "x"}', "Unknown message type"),
        ('{"type": "auth", "token": 1}', "token"),
        ('{"type": "auth", "token": ""}', "token"),
        ('{"type": "auth", "api_key": "k", "token": "t"}', "not both"),
        ('{"type": "auth", "organization": "12"}', "organization"),
        ('{"type": "auth", "organization": true}', "organization"),
        ('{"type": "auth", "organization": 0}', "organization"),
        ('{"type": "call", "action": "a"}', "id"),
        ('{"type": "call", "id": 5, "action": "a"}', "id"),
        ('{"type": "call", "id": "c"}', "action"),
        ('{"type": "call", "id": "c", "action": "a", "input": []}', "input"),
        ('{"type": "subscribe", "id": "s"}', "channel"),
        ('{"type": "subscribe", "id": "s", "channel": ""}', "channel"),
        ('{"type": "call", "id": "c", "action": "a", "extra": 1}', "allowed: id, action, input"),
        ('{"type": "auth", "secret": 1}', "allowed: token, api_key, organization"),
        ('{"type": "auth", "api_key": ""}', "api_key"),
        ('{"type": "unsubscribe", "id": "s"}', "channel"),
        ('{"type": "subscribe", "id": "s", "channel": "' + "c" * 201 + '"}', "channel"),
        ('{"type": "call", "id": "c", "action": "' + "a" * 201 + '"}', "action"),
        ('{"type": "call", "id": "' + "x" * 65 + '", "action": "a"}', "id"),
    ],
)
def test_malformed_messages_are_refused_with_a_reason(text: str, complaint: str) -> None:
    with pytest.raises(ProtocolError, match=complaint):
        parse(text)


def test_a_refusal_never_echoes_what_the_client_sent() -> None:
    with pytest.raises(ProtocolError) as refused:
        parse('{"type": "call", "id": "a", "SECRET-token-abc": 1}')
    assert "SECRET" not in refused.value.message


def test_a_ping_with_a_null_id_has_none() -> None:
    assert parse('{"type": "ping", "id": null}') == Ping(id=None)


def test_a_refusal_keeps_the_id_it_could_read() -> None:
    with pytest.raises(ProtocolError) as refused:
        parse('{"type": "call", "id": "c9"}')
    assert refused.value.id == "c9"


def test_ids_are_bounded() -> None:
    parse(_json.dumps({"type": "ping", "id": "x" * MAX_ID_LENGTH}).decode())
    with pytest.raises(ProtocolError, match="id"):
        parse(_json.dumps({"type": "ping", "id": "x" * (MAX_ID_LENGTH + 1)}).decode())


def test_server_messages_are_json_text() -> None:
    assert _json.loads(message("pong", id="p")) == {"type": "pong", "id": "p"}
    assert _json.loads(result("c1", b'{"a":1}')) == {"type": "result", "id": "c1", "data": {"a": 1}}
    assert _json.loads(result("c1", None)) == {"type": "result", "id": "c1", "data": None}
    assert _json.loads(error("c1", "forbidden", "No", None)) == {
        "type": "error",
        "id": "c1",
        "error": {"code": "forbidden", "message": "No", "details": None},
    }


@pytest.mark.parametrize("depth", [3, 1025, 100_000])
def test_a_message_nested_past_the_cap_is_refused_before_it_is_decoded(depth: int) -> None:
    text = '{"type": "call", "id": "c1", "action": "a", "input": {"x": ' + "[" * depth + "]" * depth + "}}"
    with pytest.raises(ProtocolError) as caught:
        parse_message(text, max_depth=4)
    assert caught.value.message == "The JSON is nested more deeply than allowed (4 levels)"


def test_a_message_at_the_cap_is_parsed() -> None:
    text = '{"type": "call", "id": "c1", "action": "a", "input": {"x": [[]]}}'
    assert parse_message(text, max_depth=4) == Call(id="c1", action="a", input={"x": [[]]})
