"""Declaring subscriptions: `Meta.subscriptions` on models and `subscription(...)` for events."""

from collections.abc import Iterator

import pytest

from bast import Model
from bast.errors import ConfigurationError
from bast.models import registry as models_registry
from bast.settings import Settings
from bast.subscriptions import declared, declared_for, subscription


@pytest.fixture(autouse=True)
def model_snapshot() -> Iterator[None]:
    """Models declared here are forgotten afterwards (they expose operations nothing registers policies for)."""
    with models_registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def test_meta_subscriptions_true_means_all_three() -> None:
    class SubWidget(Model):
        name: str

        class Meta:
            expose = ["list", "get"]
            subscriptions = True

    assert SubWidget.__bast__.subscriptions == ("created", "updated", "deleted")


def test_meta_subscriptions_list_and_default() -> None:
    class SubGadget(Model):
        name: str

        class Meta:
            expose = ["list", "get"]
            subscriptions = ("deleted", "created")

    class SubPlain(Model):
        name: str

    class SubOff(Model):
        name: str

        class Meta:
            subscriptions = False

    assert SubGadget.__bast__.subscriptions == ("deleted", "created")
    assert SubPlain.__bast__.subscriptions == ()
    assert SubOff.__bast__.subscriptions == ()


def _declare_with(expose: list[str], subs: object) -> type[Model]:
    meta = type("Meta", (), {"expose": expose, "subscriptions": subs})
    return type(Model)("SubProbe", (Model,), {"__annotations__": {"name": str}, "Meta": meta})  # pyright: ignore[reportReturnType]


@pytest.mark.parametrize(
    ("expose", "missing"), [(["list"], "get"), (["get"], "list"), ([], "list")]
)
def test_meta_subscriptions_needs_list_and_get_named(expose: list[str], missing: str) -> None:
    with pytest.raises(ConfigurationError, match=missing):
        _declare_with(expose, True)


@pytest.mark.parametrize("raw", [["created", "bogus"], "created", 1, ["created", "created"], [1]])
def test_meta_subscriptions_refuses_unknown_event(raw: object) -> None:
    with pytest.raises(ConfigurationError, match="subscriptions"):
        _declare_with(["list", "get"], raw)


def test_subscription_needs_model_or_policy() -> None:
    with pytest.raises(ConfigurationError, match="model"):
        subscription("order.approved")


def test_subscription_default_field_name() -> None:
    subscription("order.approved", policy="orders.list")
    subscription("alerts-raised", policy="alerts.read")
    subscription("a:b", policy="alerts.read")
    assert declared_for("order.approved") is not None
    assert declared_for("order.approved").field == "orderApproved"  # pyright: ignore[reportOptionalMemberAccess]
    assert declared()["alerts-raised"].field == "alertsRaised"
    assert declared()["a:b"].field == "aB"
    assert declared_for("nope") is None


def test_subscription_explicit_field_and_validation() -> None:
    subscription("order.shipped", policy="orders.list", field="shipped")
    assert declared()["order.shipped"].field == "shipped"
    with pytest.raises(ConfigurationError, match="field"):
        subscription("order.bad", policy="p", field="not valid")
    with pytest.raises(ConfigurationError, match="event name"):
        subscription("Bad Name", policy="p")


def test_subscription_redeclared_identically_is_a_noop() -> None:
    subscription("x.y", policy="p")
    subscription("x.y", policy="p")
    assert len(declared()) == 1


def test_subscription_redeclared_differently_is_refused() -> None:
    subscription("x.y", policy="p")
    with pytest.raises(ConfigurationError, match="already declared"):
        subscription("x.y", policy="q")


def test_declared_returns_a_copy() -> None:
    subscription("x.y", policy="p")
    declared().clear()
    assert declared_for("x.y") is not None


def test_graphql_subscription_is_reexported() -> None:
    from bast import graphql, subscriptions

    assert graphql.subscription is subscriptions.subscription
    assert graphql.camel("customer_id") == "customerId"


def test_graphql_max_subscriptions_default_is_20(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().graphql_max_subscriptions == 20
    monkeypatch.setenv("GRAPHQL_MAX_SUBSCRIPTIONS", "3")
    assert Settings().graphql_max_subscriptions == 3
    with pytest.raises(ConfigurationError, match="GRAPHQL_MAX_SUBSCRIPTIONS"):
        Settings(graphql_max_subscriptions=0)
