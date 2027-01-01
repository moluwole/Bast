"""Declaring `Action.across_organizations` (17tnw2bvq8r): what a declaration refuses, and what an app refuses to start
on. What it does on every door is in tests/organizations/test_owned_records.py."""

from collections.abc import Iterator
from typing import Any

import pytest

from bast import Action, Bast, Context, Job, Model, Settings
from bast.actions import registry
from bast.auth.models import User
from bast.errors import ConfigurationError
from bast.organizations.models import Membership, Organization

WITH = ("database", "auth", "organizations", "jobs")
WITHOUT = ("database", "auth", "jobs")


@pytest.fixture
def owned(fresh_process: None) -> Iterator[type[Model]]:
    """A global model of the app's own, tied to an organization by a plain column, so it works without organizations."""

    class CoverPlan(Model):
        organization_id: int | None

        class Meta:
            global_model = True

    yield CoverPlan


def declare(*, base: type[Action] = Action, handle: dict[str, Any] | None = None, **attributes: Any) -> type[Action]:
    """An action (or a job) whose `handle` takes the parameters `handle` (name: annotation)."""
    parameters = handle if handle is not None else {}
    names = "".join(f", {name}{'=None' if type(None) in getattr(each, '__args__', ()) else ''}" for name, each in parameters.items())
    space: dict[str, Any] = {}
    exec(f"async def handle(self, ctx{names}): ...", space)  # noqa: S102
    space["handle"].__annotations__ = {"ctx": Context, **parameters, "return": None}
    body = {"__module__": __name__, "__doc__": "A test action.", "policy": "authenticated", "handle": space["handle"]}
    return type("CoverAction", (base,), {**body, **attributes})


def start(settings: Settings, features: tuple[str, ...] = WITH) -> Bast:
    configured = settings.model_copy(update={"database_url": "sqlite+aiosqlite://", "queue_driver": "memory"})
    return Bast(modules=[], features=features, settings=configured)


# --- the declaration ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "message"),
    [
        ("member", "must be a tuple of record parameter names, got 'member'"),
        (["member"], "must be a tuple"),
        ((1,), "must be a tuple"),
        (("person",), "CoverAction.handle has no record parameter 'person'"),
        (("member_id",), "CoverAction.handle has no record parameter 'member_id'"),
        (("note",), "CoverAction.handle has no record parameter 'note'"),
    ],
)
def test_a_bad_declaration_is_refused(fresh_process: None, declared: Any, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        declare(handle={"member": Membership, "note": str}, across_organizations=declared)


def test_a_subclass_does_not_inherit_the_opt_out(fresh_process: None) -> None:
    parent = declare(handle={"member": Membership}, across_organizations=("member",))
    type("CoverChild", (parent,), {"__module__": __name__, "__doc__": "A child."})
    assert registry["cover_action"].across_organizations == ("member",)
    assert registry["cover_child"].across_organizations == ()


# --- starting the app --------------------------------------------------------------------------------


@pytest.mark.parametrize("optional", [False, True])
def test_a_public_action_with_such_a_parameter_refuses_to_start(
    owned: type[Model], settings: Settings, optional: bool
) -> None:
    declare(policy="public", handle={"plan": owned | None if optional else owned})
    with pytest.raises(ConfigurationError) as refused:
        start(settings)
    message = str(refused.value)
    assert "CoverAction" in message and "'plan'" in message and "CoverPlan" in message
    assert 'across_organizations = ("plan",)' in message


def test_a_public_action_names_every_parameter_the_line_needs(owned: type[Model], settings: Settings) -> None:
    declare(policy="public", handle={"plan": owned, "member": Membership, "user": User}, across_organizations=("member",))
    with pytest.raises(ConfigurationError) as refused:
        start(settings)
    assert 'across_organizations = ("plan", "member")' in str(refused.value)


def test_a_public_action_that_opts_out_starts(owned: type[Model], settings: Settings) -> None:
    declare(policy="public", handle={"plan": owned}, across_organizations=("plan",))
    start(settings)


def test_a_public_subclass_of_one_that_opts_out_refuses_to_start(owned: type[Model], settings: Settings) -> None:
    parent = declare(policy="public", handle={"plan": owned}, across_organizations=("plan",))
    type("CoverChild", (parent,), {"__module__": __name__, "__doc__": "A child.", "path": "/cover-child"})
    with pytest.raises(ConfigurationError, match=r"Action CoverChild: .*across_organizations = \(\"plan\",\)"):
        start(settings)


def test_an_action_that_is_not_public_starts_without_opting_out(owned: type[Model], settings: Settings) -> None:
    declare(handle={"plan": owned})
    start(settings)


@pytest.mark.parametrize("model", [User, Organization])
def test_a_public_action_taking_a_model_of_no_organization_starts(
    fresh_process: None, settings: Settings, model: type[Model]
) -> None:
    declare(policy="public", handle={"target": model})
    start(settings)


def test_a_public_job_or_internal_action_starts(owned: type[Model], settings: Settings) -> None:
    """Each runs in the organization of the code that dispatches or calls it, so it needs no opt-out."""
    declare(policy="public", handle={"plan": owned}, internal=True, name="cover_internal")
    declare(base=Job, policy="public", handle={"plan": owned}, name="cover_job")
    start(settings)


@pytest.mark.parametrize("tenant", [False, True])
def test_opting_out_a_parameter_it_does_nothing_for_refuses_to_start(
    fresh_process: None, settings: Settings, tenant: bool
) -> None:
    class CoverNote(Model):
        title: str

        class Meta:
            global_model = not tenant

    declare(handle={"note": CoverNote}, across_organizations=("note",))
    with pytest.raises(ConfigurationError, match=r"CoverAction: across_organizations names 'note'.*CoverNote"):
        start(settings)


def test_without_organizations_nothing_is_refused(owned: type[Model], settings: Settings) -> None:
    declare(policy="public", handle={"plan": owned})
    declare(handle={"plan": owned}, across_organizations=("plan",), name="cover_across", path="/cover-across")
    start(settings, WITHOUT)
