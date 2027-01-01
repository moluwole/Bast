"""The `RateLimit` value: rate parsing, validation and its derived timings."""

import pytest

from bast import Action, Context
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.rate_limits import RateLimit


def test_parses_rates():
    assert (RateLimit("10/minute").count, RateLimit("10/minute").period) == (10, 60.0)
    assert RateLimit("5/15minutes").period == 900.0
    assert RateLimit("1/day").period == 86400.0
    assert RateLimit("3/seconds").period == 1.0
    limit = RateLimit("10/minute")
    assert limit.interval == 6.0 and limit.burst_size == 10 and limit.tolerance == 54.0
    assert RateLimit("10/hour", burst=5).tolerance == 360.0 * 4


@pytest.mark.parametrize("rate", ["", "10", "0/minute", "10/fortnight", "-1/hour", "10/0minutes", "x/minute"])
def test_bad_rates_refused(rate: str):
    with pytest.raises(ConfigurationError, match="rate"):
        RateLimit(rate)


@pytest.mark.parametrize("by", ["", "everyone", "input:", ("ip", "ip"), ()])
def test_bad_by_refused(by: str | tuple[str, ...]):
    with pytest.raises(ConfigurationError):
        RateLimit("1/second", by=by)


def test_input_name_must_be_an_identifier():
    with pytest.raises(ConfigurationError, match="input:not-a-name"):
        RateLimit("1/second", by="input:not-a-name")


def test_by_tuple_and_input_field():
    assert RateLimit("1/second", by=("ip", "input:email")).parts == ("ip", "input:email")
    assert RateLimit("1/second").parts == ("caller",)


def test_bad_burst_and_doors_refused():
    with pytest.raises(ConfigurationError, match="burst"):
        RateLimit("1/second", burst=0)
    with pytest.raises(ConfigurationError, match="doors"):
        RateLimit("1/second", doors=())
    with pytest.raises(ConfigurationError, match="ws"):
        RateLimit("1/second", doors=("ws",))  # type: ignore[arg-type]


def test_action_declares_limits():
    class Limited(Action):
        """Limited."""

        policy = "p"
        rate_limits = (RateLimit("1/second"),)

        async def handle(self, ctx: Context) -> None: ...

    class Plain(Action):
        """Plain."""

        policy = "p"

        async def handle(self, ctx: Context) -> None: ...

    try:
        assert registry["limited"].rate_limits == (RateLimit("1/second"),)
        assert registry["plain"].rate_limits is None
    finally:
        registry.pop("limited", None)
        registry.pop("plain", None)


@pytest.mark.parametrize("value", ["1/second", [RateLimit("1/second")], (RateLimit("1/second"), "1/second")])
def test_action_rate_limits_must_be_a_tuple_of_rate_limits(value: object):
    with pytest.raises(ConfigurationError, match="rate_limits"):

        class Bad(Action):
            """Bad."""

            policy = "p"
            rate_limits = value  # type: ignore[assignment]

            async def handle(self, ctx: Context) -> None: ...

    assert "bad" not in registry


def test_bad_fail_refused():
    with pytest.raises(ConfigurationError, match="fail"):
        RateLimit("1/second", fail="maybe")  # type: ignore[arg-type]
    assert RateLimit("1/second", fail="closed").fail == "closed"


def test_bool_burst_refused():
    with pytest.raises(ConfigurationError, match="burst"):
        RateLimit("1/second", burst=True)


@pytest.mark.parametrize("by", [5, ["ip"], None])
def test_by_must_be_a_string_or_tuple(by: object):
    with pytest.raises(ConfigurationError, match="by"):
        RateLimit("1/second", by=by)  # type: ignore[arg-type]


@pytest.mark.parametrize("rate", ["9999999999/minute", "1/9999999999minutes", "1" * 400 + "/second"])
def test_huge_rate_numbers_refused(rate: str):
    with pytest.raises(ConfigurationError, match="rate"):
        RateLimit(rate)


def test_subclass_inherits_rate_limits():
    class Parent(Action):
        """Parent."""

        policy = "p"
        rate_limits = (RateLimit("2/second"),)

        async def handle(self, ctx: Context) -> None: ...

    class Child(Parent):
        """Child."""

        async def handle(self, ctx: Context) -> None: ...

    try:
        assert registry["child"].rate_limits == (RateLimit("2/second"),)
    finally:
        registry.pop("parent", None)
        registry.pop("child", None)


def test_refuse_defaults_to_raise():
    assert RateLimit("1/second").refuse == "raise"
    assert RateLimit("1/second", refuse="pass").refuse == "pass"


def test_bad_refuse_refused():
    with pytest.raises(ConfigurationError, match=r"refuse must be one of \('raise', 'pass'\)"):
        RateLimit("1/second", refuse="drop")  # type: ignore[arg-type]


def test_rate_limit_result_is_public():
    import bast
    from bast.rate_limits.limits import RateLimitResult

    assert bast.RateLimitResult is RateLimitResult
    assert "RateLimitResult" in bast.__all__


def test_scope_defaults_to_none():
    assert RateLimit("1/minute").scope is None


@pytest.mark.parametrize("scope", ["onboarding", "a", "A.b-c_9", "x" * 64])
def test_scope_accepted(scope: str):
    assert RateLimit("1/minute", scope=scope).scope == scope


@pytest.mark.parametrize("scope", ["", "x" * 65, "on boarding", "on:boarding", "ünïcode", "a/b", 5, ("a",)])
def test_bad_scope_refused(scope: object):
    with pytest.raises(ConfigurationError, match="RateLimit scope"):
        RateLimit("1/minute", scope=scope)  # pyright: ignore[reportArgumentType]
