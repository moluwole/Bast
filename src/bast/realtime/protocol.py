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

from pydantic import BaseModel

from bast import _json
from bast.errors import public_code
from bast.json_depth import too_deep, too_deep_message

MAX_ID_LENGTH: Final = 64
"""The longest message id a client may send."""

MAX_CHANNEL_LENGTH: Final = 200
"""The longest channel name a client may send."""

MAX_ACTION_LENGTH: Final = 200
"""The longest action name a client may send."""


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
    organization: int | str | None
    """A positive integer, or text (a public id): the organization header resolver decides what it names."""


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

_ORDER: Final[dict[str, tuple[str, ...]]] = {
    "auth": ("type", "token", "api_key", "organization"),
    "call": ("type", "id", "action", "input"),
    "subscribe": ("type", "id", "channel"),
    "unsubscribe": ("type", "id", "channel"),
    "ping": ("type", "id"),
}
_FIELDS: Final[dict[str, frozenset[str]]] = {kind: frozenset(names) for kind, names in _ORDER.items()}


def parse(text: str | bytes, *, max_depth: int) -> ClientMessage:
    """The message `text` holds; `ProtocolError` for anything that is not one well-formed client message,
    one nested more than `max_depth` deep (`REQUEST_MAX_JSON_DEPTH`) included."""
    if too_deep(text, max_depth):
        raise ProtocolError(too_deep_message(max_depth))
    try:
        decoded: object = _json.loads(text)
    except _json.JSONDecodeError:
        raise ProtocolError("The message is not valid JSON") from None
    if not isinstance(decoded, dict):
        raise ProtocolError("A message must be a JSON object")
    data = cast(dict[str, object], decoded)
    kind = data.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ProtocolError("Unknown message type: send auth, call, subscribe, unsubscribe or ping")
    if set(data) - _FIELDS[kind]:
        allowed = ", ".join(name for name in _ORDER[kind] if name != "type")
        raise ProtocolError(f"Unknown field in a {kind} message; allowed: {allowed}", _readable_id(data))
    if kind == "auth":
        return _auth(data)
    if kind == "ping":
        return Ping(id=_id(data, required=False))
    message_id = _required_id(data)
    if kind == "call":
        action = data.get("action")
        if not isinstance(action, str) or not action or len(action) > MAX_ACTION_LENGTH:
            raise ProtocolError(f"A call needs an action name of at most {MAX_ACTION_LENGTH} characters", message_id)
        raw = data.get("input", {})
        if not isinstance(raw, dict):
            raise ProtocolError("A call's input must be a JSON object", message_id)
        return Call(id=message_id, action=action, input=cast(dict[str, Any], raw))
    channel = data.get("channel")
    if not isinstance(channel, str) or not channel or len(channel) > MAX_CHANNEL_LENGTH:
        raise ProtocolError(
            f"A {kind} message needs a channel name of at most {MAX_CHANNEL_LENGTH} characters", message_id
        )
    if kind == "subscribe":
        return Subscribe(id=message_id, channel=channel)
    return Unsubscribe(id=message_id, channel=channel)


def exact_input(text: str | bytes, model: type[BaseModel]) -> dict[str, Any]:
    """A call's input read again from its frame `text` (which `parse` read) with each number's text kept and
    settled for `model`, the action's input (`bast._json.exact_input`): for an action whose input holds a `Decimal`,
    so a decimal sent as a number is exact.
    `JSONTooCostly` for a frame too costly to read so (`bast._json._EXACT_MOST`); `ProtocolError` for any other
    refusal, which `parse` would already have made: the exact read refuses only what `loads` refuses."""
    try:
        decoded: object = _json.loads(text, exact_fractions=True)
    except _json.JSONTooCostly:
        raise
    except _json.JSONDecodeError:
        raise ProtocolError("The message is not valid JSON") from None
    raw = cast(dict[str, object], decoded).get("input", {})
    return cast(dict[str, Any], _json.exact_input(model, raw))


def _readable_id(data: dict[str, object]) -> str | None:
    """The message's id when it is a valid one, for an error answering it; else None."""
    value = data.get("id")
    return value if isinstance(value, str) and 0 < len(value) <= MAX_ID_LENGTH else None


def _id(data: dict[str, object], *, required: bool) -> str | None:
    value = data.get("id")
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_ID_LENGTH:
        raise ProtocolError(f"A message id must be a string of 1 to {MAX_ID_LENGTH} characters")
    return value


def _required_id(data: dict[str, object]) -> str:
    value = data.get("id")
    if not isinstance(value, str) or not value or len(value) > MAX_ID_LENGTH:
        raise ProtocolError(f"A message id must be a string of 1 to {MAX_ID_LENGTH} characters")
    return value


def _organization_form() -> str:
    return "its public id" if public_organizations() else "a positive integer"


MAX_ORGANIZATION_TEXT: Final = 64
"""The longest organization public id an auth message may carry (the header resolver then checks its form)."""


def public_organizations() -> bool:
    """Whether the app names organizations by a public id (`public_ids`): an organization a client sends is
    then that text, and an integer names none."""
    from bast.hooks import get_hooks

    if "database" not in get_hooks().features:
        return False
    from bast.models.ids import organization_public_id

    return organization_public_id() is not None


def _organization_id(value: object) -> bool:
    """Whether `value` may name an organization: a positive integer, or with public ids non-empty text (the
    organization header resolver then checks its form)."""
    if public_organizations():
        return isinstance(value, str) and 0 < len(value) <= MAX_ORGANIZATION_TEXT
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _auth(data: dict[str, object]) -> Auth:
    token, api_key, organization = data.get("token"), data.get("api_key"), data.get("organization")
    for name, value in (("token", token), ("api_key", api_key)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ProtocolError(f"auth: {name} must be a non-empty string")
    if token is not None and api_key is not None:
        raise ProtocolError("auth: send either a token or an api_key, not both")
    if organization is not None and not _organization_id(organization):
        raise ProtocolError(f"auth: organization must be an organization id ({_organization_form()})")
    return Auth(
        token=cast(str | None, token),
        api_key=cast(str | None, api_key),
        organization=cast(int | str | None, organization),
    )


def message(kind: str, **fields: Any) -> bytes:
    """A server message of `kind` with `fields` (plain JSON values)."""
    return _json.dumps({"type": kind, **fields})


def result(id: str, data: bytes | None) -> bytes:
    """The answer to call `id`: `data` is the action's result already rendered as JSON (REST's body), None
    for an action that answers nothing."""
    return b'{"type":"result","id":' + _json.dumps(id) + b',"data":' + (b"null" if data is None else data) + b"}"


def error(id: str | None, code: str, text: str, details: Any) -> bytes:
    """The error answering message `id` (None: one whose id could not be read), in REST's error body."""
    body = {"code": public_code(code), "message": text, "details": details}
    return _json.dumps({"type": "error", "id": id, "error": body})


def push(channel: str, event: str, data: bytes) -> bytes:
    """A publication on `channel`: `data` is already JSON."""
    return (
        b'{"type":"message","channel":' + _json.dumps(channel) + b',"event":' + _json.dumps(event)
        + b',"data":' + data + b"}"
    )
