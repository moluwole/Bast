"""The organization step's membership query with public ids: built once, the header's public id bound to it per
request, and rebuilt whenever the models are configured with or without public ids."""

from pathlib import Path

from starlette.datastructures import Headers

from bast.actions import registry as action_registry
from bast.doors import resolve_caller
from bast.models import registry
from bast.organizations import request as organization_request
from tests.conftest import ALL_FEATURES
from tests.support.membership_statements import caller_executions, sqlite_plan
from tests.support.public_ids import make_member, public_shop

LIVE_ORGANIZATION = "AND organizations.is_deleted = false LEFT OUTER JOIN memberships ON memberships.user_id = users.id"


async def test_the_public_id_is_bound_to_one_statement(tmp_path: Path) -> None:
    async with public_shop(tmp_path) as app:
        ada, bob = await make_member("ada@x.io"), await make_member("bob@x.io", role="viewer")
        with caller_executions(app.database.engine) as executed:
            callers = [
                await resolve_caller(action_registry["list_orders"], Headers(member.headers), app.settings)
                for member in (ada, bob)
            ]
    assert [(caller.actor.roles, caller.organization_id) for caller in callers] == [
        (frozenset({"owner"}), ada.org.id),
        (frozenset({"viewer"}), bob.org.id),
    ]
    assert len(executed) == 2
    (first, first_values), (second, second_values) = executed
    assert first is second
    assert [str(values["organization"]) for values in (first_values, second_values)] == [ada.org_uid, bob.org_uid]


async def test_the_statement_follows_each_configuration(tmp_path: Path) -> None:
    """Configured with public ids, a header's claim is matched by the organization's public id (a primary key
    still by the key); configured without them again, by the primary key: never a statement of another
    configuration."""
    registry.configure(features=frozenset(ALL_FEATURES))
    plain = organization_request._statement("account", by_key=False)  # pyright: ignore[reportPrivateUsage]
    assert organization_request._statement("account", by_key=False) is plain  # pyright: ignore[reportPrivateUsage]
    assert ".uid" not in str(plain)
    async with public_shop(tmp_path):
        public = organization_request._statement("account", by_key=False)  # pyright: ignore[reportPrivateUsage]
        by_key = organization_request._statement("account", by_key=True)  # pyright: ignore[reportPrivateUsage]
        assert public is not plain
        assert "organizations.uid = :organization" in str(public)
        # Matched on the organization row the statement joins (it must be live): no subquery on organizations.
        assert LIVE_ORGANIZATION in str(public) and "SELECT organizations.id" not in str(public)
        assert ".uid" not in str(by_key)
        assert LIVE_ORGANIZATION in str(by_key)
        # Every step a key probe on SQLite: the claimed organization by its public id, then one membership.
        plan = sqlite_plan(public, user_id=1, organization="org_x")
        assert not any("MATERIALIZE" in step or step.startswith("SCAN") for step in plan), plan
        assert any(step.startswith("SEARCH memberships USING") and "user_id=?" in step for step in plan), plan
    again = organization_request._statement("account", by_key=False)  # pyright: ignore[reportPrivateUsage]
    assert again is not public
    assert ".uid" not in str(again)
