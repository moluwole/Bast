"""The installed password policy: `Bast(password_policy=[...])` and `check_new_password`, the one check every place
that sets a password runs."""

from types import SimpleNamespace

import pytest

from bast import Bast
from bast.auth import check_new_password
from bast.auth.password_policy import MinimumLength, NumericPassword
from bast.errors import ConfigurationError, InvalidInput
from bast.hooks import get_hooks
from bast.settings import Settings

FEATURES = ("database", "auth")
POLICY_MESSAGE = "The password does not meet the password policy"


def _app(settings: Settings, **options: object) -> Bast:
    return Bast(features=FEATURES, settings=settings, **options)  # type: ignore[arg-type]


def test_a_policy_needs_the_auth_feature(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="password_policy needs the 'auth' feature"):
        Bast(features=("database",), settings=settings, password_policy=[MinimumLength(8)])


def test_every_rule_must_be_callable(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"password_policy\[1\] is not callable"):
        _app(settings, password_policy=[MinimumLength(8), "digits"])


def test_the_app_installs_its_policy(settings: Settings) -> None:
    rules = [MinimumLength(8), NumericPassword()]
    _app(settings, password_policy=rules)
    assert get_hooks().password_policy == tuple(rules)


async def test_the_default_policy_refuses_eleven_characters_and_accepts_twelve(settings: Settings) -> None:
    _app(settings)
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("x" * 11)
    assert refused.value.message == POLICY_MESSAGE
    assert refused.value.details == {"password": ["Must be at least 12 characters"]}
    await check_new_password("x" * 12)


async def test_every_failing_rule_is_reported_in_order(settings: Settings) -> None:
    _app(settings, password_policy=[NumericPassword(), MinimumLength(8)])
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("1234")
    assert refused.value.details == {"password": ["Must not be entirely numeric", "Must be at least 8 characters"]}


async def test_an_async_rule_is_awaited_and_given_the_user(settings: Settings) -> None:
    seen: list[object] = []

    async def breached(password: str, user: object | None) -> str | None:
        seen.append(user)
        return "Found in a breach" if password == "pwned-password" else None

    _app(settings, password_policy=[breached])
    user = SimpleNamespace(email="a@example.com", name="A")
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("pwned-password", user)
    assert refused.value.details == {"password": ["Found in a breach"]}
    await check_new_password("fine-password", user)
    assert seen == [user, user]


async def test_a_rule_that_raises_is_not_turned_into_a_policy_message(settings: Settings) -> None:
    def broken(password: str, user: object | None) -> str | None:
        raise RuntimeError("bug in the app's rule")

    _app(settings, password_policy=[broken])
    with pytest.raises(RuntimeError, match="bug in the app's rule"):
        await check_new_password("whatever-password")


async def test_the_refusal_never_holds_the_password(settings: Settings) -> None:
    _app(settings, password_policy=[MinimumLength(64)])
    secret = "my-secret-passphrase-42"
    with pytest.raises(InvalidInput) as refused:
        await check_new_password(secret)
    assert secret not in repr(refused.value.message) + repr(refused.value.details)
