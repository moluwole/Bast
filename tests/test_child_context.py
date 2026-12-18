"""`child_context`: a context in another organization, as another actor, inside a running action's transaction
(design 17tnw2buww3, 2.4, the `accepted` hook). It shares the parent's session and every per-commit collection,
is the current context (and the session's owner) while it is open, and restores the parent even when it fails."""

from typing import Any

import pytest

from bast import run_action
from bast._context import Actor, child_context, context, current_context, system
from bast.actions import spec_for
from bast.auth.actions import Login
from bast.database import Database
from bast.database.session import SESSION_CONTEXT_KEY
from bast.errors import ConfigurationError, PolicyDenied
from tests.auth.test_auth_actions import _owner_org  # pyright: ignore[reportPrivateUsage]
from tests.support.shop_models import Customer

SYSTEM = system("test")


def _member(user_id: int) -> Actor:
    return Actor(type="user", id=str(user_id), roles=frozenset({"member"}))


async def test_writes_in_the_child_land_in_its_organization_and_commit_with_the_parent(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None) as parent:
        with pytest.raises(PolicyDenied):  # the parent itself has no organization
            await Customer(name="Outside", email="o@example.com").save()
    async with context(actor=SYSTEM, org=None) as parent:
        async with child_context(parent, actor=_member(owner_id), organization_id=org_id) as scoped:
            assert current_context() is scoped
            assert scoped.organization_id == org_id
            assert scoped.actor == _member(owner_id)
            assert scoped.session is parent.session
            assert parent.session.info[SESSION_CONTEXT_KEY] is scoped
            await Customer(name="Ada", email="ada@example.com").save()
        assert current_context() is parent
        assert parent.session.info[SESSION_CONTEXT_KEY] is parent
        assert parent.organization_id is None
        assert parent.wrote
    async with context(actor=SYSTEM, org=org_id):
        [customer] = await Customer.where().get()
        assert (customer.name, customer.organization_id) == ("Ada", org_id)


async def test_the_parent_is_restored_when_the_child_fails(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=None) as parent:
            try:
                async with child_context(parent, actor=_member(owner_id), organization_id=org_id):
                    await Customer(name="Ada", email="ada@example.com").save()
                    raise RuntimeError("hook failed")
            finally:
                assert current_context() is parent
                assert parent.session.info[SESSION_CONTEXT_KEY] is parent
            raise AssertionError("unreachable")
    async with context(actor=SYSTEM, org=org_id):
        assert await Customer.where().get() == []  # rolled back with the parent


async def test_events_and_cache_tags_are_the_parents_with_the_childs_organization(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None, defer_events=True) as parent:
        async with child_context(parent, actor=_member(owner_id), organization_id=org_id) as scoped:
            scoped.emit("child.happened", {"n": 1})
            await Customer(name="Ada", email="ada@example.com").save()
            # The collections the write listeners fill (they write to the session's owner, the child) are the parent's.
            assert scoped.invalidates is parent.invalidates
            assert scoped.search_changes is parent.search_changes
            assert scoped.published_changes is parent.published_changes
        assert ("child.happened", {"n": 1}) in parent.pending_events


async def test_no_action_runs_inside_a_child(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    payload: dict[str, Any] = {"email": "owner@example.com", "password": "x"}
    async with context(actor=SYSTEM, org=None) as parent:
        async with child_context(parent, actor=_member(owner_id), organization_id=org_id):
            with pytest.raises(ConfigurationError, match="inside a hook"):
                await run_action(spec_for(Login), payload, actor=_member(owner_id), organization_id=None, via="internal")
