"""The realtime door's messages: JSON text frames, each an object with a `type`.

Client to server:

    {"type": "auth", "token": "<access token>", "organization": 12}   (or "api_key"; neither: anonymous)
    {"type": "call", "id": "c1", "action": "create_order", "input": {...}}
    {"type": "subscribe", "id": "s1", "channel": "orders.42"}
    {"type": "unsubscribe", "id": "s2", "channel": "orders.42"}
    {"type": "ping", "id": "p1"}                                       ("id" optional)

Server to client: `ready`, `result`, `error` (REST's error body under "error"), `subscribed`, `unsubscribed`,
`message` (a publication) and `pong`. An `id` is a client string of at most `MAX_ID_LENGTH` characters, echoed
back on the answer to it. `parse` refuses anything else with a `ProtocolError` naming the problem, never
echoing a value back.
"""

from dataclasses import dataclass, field
from typing import Any, Final, cast

import orjson

MAX_ID_LENGTH: Final = 64
"""The longest message id a client may send."""

MAX_CHANNEL_LENGTH: Final = 200
"""The longest channel name a client may send."""


class ProtocolError(Exception):
    """A client message the door cannot read: answered `bad_request`, with `id` when it could be read."""

    def __init__(self, message: str, id: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.id = id


@dataclass(frozen=True)
class Auth:
    token: str | None
    api_key: str | None
    organization: int | None


@dataclass(frozen=True)
class Call:
    id: str
    action: str
    input: dict[str, Any] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class Subscribe:
    id: str
    channel: str


@dataclass(frozen=True)
class Unsubscribe:
    id: str
    channel: str


@dataclass(frozen=True)
class Ping:
    id: str | None


type ClientMessage = Auth | Call | Subscribe | Unsubscribe | Ping

_FIELDS: Final[dict[str, frozenset[str]]] = {
    "auth": frozenset({"type", "token", "api_key", "organization"}),
    "call": frozenset({"type", "id", "action", "input"}),
    "subscribe": frozenset({"type", "id", "channel"}),
    "unsubscribe": frozenset({"type", "id", "channel"}),
    "ping": frozenset({"type", "id"}),
}


def parse(text: str | bytes) -> ClientMessage:
    """The message `text` holds; `ProtocolError` for anything that is not one well-formed client message."""
    try:
        decoded: object = orjson.loads(text)
    except orjson.JSONDecodeError:
        raise ProtocolError("The message is not valid JSON") from None
    if not isinstance(decoded, dict):
        raise ProtocolError("A message must be a JSON object")
    data = cast(dict[str, object], decoded)
    kind = data.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ProtocolError("Unknown message type: send auth, call, subscribe, unsubscribe or ping")
    id = _id(data, required=kind not in ("auth", "ping")) if kind != "auth" else None
    unknown = sorted(set(data) - _FIELDS[kind])
    if unknown:
        raise ProtocolError(f"Unknown field in a {kind} message: {', '.join(unknown)}"[:200], id)
    if kind == "auth":
        return _auth(data)
    if kind == "call":
        assert id is not None
        action = data.get("action")
        if not isinstance(action, str) or not action:
            raise ProtocolError("A call needs an action name", id)
        raw = data.get("input", {})
        if not isinstance(raw, dict):
            raise ProtocolError("A call's input must be a JSON object", id)
        return Call(id=id, action=action, input=cast(dict[str, Any], raw))
    if kind == "ping":
        return Ping(id=id)
    assert id is not None
    channel = data.get("channel")
    if not isinstance(channel, str) or not channel or len(channel) > MAX_CHANNEL_LENGTH:
        raise ProtocolError(f"A {kind} message needs a channel name of at most {MAX_CHANNEL_LENGTH} characters", id)
    return Subscribe(id=id, channel=channel) if kind == "subscribe" else Unsubscribe(id=id, channel=channel)


def _id(data: dict[str, object], *, required: bool) -> str | None:
    value = data.get("id")
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_ID_LENGTH:
        raise ProtocolError(f"A message id must be a string of 1 to {MAX_ID_LENGTH} characters")
    return value


def _auth(data: dict[str, object]) -> Auth:
    token, api_key, organization = data.get("token"), data.get("api_key"), data.get("organization")
    for name, value in (("token", token), ("api_key", api_key)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ProtocolError(f"auth: {name} must be a non-empty string")
    if token is not None and api_key is not None:
        raise ProtocolError("auth: send either a token or an api_key, not both")
    if organization is not None and (isinstance(organization, bool) or not isinstance(organization, int) or organization < 1):
        raise ProtocolError("auth: organization must be an organization id (a positive integer)")
    return Auth(
        token=cast(str | None, token), api_key=cast(str | None, api_key), organization=organization
    )


def message(kind: str, **fields: Any) -> bytes:
    """A server message of `kind` with `fields` (plain JSON values)."""
    return orjson.dumps({"type": kind, **fields})


def result(id: str, data: bytes | None) -> bytes:
    """The answer to call `id`: `data` is the action's result already rendered as JSON (REST's body), None
    for an action that answers nothing."""
    return b'{"type":"result","id":' + orjson.dumps(id) + b',"data":' + (b"null" if data is None else data) + b"}"


def error(id: str | None, code: str, text: str, details: Any) -> bytes:
    """The error answering message `id` (None: one whose id could not be read), in REST's error body."""
    return orjson.dumps({"type": "error", "id": id, "error": {"code": code, "message": text, "details": details}})
