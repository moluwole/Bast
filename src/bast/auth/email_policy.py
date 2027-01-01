"""The address policy: the rules a new account address must meet (Register, InviteMember, ChangeEmail's
`new_email`, and an app's own action through `check_new_email`).

A rule is a callable `rule(address) -> str | None`, or an async one: it gets the address trimmed and lower-cased, and
returns a message (in the "Must be ..." style of a field's detail) when it refuses it, None when it accepts it. A rule
never changes the address. Whatever the rules, Bast always lower-cases the address first (the database's
`ck_users_email_lower` and sign-in depend on it) and, after the sync rules and before the async ones, refuses one
the mail module cannot send to (`bast._address.check_address`: no display name, quoted local part or IP literal),
since Bast mails these addresses: an async rule only ever gets an address it can send to.

An app gives its own list as `Bast(email_policy=[...])`; without one the policy is `[DefaultAddress()]`, Bast's
default rule (`bast.validation.clean_email`). `[]` leaves only the mail check, so `a@intranet` is accepted;
`[DefaultAddress(), my_rule]` refuses more than the default.

Where the rules run: the sync ones in the `Email` input type, so a refusal is answered in the same 422 as the other
fields; the async ones in the action, once every input (and every sync rule) has passed. In each place the first
refusal is the answer. The async rules run, at `Register`, before the password policy and the address-taken check;
at `InviteMember`, after the role check and before the organization row is locked, so an app's lookup never runs
while that lock is held; at `ChangeEmail`, after the current password is checked, so it never runs for a caller who
has not proved it. Addresses already on an account (Login, RequestPasswordReset) are never checked against it.
"""

import inspect
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Final, cast

from bast._address import check_address
from pydantic_core import PydanticCustomError

from bast.errors import FieldError, InvalidInput
from bast.hooks import get_hooks
from bast.validation import clean_email

EmailRule = Callable[[str], "str | None | Awaitable[str | None]"]
"""An address rule: `(address) -> message | None`, sync or async."""

NOT_AN_EMAIL: Final = "Must be an email address"
"""The detail for an address Bast's default rule or the mail check refuses."""

MAX_EMAIL_LENGTH: Final = 320
"""The longest address Bast stores (`Email`'s bound, and `check_new_email`'s), whatever the policy."""

_REFUSED: Final = "Invalid input"


class DefaultAddress:
    """Bast's default rule (`bast.validation.clean_email`): an ASCII local part and a domain that is `localhost`, a
    hostname whose last label is two or more letters or `xn--` punycode, or an IP literal; at most 320 characters.
    Refuses `a@intranet` and `josé@example.com`."""

    def __call__(self, address: str) -> str | None:
        _, problems = clean_email(address)
        return NOT_AN_EMAIL if problems else None

    def __repr__(self) -> str:
        return "DefaultAddress()"


_DEFAULT_POLICY: Final = (DefaultAddress(),)


def is_async_rule(rule: object) -> bool:
    """Whether `rule` is an `async def` function, or an object whose `__call__` is (through any `functools.partial`)."""
    while isinstance(rule, partial):
        rule = rule.func  # pyright: ignore[reportUnknownMemberType]
    return inspect.iscoroutinefunction(rule) or inspect.iscoroutinefunction(getattr(rule, "__call__", None))


def _rules() -> tuple[EmailRule, ...]:
    rules = get_hooks().email_policy
    return _DEFAULT_POLICY if rules is None else rules


def _checked(rule: object, message: object) -> str | None:
    if message is None:
        return None
    if not isinstance(message, str) or not message:
        # The type, never the value: a buggy rule's return may hold the address.
        raise TypeError(f"email rule {rule!r} returned a {type(message).__name__}: return a message or None")
    return message


def entry(message: str) -> FieldError:
    """A refusal's detail entry: `not_an_email` for Bast's own (`NOT_AN_EMAIL`), else `invalid`, as for any app rule's
    message (a bare message's code, `bast.errors.DEFAULT_CODE`)."""
    if message == NOT_AN_EMAIL:
        return FieldError(code="not_an_email", message=NOT_AN_EMAIL)
    return FieldError(code="invalid", message=message)


def refusal(message: str) -> PydanticCustomError:
    """A refusal raised in the `Email` type, with `entry`'s code. A rule's message is passed as context, never as
    the template, so braces in it are kept as they are."""
    if message == NOT_AN_EMAIL:
        return PydanticCustomError("not_an_email", NOT_AN_EMAIL)
    return PydanticCustomError("invalid", "{reason}", {"reason": message})


def mailable(address: str) -> str:
    """`address` trimmed and lower-cased; ValueError unless the mail module can send to it (a bare address, never
    `Name <a@b.co>`). The rule for an address already on an account, and the check after every policy."""
    email = address.strip().lower()
    try:
        check_address("An email address", email, bare=True)
    except ValueError:
        raise refusal(NOT_AN_EMAIL) from None
    return email


def sync_refusal(email: str) -> str | None:
    """The first refusal of the policy's sync rules for `email` (already trimmed and lower-cased), else None. The
    async rules are skipped: the action runs them (`async_refusal`). A sync rule that raises, or returns an
    awaitable, is a bug in the app: `RuntimeError` or `TypeError`, naming the rule and never the address. (Raised in
    the `Email` type, a `ValueError` would become the field's detail, the rule's own text, sent to the client.)"""
    for rule in _rules():
        if is_async_rule(rule):
            continue
        try:
            message = rule(email)
        except Exception as error:
            raise RuntimeError(f"email rule {rule!r} raised {type(error).__name__}") from None
        if inspect.isawaitable(message):
            if inspect.iscoroutine(message):
                message.close()
            raise TypeError(f"email rule {rule!r} returned an awaitable: make it async def")
        found = _checked(rule, message)
        if found is not None:
            return found
    return None


async def async_refusal(email: str) -> str | None:
    """The first refusal of the policy's async rules for `email`, else None."""
    for rule in _rules():
        if not is_async_rule(rule):
            continue
        found = _checked(rule, await cast("Awaitable[object]", rule(email)))
        if found is not None:
            return found
    return None


async def check_async_rules(email: str, *, field: str = "email") -> None:
    """Run the policy's async rules on `email` (an address the `Email` type passed): `InvalidInput` on `field` with
    the first refusal. With the default policy, none."""
    message = await async_refusal(email)
    if message is not None:
        raise InvalidInput(_REFUSED, details={field: [entry(message)]})


async def check_new_email(address: str, *, field: str = "email") -> str:
    """Check a new address against the installed policy (`Bast(email_policy=...)`, else `[DefaultAddress()]`), for an
    app's own action taking a plain `str`, as the built-in actions do: trim and lower-case it (at most
    `MAX_EMAIL_LENGTH` characters), the sync rules in order, the mail check, then the async rules in order. Returns
    the address; `InvalidInput` with `details={field: [entry]}` (the first refusal: `not_an_email` for Bast's own,
    `invalid` for an app rule's message) if
    refused. A rule that raises, or returns anything but a non-empty message or None (a sync one an awaitable), is a
    bug in the app and raises.
    A non-`str` raises `TypeError`."""
    if not isinstance(address, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"Expected text, got {type(address).__name__}")
    email = address.strip().lower()
    if len(email) > MAX_EMAIL_LENGTH:
        raise InvalidInput(_REFUSED, details={field: FieldError(code="not_an_email", message=NOT_AN_EMAIL)})
    found = sync_refusal(email)
    if found is None:
        try:
            mailable(email)
        except ValueError:
            found = NOT_AN_EMAIL
    if found is None:
        found = await async_refusal(email)  # only ever an address the mail module can send to
    if found is not None:
        raise InvalidInput(_REFUSED, details={field: [entry(found)]})
    return email


__all__ = ["NOT_AN_EMAIL", "DefaultAddress", "EmailRule", "check_new_email"]
