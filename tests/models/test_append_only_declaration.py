"""What an append-only model (`bast.AppendOnly`, 17tnw2bwru7) may declare: whatever would change or delete a saved row
is refused when the class is defined, naming the fix."""

from collections.abc import Iterator

import pytest

import bast
from bast import AppendOnly, ChangeLogged, Model, SoftDelete, Trigger, field
from bast.auth import CreatedBy, UserStamps
from bast.errors import ConfigurationError
from bast.models import registry


@pytest.fixture(autouse=True)
def snapshot() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def test_exported() -> None:
    assert "AppendOnly" in bast.__all__
    assert bast.models.AppendOnly is AppendOnly


def test_the_change_logs_own_rule_is_not_on_the_public_class() -> None:
    from bast.change_log import ChangeEntry

    assert not hasattr(AppendOnly, "_bast_written_by_bast")
    assert issubclass(ChangeEntry, AppendOnly)


def test_the_triggers_are_added_before_the_models_own() -> None:
    class AoEntry(AppendOnly):
        n: int

        class Meta:
            triggers = [Trigger("ao_own", create="SELECT 1", drop="SELECT 1")]

    assert [trigger.name for trigger in AoEntry.__bast__.triggers] == [
        "ao_entries_bast_no_update",
        "ao_entries_bast_no_delete",
        "ao_own",
    ]


def test_a_trigger_of_ones_own_cannot_take_basts_name() -> None:
    with pytest.raises(ConfigurationError, match="AodTaken.Meta.triggers.*aod_takens_bast_no_update.*another name"):

        class AodTaken(AppendOnly):  # pyright: ignore[reportUnusedClass]
            memo: str

            class Meta:
                triggers = [Trigger("aod_takens_bast_no_update", create="SELECT 1", drop="SELECT 1")]


def test_a_model_that_is_not_append_only_gets_none() -> None:
    class AoPlain(Model):
        n: int

    assert AoPlain.__bast__.triggers == ()


def test_soft_delete_is_refused_in_either_order() -> None:
    with pytest.raises(ConfigurationError, match="AoFirst is append-only: it cannot also be SoftDelete"):

        class AoFirst(AppendOnly, SoftDelete):  # pyright: ignore[reportUnusedClass]
            n: int

    with pytest.raises(ConfigurationError, match="AoSecond is append-only: it cannot also be SoftDelete"):

        class AoSecond(SoftDelete, AppendOnly):  # pyright: ignore[reportUnusedClass]
            n: int

    assert "AoFirst" not in registry.models and "AoSecond" not in registry.models


@pytest.mark.parametrize("action", ["set_null", "cascade"])
def test_an_on_delete_that_writes_the_row_is_refused(action: str) -> None:
    class AoAccount(Model):
        name: str

    with pytest.raises(ConfigurationError, match=f"AoLine.account: on_delete='{action}' would .*on_delete='restrict'"):

        class AoLine(AppendOnly):  # pyright: ignore[reportUnusedClass]
            account: AoAccount | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

    assert "AoLine" not in registry.models


def test_restrict_and_none_are_accepted() -> None:
    class AoAccount(Model):
        name: str

    class AoLine(AppendOnly):
        account: AoAccount = field(on_delete="restrict")
        other: AoAccount | None

    relations = AoLine.__bast__.declared_relations
    assert (relations["account"].on_delete, relations["other"].on_delete) == ("restrict", None)


@pytest.mark.parametrize("stamps", [CreatedBy, UserStamps])
def test_a_stamps_key_becomes_restrict(stamps: type[Model]) -> None:
    class AoStamped(stamps, AppendOnly):
        n: int

    class AoPlainStamped(stamps):
        n: int

    assert {r.on_delete for r in AoStamped.__bast__.declared_relations.values()} == {"restrict"}
    assert {r.on_delete for r in AoPlainStamped.__bast__.declared_relations.values()} == {"set_null"}


@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("option", ["expose", "tools"])
def test_a_generated_update_or_delete_is_refused(operation: str, option: str) -> None:
    options = {"expose": ["list", operation]} | ({"tools": [operation]} if option == "tools" else {})
    with pytest.raises(ConfigurationError, match=f"AoOpen.Meta.expose: AoOpen is append-only.*remove '{operation}'"):
        type("AoOpen", (AppendOnly,), {"__annotations__": {"n": int}, "Meta": type("Meta", (), options)})


def test_an_inherited_expose_is_checked_too() -> None:
    class AoBase(Model, abstract=True):
        class Meta:
            expose = ["list", "get", "create", "update"]

    with pytest.raises(ConfigurationError, match="AoChild.Meta.expose: AoChild is append-only.*remove 'update'"):

        class AoChild(AoBase, AppendOnly):  # pyright: ignore[reportUnusedClass]
            n: int


def test_list_get_and_create_are_exposed() -> None:
    class AoOpen(AppendOnly):
        n: int

        class Meta:
            expose = ["list", "get", "create"]

    assert AoOpen.__bast__.expose == ("list", "get", "create")


def test_every_subscription_is_created_only() -> None:
    class AoFeed(AppendOnly):
        n: int

        class Meta:
            expose = ["list", "get"]
            subscriptions = True

    assert AoFeed.__bast__.subscriptions == ("created",)


@pytest.mark.parametrize("event", ["updated", "deleted"])
def test_a_subscription_that_never_fires_is_refused(event: str) -> None:
    class Options:
        expose = ["list", "get"]
        subscriptions = ["created", event]

    with pytest.raises(ConfigurationError, match=f"AoFeed.Meta.subscriptions: AoFeed is append-only.*remove '{event}'"):
        type("AoFeed", (AppendOnly,), {"__annotations__": {"n": int}, "Meta": Options})


def test_an_abstract_base_passes_it_on() -> None:
    class AoBase(AppendOnly, abstract=True):
        n: int

    class AoChild(AoBase):
        label: str

    assert [trigger.name for trigger in AoChild.__bast__.triggers] == [
        "ao_childs_bast_no_update",
        "ao_childs_bast_no_delete",
    ]


def test_an_abstract_base_is_checked_itself() -> None:
    class AoAccount(Model):
        name: str

    with pytest.raises(ConfigurationError, match="AoBase.account: on_delete='cascade'"):

        class AoBase(AppendOnly, abstract=True):  # pyright: ignore[reportUnusedClass]
            account: AoAccount = field(on_delete="cascade")


def test_change_logged_is_accepted() -> None:
    class AoLogged(ChangeLogged, AppendOnly):
        n: int

    assert AoLogged.__bast__.triggers
