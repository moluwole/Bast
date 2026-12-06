"""`Notification`: a class naming its channels and what it says on each, and the content it returns."""

import copy
import json
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast, get_args

from bast._naming import snake_case
from bast.errors import ConfigurationError, InvalidInput

if TYPE_CHECKING:
    from bast.auth.models import User

Channel = Literal["mail", "in_app"]
"""Where a notification is delivered: an email (`bast.mail`) or the user's in-app list."""

CHANNELS: Final[tuple[str, ...]] = get_args(Channel)
MAX_KIND_LENGTH: Final = 128
MAX_TITLE_LENGTH: Final = 255
MAX_DATA_BYTES: Final = 16 * 1024


@dataclass(frozen=True)
class MailContent:
    """What a notification says by mail: a subject and a text and/or html body, through the default mailer or
    the one named in `mailer`."""

    subject: str
    text: str | None = None
    html: str | None = None
    mailer: str | None = None

    def __post_init__(self) -> None:
        if not self.subject.strip():
            raise InvalidInput("A mail notification needs a subject")
        if self.text is None and self.html is None:
            raise InvalidInput("A mail notification needs text or html")


@dataclass(frozen=True)
class InAppContent:
    """What a notification says in the app: a title (at most 255 characters), an optional body, and `data` the
    client can use (an id to link to): a JSON object of at most 16 KiB. `data` is copied."""

    title: str
    body: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise InvalidInput("An in-app notification needs a title")
        if len(self.title) > MAX_TITLE_LENGTH:
            raise InvalidInput(f"An in-app notification's title is at most {MAX_TITLE_LENGTH} characters")
        object.__setattr__(self, "data", _checked_data(self.data))


def _checked_data(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("An in-app notification's data must be a JSON object")
    _check_keys(data)
    try:
        encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise InvalidInput(f"An in-app notification's data must be JSON: {error}") from None
    if len(encoded.encode()) > MAX_DATA_BYTES:
        raise InvalidInput(f"An in-app notification's data is at most {MAX_DATA_BYTES // 1024} KiB of JSON")
    return copy.deepcopy(dict(data))


def _check_keys(value: Any) -> None:
    """Every object key must be text: `json.dumps` quietly turns `1` into `"1"`, so the data would not read back as given."""
    if isinstance(value, Mapping):
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(key, str):
                raise InvalidInput(f"An in-app notification's data must be JSON: the key {key!r} is not text")
            _check_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            _check_keys(item)


class Notification:
    """Base class for a notification: set `channels`, optionally `kind`, and override `to_mail` and/or
    `to_in_app` for each channel listed.

    `kind` names the notification for clients (stored with each in-app copy): by default the class name in
    snake case (`InvoicePaid` -> `invoice_paid`), at most 128 characters. It is not inherited: a subclass
    that does not set its own gets its own name.

    A class that lists no channel, an unknown or repeated one, a channel it does not write, or a too long
    kind is a ConfigurationError where it is defined.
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

    def to_mail(self, user: "User") -> MailContent | Awaitable[MailContent]:
        """What the `mail` channel sends `user` (override it, sync or async, when `channels` lists "mail")."""
        raise NotImplementedError(f"{type(self).__name__} does not define to_mail")

    def to_in_app(self, user: "User") -> InAppContent | Awaitable[InAppContent]:
        """What the `in_app` channel stores for `user` (override it, sync or async, when `channels` lists "in_app")."""
        raise NotImplementedError(f"{type(self).__name__} does not define to_in_app")


def _choices() -> str:
    return ", ".join(repr(channel) for channel in CHANNELS)


def notification_classes() -> list[type[Notification]]:
    """Every `Notification` subclass that is still alive (a class nothing refers to any more is not listed)."""
    found: list[type[Notification]] = []
    pending = list(Notification.__subclasses__())
    while pending:
        cls = pending.pop()
        found.append(cls)
        pending.extend(cls.__subclasses__())
    return found
