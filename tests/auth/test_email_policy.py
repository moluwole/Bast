"""The installed address policy: `Bast(email_policy=[...])`, `DefaultAddress` (Bast's default rule) and
`check_new_email`, the check an app's own action runs on a new address."""

from collections.abc import Callable

import pytest

from bast import Bast
from bast.auth import DefaultAddress, check_new_email
from bast.errors import ConfigurationError, InvalidInput
from bast.hooks import get_hooks
from bast.settings import Settings

FEATURES = ("database", "auth")
NOT_AN_EMAIL = "Must be an email address"


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Install `rules` as the policy (what `Bast(email_policy=rules)` does), without building an app."""

    def install(*rules: object) -> None:
        monkeypatch.setattr(get_hooks(), "email_policy", tuple(rules))

    return install


def only_example_com(address: str) -> str | None:
    return None if address.endswith("@example.com") else "Must be an example.com address"


def test_a_policy_needs_the_auth_feature(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="email_policy needs the 'auth' feature"):
        Bast(features=("database",), settings=settings, email_policy=[DefaultAddress()])


def test_every_rule_must_be_callable(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"email_policy\[1\] is not callable"):
        Bast(features=FEATURES, settings=settings, email_policy=[DefaultAddress(), "example.com"])  # type: ignore[list-item]


def test_a_rule_given_as_a_class_is_refused_at_start_up(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"email_policy\[0\] is a class: pass an instance, such as DefaultAddress\(\)"):
        Bast(features=FEATURES, settings=settings, email_policy=[DefaultAddress])  # type: ignore[list-item]


def test_the_app_installs_its_policy(settings: Settings, fresh_process: None) -> None:
    rules = [DefaultAddress(), only_example_com]
    Bast(features=FEATURES, settings=settings, email_policy=rules)
    assert get_hooks().email_policy == tuple(rules)


def test_without_a_policy_the_hooks_hold_none(settings: Settings, fresh_process: None) -> None:
    Bast(features=FEATURES, settings=settings)
    assert get_hooks().email_policy is None


def test_the_default_rule_refuses_a_single_label_domain() -> None:
    assert DefaultAddress()("a@intranet") == NOT_AN_EMAIL
    assert DefaultAddress()("a@example.com") is None


async def test_check_new_email_trims_and_lower_cases_under_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_hooks(), "email_policy", None)
    assert await check_new_email("  Ada@Example.COM ") == "ada@example.com"
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("a@intranet")
    assert refused.value.details == {"email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]}


async def test_an_empty_policy_leaves_only_the_mail_check(policy: Callable[..., None]) -> None:
    policy()
    assert await check_new_email("A@Intranet") == "a@intranet"
    for unmailable in ('"ab"@example.com', "a@[127.0.0.1]", "Ada <a@example.com>"):
        with pytest.raises(InvalidInput) as refused:
            await check_new_email(unmailable)
        assert refused.value.details == {"email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]}


async def test_rules_get_the_trimmed_lower_cased_address(policy: Callable[..., None]) -> None:
    seen: list[str] = []

    def record(address: str) -> None:
        seen.append(address)

    policy(record)
    await check_new_email(" Ada@Example.COM ")
    assert seen == ["ada@example.com"]


async def test_the_first_refusal_is_the_answer_and_names_the_field(policy: Callable[..., None]) -> None:
    called: list[str] = []

    def later(address: str) -> str:
        called.append(address)
        return "Never seen"

    policy(DefaultAddress(), only_example_com, later)
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("a@other.com", field="new_email")
    assert refused.value.details == {"new_email": [{"code": "invalid", "message": "Must be an example.com address"}]}
    assert called == []


async def test_an_async_rule_is_awaited(policy: Callable[..., None]) -> None:
    async def not_disposable(address: str) -> str | None:
        return "Must not be a disposable address" if address.endswith("@mailinator.com") else None

    policy(not_disposable)
    assert await check_new_email("a@intranet") == "a@intranet"
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("a@mailinator.com")
    assert refused.value.details == {"email": [{"code": "invalid", "message": "Must not be a disposable address"}]}


async def test_the_mail_check_runs_after_the_rules(policy: Callable[..., None]) -> None:
    def refuse_all(address: str) -> str:
        return "Refused by the app"

    policy(refuse_all)
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("Ada <a@example.com>")
    assert refused.value.details == {"email": [{"code": "invalid", "message": "Refused by the app"}]}


@pytest.mark.parametrize("returned", [0, "", b"no", ["no"]])
async def test_a_rule_returning_anything_but_a_message_or_none_is_a_bug(
    policy: Callable[..., None], returned: object
) -> None:
    policy(lambda address: returned)
    with pytest.raises(TypeError, match="return a message or None"):
        await check_new_email("a@example.com")


async def test_check_new_email_refuses_a_value_that_is_not_text() -> None:
    with pytest.raises(TypeError, match="Expected text, got int"):
        await check_new_email(5)  # type: ignore[arg-type]


def test_a_sync_rule_returning_an_awaitable_is_a_bug(policy: Callable[..., None]) -> None:
    from bast.auth.email_policy import sync_refusal

    async def lookup(address: str) -> str | None:
        return None

    policy(lambda address: lookup(address))  # a plain lambda handing back a coroutine: never awaited, so refused
    with pytest.raises(TypeError, match="returned an awaitable: make it async def"):
        sync_refusal("a@example.com")


def test_a_sync_rule_is_answered_in_the_type_and_skips_async_rules(policy: Callable[..., None]) -> None:
    from bast.auth.email_policy import sync_refusal

    async def never(address: str) -> str:
        raise AssertionError("an async rule runs in the action")

    policy(never, only_example_com)
    assert sync_refusal("a@other.com") == "Must be an example.com address"
    assert sync_refusal("a@example.com") is None


async def test_check_new_email_caps_the_address_at_320_characters_whatever_the_policy(policy: Callable[..., None]) -> None:
    policy()
    longest = "a" * 64 + "@" + ".".join(["b" * 63] * 4)[:255]
    assert len(longest) == 320
    assert await check_new_email(longest) == longest
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("a" + longest)
    assert refused.value.details == {"email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]}


@pytest.mark.parametrize("error", [ValueError("nope a@example.com"), AssertionError("nope"), UnicodeEncodeError("ascii", "é", 0, 1, "no")])
def test_a_sync_rule_that_raises_is_a_bug_never_a_field_error(policy: Callable[..., None], error: Exception) -> None:
    """Pydantic would answer a ValueError or AssertionError raised in the `Email` type as the field's detail: the
    rule's own text, never meant for the client. A rule that raises is a bug in the app, so it must stay one."""
    from bast.auth.email_policy import sync_refusal

    def broken(address: str) -> str | None:
        raise error

    policy(broken)
    with pytest.raises(RuntimeError, match=r"email rule .* raised " + type(error).__name__) as raised:
        sync_refusal("a@example.com")
    assert "a@example.com" not in str(raised.value)
    assert not isinstance(raised.value, (ValueError, AssertionError))


def test_a_partial_of_an_async_rule_is_async(policy: Callable[..., None]) -> None:
    from functools import partial

    from bast.auth.email_policy import is_async_rule, sync_refusal

    class Lookup:
        async def __call__(self, address: str, *, suffix: str) -> str | None:
            raise AssertionError("an async rule runs in the action")

    async def lookup(address: str, *, suffix: str) -> str | None:
        return None

    assert is_async_rule(partial(Lookup(), suffix="x"))
    assert is_async_rule(partial(partial(lookup, suffix="x")))
    policy(partial(Lookup(), suffix="x"))
    assert sync_refusal("a@example.com") is None


async def test_check_new_email_refuses_a_sync_rule_returning_an_awaitable(policy: Callable[..., None]) -> None:
    async def lookup(address: str) -> str | None:
        return None

    def hands_back(address: str) -> object:
        return lookup(address)

    policy(hands_back)
    with pytest.raises(TypeError, match="returned an awaitable: make it async def"):
        await check_new_email("a@example.com")


async def test_check_new_email_never_hands_an_async_rule_an_unmailable_address(policy: Callable[..., None]) -> None:
    """As in the built-in actions: sync rules, the mail check, then the async rules."""
    seen: list[str] = []

    async def lookup(address: str) -> str | None:
        seen.append(address)
        return None

    policy(lookup)
    with pytest.raises(InvalidInput) as refused:
        await check_new_email("Name <a@b.co>")
    assert refused.value.details == {"email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]}
    assert seen == []
