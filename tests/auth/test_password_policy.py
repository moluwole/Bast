"""The installed password policy: `Bast(password_policy=[...])` and `check_new_password`, the one check every place
that sets a password runs."""

from collections.abc import Callable
from types import SimpleNamespace

import pytest

from bast import Bast
from bast.auth import check_new_password
from bast.auth.password_policy import MinimumLength, NumericPassword
from bast.errors import ConfigurationError, FieldError, InvalidInput
from bast.hooks import get_hooks
from bast.settings import Settings

FEATURES = ("database", "auth")
POLICY_MESSAGE = "The password does not meet the password policy"


def _e(code: str, message: str) -> FieldError:
    return {"code": code, "message": message}


def _app(settings: Settings, **options: object) -> Bast:
    return Bast(features=FEATURES, settings=settings, **options)  # type: ignore[arg-type]


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Install `rules` as the policy (what `Bast(password_policy=rules)` does), without building an app."""

    def install(*rules: object) -> None:
        monkeypatch.setattr(get_hooks(), "password_policy", tuple(rules) if rules else None)

    return install


def test_a_policy_needs_the_auth_feature(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="password_policy needs the 'auth' feature"):
        Bast(features=("database",), settings=settings, password_policy=[MinimumLength(8)])


def test_every_rule_must_be_callable(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"password_policy\[1\] is not callable"):
        _app(settings, password_policy=[MinimumLength(8), "digits"])


def test_a_rule_given_as_a_class_is_refused_at_start_up(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"password_policy\[0\] is a class: pass an instance, such as MinimumLength\(12\)"):
        _app(settings, password_policy=[MinimumLength])


async def test_an_empty_policy_has_no_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_hooks(), "password_policy", ())  # Bast(password_policy=[]): not the default
    await check_new_password("x")


def test_the_app_installs_its_policy(settings: Settings, fresh_process: None) -> None:
    rules = [MinimumLength(8), NumericPassword()]
    _app(settings, password_policy=rules)
    assert get_hooks().password_policy == tuple(rules)


async def test_the_default_policy_refuses_eleven_characters_and_accepts_twelve(policy: Callable[..., None]) -> None:
    policy()
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("x" * 11)
    assert refused.value.message == POLICY_MESSAGE
    assert refused.value.details == {"password": [_e("password_too_short", "Must be at least 12 characters")]}
    await check_new_password("x" * 12)


async def test_every_failing_rule_is_reported_in_order(policy: Callable[..., None]) -> None:
    policy(NumericPassword(), MinimumLength(8))
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("1234")
    assert refused.value.details == {
        "password": [
            _e("password_entirely_numeric", "Must not be entirely numeric"),
            _e("password_too_short", "Must be at least 8 characters"),
        ]
    }


async def test_an_async_rule_is_awaited_and_given_the_user(policy: Callable[..., None]) -> None:
    seen: list[object] = []

    async def breached(password: str, user: object | None) -> str | None:
        seen.append(user)
        return "Found in a breach" if password == "pwned-password" else None

    policy(breached)
    user = SimpleNamespace(email="a@example.com", name="A")
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("pwned-password", user)
    assert refused.value.details == {"password": [_e("invalid", "Found in a breach")]}
    await check_new_password("fine-password", user)
    assert seen == [user, user]


async def test_an_app_rule_may_name_its_own_code(policy: Callable[..., None]) -> None:
    def breached(password: str, user: object | None) -> FieldError | None:
        return {"code": "password_breached", "message": "Found in a breach"} if password == "pwned-password" else None

    policy(breached)
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("pwned-password")
    assert refused.value.details == {"password": [_e("password_breached", "Found in a breach")]}


async def test_a_bad_entry_holding_the_password_stays_out_of_the_error(policy: Callable[..., None]) -> None:
    def leaky(password: str, user: object | None) -> object:
        return {"code": password, "message": password, "why": 1}

    policy(leaky)
    with pytest.raises(TypeError) as raised:
        await check_new_password("my-secret-passphrase")
    assert "my-secret-passphrase" not in str(raised.value)


async def test_a_rule_that_raises_is_not_turned_into_a_policy_message(policy: Callable[..., None]) -> None:
    def broken(password: str, user: object | None) -> str | None:
        raise RuntimeError("bug in the app's rule")

    policy(broken)
    with pytest.raises(RuntimeError, match="bug in the app's rule"):
        await check_new_password("whatever-password")


async def test_the_refusal_names_the_field_given(policy: Callable[..., None]) -> None:
    policy()
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("short", field="new_password")
    assert refused.value.details == {"new_password": [_e("password_too_short", "Must be at least 12 characters")]}


async def test_the_refusal_never_holds_the_password(policy: Callable[..., None]) -> None:
    policy(MinimumLength(64))
    secret = "my-secret-passphrase-42"
    with pytest.raises(InvalidInput) as refused:
        await check_new_password(secret)
    assert secret not in repr(refused.value.message) + repr(refused.value.details)


@pytest.mark.parametrize(
    "returned", [True, False, 42, "", {}, {"code": "x"}, {"code": "", "message": "m"}, {"code": "x", "message": "m", "more": 1}]
)
async def test_a_rule_that_returns_neither_a_message_nor_none_is_a_bug(policy: Callable[..., None], returned: object) -> None:
    def odd(password: str, user: object | None) -> object:
        return returned

    policy(odd)
    with pytest.raises(TypeError, match="returned .*: return a message, a code and message, or None"):
        await check_new_password("whatever-password")


async def test_a_bad_return_holding_the_password_stays_out_of_the_error(policy: Callable[..., None]) -> None:
    def leaky(password: str, user: object | None) -> object:
        return (False, password)

    policy(leaky)
    with pytest.raises(TypeError, match="returned a tuple: return a message, a code and message, or None") as raised:
        await check_new_password("my-secret-passphrase")
    assert "my-secret-passphrase" not in str(raised.value)


def test_an_empty_policy_from_the_app_is_not_the_default(settings: Settings, fresh_process: None) -> None:
    _app(settings, password_policy=[])
    assert get_hooks().password_policy == ()


# --- control characters and lone surrogates (17tnw2bv697): refused before, and instead of, any rule -------------

INVALID_CHARACTER = _e("password_invalid_character", "Must not contain control characters")
REFUSED_CHARACTERS = ["\x00", "\t", "\n", "\r", "\x1b", "\x7f", "\x85", "\x9f", "\ud800", "\udfff"]


@pytest.mark.parametrize("char", REFUSED_CHARACTERS)
async def test_a_control_character_or_lone_surrogate_is_refused(policy: Callable[..., None], char: str) -> None:
    policy()
    with pytest.raises(InvalidInput) as refused:
        await check_new_password(f"a long passphrase{char}here")
    assert refused.value.message == POLICY_MESSAGE
    assert refused.value.details == {"password": [INVALID_CHARACTER]}


async def test_the_character_refusal_names_the_field_given(policy: Callable[..., None]) -> None:
    policy()
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("a long passphrase\x00here", field="new_password")
    assert refused.value.details == {"new_password": [INVALID_CHARACTER]}


async def test_the_character_refusal_holds_whatever_policy_the_app_sets(policy: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_hooks(), "password_policy", ())  # Bast(password_policy=[])
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("\x00")
    assert refused.value.details == {"password": [INVALID_CHARACTER]}


async def test_the_apps_rules_never_see_a_refused_password(policy: Callable[..., None]) -> None:
    seen: list[str] = []

    def spy(password: str, user: object | None) -> None:
        seen.append(password)

    policy(spy, MinimumLength(64))
    with pytest.raises(InvalidInput) as refused:
        await check_new_password("short\x00")
    assert refused.value.details == {"password": [INVALID_CHARACTER]}  # alone: not with the length rule's entry
    assert seen == []


async def test_the_character_refusal_never_holds_the_password(policy: Callable[..., None]) -> None:
    policy()
    secret = "my-secret\x00passphrase-42"
    with pytest.raises(InvalidInput) as refused:
        await check_new_password(secret)
    assert "my-secret" not in str(refused.value) + repr(refused.value.message) + repr(refused.value.details)


@pytest.mark.parametrize("char", ["\u200b", "\ue000", "\u00a0", " ", "\U0001f600", "\u0378"])
async def test_other_characters_are_left_to_the_policy(policy: Callable[..., None], char: str) -> None:
    """Zero-width, private-use, no-break space, emoji and unassigned code points are not refused."""
    policy()
    await check_new_password(f"a long passphrase{char}here")
