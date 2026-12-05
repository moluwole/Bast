"""The id of the request being served, kept in a ContextVar so every log line of the request can carry it.

Stdlib only: the logging module and the HTTP middleware both read it without pulling anything else in.
"""

import re
import uuid
from contextvars import ContextVar, Token
from typing import Final

_ACCEPTED: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")

_current: ContextVar[str | None] = ContextVar("bast_request_id", default=None)


def request_id() -> str | None:
    """The id of the request this task is serving, or None outside one."""
    return _current.get()


def set_request_id(value: str | None) -> Token[str | None]:
    """Make `value` the current request id; pass the token to `reset_request_id` to undo it."""
    return _current.set(value)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the request id from before the `set_request_id` that returned `token`."""
    _current.reset(token)


def accept_request_id(header: str | None) -> str:
    """The id to use for a request that sent `header` as its request id.

    The header is kept only if it is 1 to 64 letters, digits, `_` or `-` (so it is safe in a log line
    and in a response header); anything else, or no header, gets a fresh random id (32 hex characters).
    """
    if header is not None and _ACCEPTED.fullmatch(header):
        return header
    return uuid.uuid4().hex
