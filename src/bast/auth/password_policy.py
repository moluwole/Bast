"""The password policy: the rules a new password must meet, checked wherever one is set.

A validator is a callable `validator(password, user) -> str | None`, or an async one: it returns a message when the
password fails (in the "Must be ..." style of a field's detail) and None when it passes. `user` is read with
`getattr` and may be None; where an account is being made it is an unsaved `User` holding the inputs given.
Built-ins, porting Django's rules and defaults (see `COMMON-PASSWORDS-LICENSE` beside this file):

- `MinimumLength(min_length=12)` and `MaximumLength(max_length)` (at most 1024, the `NewPassword` bound);
- `UserAttributeSimilarity(attributes=("email", "name"), max_similarity=0.7)`;
- `CommonPassword(path=None)`: Django's list of common passwords, or a file of your own;
- `NumericPassword()`: refuses a password of digits only.

An app gives its own list as `Bast(password_policy=[...])`; without one the policy is `[MinimumLength(12)]`.
"""

import gzip
import inspect
import re
from collections.abc import Awaitable, Callable
from difflib import SequenceMatcher
from pathlib import Path
from typing import Final

from bast.errors import InvalidInput
from bast.hooks import get_hooks

PASSWORD_MAX_LENGTH: Final = 1024
"""The longest password any door accepts (`NewPassword`, `Password`): a policy may go lower, never higher."""

COMMON_PASSWORDS_PATH: Final = Path(__file__).resolve().parent / "common-passwords.txt.gz"
"""Django 6.1.2's list of 19,640 common passwords, lower-cased, one a line, gzipped."""

PasswordValidator = Callable[[str, object | None], "str | None | Awaitable[str | None]"]
"""A password rule: `(password, user) -> message | None`, sync or async."""


class MinimumLength:
    """Refuses a password shorter than `min_length` characters (at least 1)."""

    def __init__(self, min_length: int = 12) -> None:
        if min_length < 1:
            raise ValueError("min_length must be at least 1")
        self.min_length = min_length

    def __call__(self, password: str, user: object | None) -> str | None:
        if len(password) >= self.min_length:
            return None
        unit = "character" if self.min_length == 1 else "characters"
        return f"Must be at least {self.min_length} {unit}"


class MaximumLength:
    """Refuses a password longer than `max_length` characters (1 to 1024)."""

    def __init__(self, max_length: int) -> None:
        if not 1 <= max_length <= PASSWORD_MAX_LENGTH:
            raise ValueError(f"max_length must be between 1 and {PASSWORD_MAX_LENGTH}")
        self.max_length = max_length

    def __call__(self, password: str, user: object | None) -> str | None:
        if len(password) <= self.max_length:
            return None
        unit = "character" if self.max_length == 1 else "characters"
        return f"Must be at most {self.max_length} {unit}"


def _too_long_to_match(password: str, max_similarity: float, value: str) -> bool:
    """Django's shortcut: a password ten times the value's length (and the value short enough) cannot reach
    `max_similarity`, so the matcher is skipped."""
    return len(password) >= 10 * len(value) and len(value) < max_similarity / 2 * len(password)


class UserAttributeSimilarity:
    """Refuses a password too similar to one of the user's `attributes` (Django's algorithm): the whole value and each
    of its parts split on non-word characters (`ada.lovelace@example.com` -> `ada`, `lovelace`, `example`, `com`),
    compared lower-cased with `SequenceMatcher.quick_ratio() >= max_similarity` (at least 0.1). No user, or an
    attribute missing, empty or not text, is skipped."""

    def __init__(self, attributes: tuple[str, ...] = ("email", "name"), max_similarity: float = 0.7) -> None:
        if max_similarity < 0.1:
            raise ValueError("max_similarity must be at least 0.1")
        self.attributes = tuple(attributes)
        self.max_similarity = max_similarity

    def __call__(self, password: str, user: object | None) -> str | None:
        if user is None:
            return None
        password = password.lower()
        for attribute in self.attributes:
            value = getattr(user, attribute, None)
            if not value or not isinstance(value, str):
                continue
            value = value.lower()
            for part in [*re.split(r"\W+", value), value]:
                if _too_long_to_match(password, self.max_similarity, part):
                    continue
                if SequenceMatcher(a=password, b=part).quick_ratio() >= self.max_similarity:
                    return f"Too similar to the {attribute}"
        return None


class CommonPassword:
    """Refuses a password found in a list of common ones (compared lower-cased and stripped): Django's list by default,
    or the file at `path`, gzipped or plain UTF-8, one password a line (lower-case them: the comparison is). The file
    is read once, when the validator is made; `path` is the app's configuration, never a caller's input."""

    def __init__(self, path: str | Path | None = None) -> None:
        source = COMMON_PASSWORDS_PATH if path is None else Path(path)
        try:
            with gzip.open(source, "rt", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except gzip.BadGzipFile:
            lines = source.read_text(encoding="utf-8").splitlines()
        self.passwords = frozenset(line.strip() for line in lines)

    def __call__(self, password: str, user: object | None) -> str | None:
        return "Too common" if password.lower().strip() in self.passwords else None


class NumericPassword:
    """Refuses a password made only of digits (`str.isdigit`, so other scripts' digits too, as in Django)."""

    def __call__(self, password: str, user: object | None) -> str | None:
        return "Must not be entirely numeric" if password.isdigit() else None


_POLICY_REFUSED: Final = "The password does not meet the password policy"
_DEFAULT_POLICY: Final = (MinimumLength(12),)


async def check_new_password(password: str, user: object | None = None, *, field: str = "password") -> None:
    """Check a password being set against the installed policy (`Bast(password_policy=...)`, else
    `[MinimumLength(12)]`): every rule runs, in order, async ones awaited. `InvalidInput` with
    `details={field: [message, ...]}` (each failing rule's message, never the password) if any fail; `field` is the
    input's name (`new_password` for `ChangePassword`). A rule that raises, or returns anything but a non-empty
    message or None, is a bug in the app and raises. `user` is what the rules read the user's attributes from: the
    account, or an unsaved `User` holding the inputs given."""
    rules = get_hooks().password_policy
    failures: list[str] = []
    for rule in _DEFAULT_POLICY if rules is None else rules:
        message = rule(password, user)
        if inspect.isawaitable(message):
            message = await message
        if message is None:
            continue
        if not isinstance(message, str) or not message:
            # The type, never the value: a buggy rule's return may hold the password.
            raise TypeError(f"password rule {rule!r} returned a {type(message).__name__}: return a message or None")
        failures.append(message)
    if failures:
        raise InvalidInput(_POLICY_REFUSED, details={field: failures})


__all__ = [
    "check_new_password",
    "COMMON_PASSWORDS_PATH",
    "PASSWORD_MAX_LENGTH",
    "CommonPassword",
    "MaximumLength",
    "MinimumLength",
    "NumericPassword",
    "PasswordValidator",
    "UserAttributeSimilarity",
]
