"""`Notification`: a class naming its channels and what it says on each, and the content it returns."""

import json
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast, get_args

from bast._naming import snake_case
from bast.errors import ConfigurationError, InvalidInput
from bast.models.query import BIGINT_MAX, BIGINT_MIN

if TYPE_CHECKING:
    from bast.auth.models import User

Channel = Literal["mail", "in_app"]
"""Where a notification is delivered: an email (`bast.mail`) or the user's in-app list."""

CHANNELS: Final[tuple[str, ...]] = get_args(Channel)
MAX_KIND_LENGTH: Final = 128
MAX_TITLE_LENGTH: Final = 255
MAX_DATA_BYTES: Final = 16 * 1024
MAX_DATA_DEPTH: Final = 32


@dataclass(frozen=True)
class MailContent:
    """What a notification says by mail: a subject and a text and/or html body, through the default mailer or
    the one named in `mailer`."""

    subject: str
    text: str | None = None
    html: str | None = None
    mailer: str | None = None

    def __post_init__(self) -> None:
        _text("A mail notification's subject", self.subject, required=True)
        for name, value in (("text", self.text), ("html", self.html), ("mailer", self.mailer)):
            if value is not None:
                _text(f"A mail notification's {name}", value)
        if not (self.text and self.text.strip()) and not (self.html and self.html.strip()):
            raise InvalidInput("A mail notification needs text or html")


@dataclass(frozen=True)
class InAppContent:
    """What a notification says in the app: a title (at most 255 characters), an optional body, and `data` the
    client can use (an id to link to): a JSON object of at most 16 KiB, nested at most 32 levels deep, whose
    integers fit in 64 bits. No text in it may hold a NUL character. `data` is copied (mappings inside it
    become plain dicts)."""

    title: str
    body: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict[str, Any])

    def __post_init__(self) -> None:
        _text("An in-app notification's title", self.title, required=True)
        if len(self.title) > MAX_TITLE_LENGTH:
            raise InvalidInput(f"An in-app notification's title is at most {MAX_TITLE_LENGTH} characters")
        if self.body is not None:
            _text("An in-app notification's body", self.body)
        object.__setattr__(self, "data", _checked_data(self.data))


def _text(what: str, value: Any, *, required: bool = False) -> None:
    """`value` must be text that encodes as UTF-8 (a lone surrogate does not) and holds no NUL character
    (PostgreSQL stores neither in text nor in JSON), and not blank when `required`."""
    if not isinstance(value, str):
        raise InvalidInput(f"{what} must be text")
    invalid = False
    try:
        value.encode()
    except UnicodeEncodeError:
        invalid = True
    if invalid:  # raised outside the `except`, so the exception has no __context__ (which holds `value`)
        raise InvalidInput(f"{what} is not valid text (it holds a lone surrogate)")
    if "\x00" in value:
        raise InvalidInput(f"{what} holds a NUL character")
    if required and not value.strip():
        raise InvalidInput(f"{what} cannot be empty")


def _checked_data(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("An in-app notification's data must be a JSON object")
    plain = _plain(data, 1)
    size = 0
    reason: str | None = None
    try:
        encoded = json.dumps(plain, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        size = len(encoded.encode())
    except (TypeError, ValueError) as error:  # UnicodeEncodeError is a ValueError
        reason = str(error)
    if reason is not None:  # raised outside the `except`, so the exception has no __context__ (which holds data)
        raise InvalidInput(f"An in-app notification's data must be JSON: {reason}")
    if size > MAX_DATA_BYTES:
        raise InvalidInput(f"An in-app notification's data is at most {MAX_DATA_BYTES // 1024} KiB of JSON")
    return cast("dict[str, Any]", plain)


def _plain(value: Any, depth: int) -> Any:
    """A copy of `value` with every mapping a plain dict and every sequence a list; every object key must be
    text (`json.dumps` quietly turns `1` into `"1"`, so the data would not read back as given). Containers
    nested deeper than `MAX_DATA_DEPTH` are refused (the walk is recursive). Text, keys included, may hold no
    NUL character, and an integer must fit in 64 bits: the response encoder refuses a bigger one, and SQLite
    reads it back as a float."""
    if isinstance(value, (Mapping, list, tuple)) and depth > MAX_DATA_DEPTH:
        raise InvalidInput(f"An in-app notification's data is nested more than {MAX_DATA_DEPTH} levels deep")
    if isinstance(value, str):
        _text("An in-app notification's data", value)
    elif isinstance(value, int) and not isinstance(value, bool) and not BIGINT_MIN <= value <= BIGINT_MAX:
        raise InvalidInput("An in-app notification's data holds an integer outside the 64-bit range")
    if isinstance(value, Mapping):
        copied: dict[str, Any] = {}
        for key, item in cast("Mapping[Any, Any]", value).items():
            if not isinstance(key, str):
                kind = type(key).__name__  # the type, never the key itself: it may be the caller's content
                raise InvalidInput(f"An in-app notification's data must be JSON: a key is a {kind}, not text")
            _text("An in-app notification's data key", key)
            copied[key] = _plain(item, depth + 1)
        return copied
    if isinstance(value, (list, tuple)):
        return [_plain(item, depth + 1) for item in cast("Sequence[Any]", value)]
    return value


class Notification:
    """Base class for a notification: set `channels`, optionally `kind`, and override `to_mail` and/or
    `to_in_app` for each channel listed.

    `kind` names the notification for clients (stored with each in-app copy): by default the class name in
    snake case (`InvoicePaid` -> `invoice_paid`), at most 128 characters. It is not inherited: a subclass
    that does not set its own gets its own name.

    A class that lists no channel, an unknown or repeated one, a channel it does not write, or a too long
    kind, one holding a NUL character or one that is not valid UTF-8 is a ConfigurationError where it is defined.
    """

    channels: ClassVar[tuple[Channel, ...]] = ("in_app",)
    kind: ClassVar[str]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        name = cls.__name__
        channels: Any = cls.channels
        if not isinstance(channels, tuple) or not channels:
            raise ConfigurationError(f"{name}.channels must be a non-empty tuple of channels ({_choices()})")
        seen: set[str] = set()
        for channel in cast("tuple[Any, ...]", channels):
            if channel not in CHANNELS:
                raise ConfigurationError(f"{name}.channels has an unknown channel {channel!r}: the channels are {_choices()}")
            if channel in seen:
                raise ConfigurationError(f"{name}.channels lists {channel!r} more than once")
            seen.add(channel)
            method = "to_mail" if channel == "mail" else "to_in_app"
            if getattr(cls, method) is getattr(Notification, method):
                raise ConfigurationError(f"{name} lists the {channel!r} channel but does not define {method}")
        if "kind" not in cls.__dict__:
            cls.kind = snake_case(name)
        kind: Any = cls.kind
        if not isinstance(kind, str) or not kind:
            raise ConfigurationError(f"{name}.kind must be a non-empty string")
        if len(kind) > MAX_KIND_LENGTH:
            raise ConfigurationError(f"{name}.kind is at most {MAX_KIND_LENGTH} characters")
        if "\x00" in kind:  # PostgreSQL stores no NUL in text: every send would fail
            raise ConfigurationError(f"{name}.kind holds a NUL character")
        invalid = False
        try:
            kind.encode()
        except UnicodeEncodeError:  # a lone surrogate: the database could store it on no send
            invalid = True
        if invalid:  # raised outside the `except`, so the exception has no __context__ (which holds `kind`)
            raise ConfigurationError(f"{name}.kind is not valid UTF-8 text (it holds a lone surrogate)")

    def to_mail(self, user: "User") -> MailContent | Awaitable[MailContent]:
        """What the `mail` channel sends `user` (override it, sync or async, when `channels` lists "mail")."""
        raise NotImplementedError(f"{type(self).__name__} does not define to_mail")

    def to_in_app(self, user: "User") -> InAppContent | Awaitable[InAppContent]:
        """What the `in_app` channel stores for `user` (override it, sync or async, when `channels` lists "in_app")."""
        raise NotImplementedError(f"{type(self).__name__} does not define to_in_app")


def _choices() -> str:
    return ", ".join(repr(channel) for channel in CHANNELS)


def notification_classes() -> list[type[Notification]]:
    """Every `Notification` subclass that is still alive, in any module (a class nothing refers to any more is not
    listed). The startup mail check looks only at the app's own modules."""
    found: list[type[Notification]] = []
    pending = list(Notification.__subclasses__())
    while pending:
        cls = pending.pop()
        found.append(cls)
        pending.extend(cls.__subclasses__())
    return found
