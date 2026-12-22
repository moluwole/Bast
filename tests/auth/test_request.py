"""resolve_request: who the caller is and which organization they act in."""

from dataclasses import dataclass

import pytest

from bast.auth import (
    ApiKey,
    User,
    hash_password,
    issue_access_token,
    new_api_key,
    resolve_request,
)
from bast._context import ANONYMOUS, Actor, context, current_context, system
from bast.database import Database
from bast.errors import InvalidInput, MissingContextError, PolicyDenied, Unauthenticated
from bast.settings import Settings
from bast.organizations import Membership, Organization

SYSTEM = system("test")


@dataclass
class World:
    org_a: int
    org_b: int
    alice: int  # admin of org A only
    inactive: int
    key_a: str  # API key plaintext for org A, role "agent"
    key_a_id: int


async def make_world() -> World:
    async with context(actor=SYSTEM, org=None):
        org_a = Organization(name="A", slug="a")
        org_b = Organization(name="B", slug="b")
        await org_a.save()
        await org_b.save()
        alice = User(email="alice@example.com", password_hash=hash_password("pw"), name="Alice")
        inactive = User(email="gone@example.com", password_hash=hash_password("pw"), name="Gone", is_active=False)
        await alice.save()
        await inactive.save()
        await Membership(user_id=alice.id, organization_id=org_a.id, role="admin").save()
        await Membership(user_id=inactive.id, organization_id=org_a.id, role="admin").save()
        plain, prefix, secret_hash = new_api_key()
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org_a.id)
        await key.save()
        return World(org_a.id, org_b.id, alice.id, inactive.id, plain, key.id)


@pytest.fixture
async def world(database: Database) -> World:
    return await make_world()


def bearer(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_access_token(user_id)}"}


# --- the brief's cases -------------------------------------------------------------------------


async def test_bearer_with_member_org_gets_role(world: World, settings: Settings) -> None:
    actor, org = await resolve_request({**bearer(world.alice), "X-Organization": str(world.org_a)}, settings)
    assert actor == Actor(type="user", id=str(world.alice), roles=frozenset({"admin"}))
    assert org == world.org_a


async def test_org_header_without_membership_forbidden(world: World, settings: Settings) -> None:
    with pytest.raises(PolicyDenied):
        await resolve_request({**bearer(world.alice), "X-Organization": str(world.org_b)}, settings)


async def test_api_key_resolves_to_its_org(world: World, settings: Settings) -> None:
    actor, org = await resolve_request({"X-API-Key": world.key_a}, settings)
    assert actor == Actor(type="api_key", id=str(world.key_a_id), roles=frozenset({"agent"}))
    assert org == world.org_a


async def test_api_key_with_other_org_header_forbidden(world: World, settings: Settings) -> None:
    with pytest.raises(PolicyDenied):
        await resolve_request({"X-API-Key": world.key_a, "X-Organization": str(world.org_b)}, settings)


async def test_no_credentials_is_anonymous(world: World, settings: Settings) -> None:
    assert await resolve_request({}, settings) == (ANONYMOUS, None)


# --- users -------------------------------------------------------------------------------------


async def test_bearer_without_org_has_no_roles(world: World, settings: Settings) -> None:
    actor, org = await resolve_request(bearer(world.alice), settings)
    assert actor == Actor(type="user", id=str(world.alice), roles=frozenset())
    assert org is None


async def test_org_header_for_missing_org_forbidden(world: World, settings: Settings) -> None:
    with pytest.raises(PolicyDenied):
        await resolve_request({**bearer(world.alice), "X-Organization": "999999"}, settings)


async def test_headers_are_case_insensitive(world: World, settings: Settings) -> None:
    token = issue_access_token(world.alice)
    actor, org = await resolve_request(
        {"authorization": f"bearer {token}", "x-organization": str(world.org_a)}, settings
    )
    assert actor.roles == frozenset({"admin"})
    assert org == world.org_a


async def test_configured_org_header_name(world: World, settings: Settings) -> None:
    custom = settings.model_copy(update={"organization_header": "X-Tenant"})
    _, org = await resolve_request({**bearer(world.alice), "X-Tenant": str(world.org_a)}, custom)
    assert org == world.org_a
    _, org = await resolve_request({**bearer(world.alice), "X-Organization": str(world.org_a)}, custom)
    assert org is None  # the default header name means nothing once another is configured


async def test_inactive_user_unauthenticated(world: World, settings: Settings) -> None:
    with pytest.raises(Unauthenticated):
        await resolve_request(bearer(world.inactive), settings)


async def test_deleted_user_unauthenticated(world: World, settings: Settings) -> None:
    async with context(actor=SYSTEM, org=None):
        bob = User(email="bob@example.com", password_hash=hash_password("pw"), name="Bob")
        await bob.save()
        bob_id = bob.id
    headers = bearer(bob_id)
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(bob_id)
        await user.delete()
    with pytest.raises(Unauthenticated):
        await resolve_request(headers, settings)


async def test_inactive_member_with_org_header_unauthenticated(world: World, settings: Settings) -> None:
    """The inactive user is still a member of org A: the account check wins over the membership."""
    with pytest.raises(Unauthenticated):
        await resolve_request({**bearer(world.inactive), "X-Organization": str(world.org_a)}, settings)


@pytest.mark.parametrize("value", ["", "abc", "1.5"])
async def test_inactive_user_with_malformed_org_header_unauthenticated(
    world: World, settings: Settings, value: str
) -> None:
    """Review Focus 1: the account is checked before the header (401, not 422)."""
    with pytest.raises(Unauthenticated):
        await resolve_request({**bearer(world.inactive), "X-Organization": value}, settings)


async def test_inactive_user_with_duplicated_org_header_unauthenticated(world: World, settings: Settings) -> None:
    org = str(world.org_a)
    pairs = [*bearer(world.inactive).items(), ("X-Organization", org), ("x-organization", org)]
    with pytest.raises(Unauthenticated):
        await resolve_request(pairs, settings)


async def test_deleted_user_with_org_header_unauthenticated(world: World, settings: Settings) -> None:
    """Review Focus 5: a token for a user that no longer exists is Unauthenticated, not CallerDenied."""
    async with context(actor=SYSTEM, org=None):
        bob = User(email="bob@example.com", password_hash=hash_password("pw"), name="Bob")
        await bob.save()
        bob_id = bob.id
    headers = {**bearer(bob_id), "X-Organization": str(world.org_a)}
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(bob_id)).delete()
    with pytest.raises(Unauthenticated):
        await resolve_request(headers, settings)


async def test_expired_bearer_unauthenticated(world: World, settings: Settings) -> None:
    token = issue_access_token(world.alice, ttl=-1)
    with pytest.raises(Unauthenticated):
        await resolve_request({"Authorization": f"Bearer {token}"}, settings)


@pytest.mark.parametrize(
    "value", ["", "Bearer", "Bearer ", "Basic abc", "Token abc", "Bearer a b", "Bearer  abc", "bearerabc"]
)
async def test_malformed_authorization_unauthenticated(world: World, settings: Settings, value: str) -> None:
    with pytest.raises(Unauthenticated):
        await resolve_request({"Authorization": value}, settings)


# --- API keys ----------------------------------------------------------------------------------


async def test_api_key_with_matching_org_header(world: World, settings: Settings) -> None:
    _, org = await resolve_request({"X-API-Key": world.key_a, "X-Organization": str(world.org_a)}, settings)
    assert org == world.org_a


async def test_api_key_wrong_secret_unauthenticated(world: World, settings: Settings) -> None:
    prefix = world.key_a.split("_")[1]
    forged = f"bast_{prefix}_{'A' * 32}"
    with pytest.raises(Unauthenticated):
        await resolve_request({"X-API-Key": forged}, settings)


async def test_api_key_unknown_prefix_unauthenticated(world: World, settings: Settings) -> None:
    unknown, _, _ = new_api_key()
    with pytest.raises(Unauthenticated):
        await resolve_request({"X-API-Key": unknown}, settings)


@pytest.mark.parametrize("value", ["", "garbage", "bast_short_x"])
async def test_api_key_malformed_unauthenticated(world: World, settings: Settings, value: str) -> None:
    with pytest.raises(Unauthenticated):
        await resolve_request({"X-API-Key": value}, settings)


# --- ambiguity and bad input -------------------------------------------------------------------


async def test_both_credentials_invalid(world: World, settings: Settings) -> None:
    with pytest.raises(InvalidInput):
        await resolve_request({**bearer(world.alice), "X-API-Key": world.key_a}, settings)


@pytest.mark.parametrize("value", ["", "abc", "1.5", "-1", " 1", "+1", "١", "9" * 30])
async def test_non_integer_org_header_invalid(world: World, settings: Settings, value: str) -> None:
    with pytest.raises(InvalidInput):
        await resolve_request({**bearer(world.alice), "X-Organization": value}, settings)


async def test_anonymous_with_org_header_unauthenticated(world: World, settings: Settings) -> None:
    with pytest.raises(Unauthenticated):
        await resolve_request({"X-Organization": str(world.org_a)}, settings)


async def test_resolve_leaves_no_context_behind(world: World, settings: Settings) -> None:
    await resolve_request(bearer(world.alice), settings)
    with pytest.raises(MissingContextError):
        current_context()


@pytest.mark.parametrize("name", ["Authorization", "X-API-Key", "X-Organization"])
async def test_duplicate_header_pairs_invalid(world: World, settings: Settings, name: str) -> None:
    values = {
        "Authorization": f"Bearer {issue_access_token(world.alice)}",
        "X-API-Key": world.key_a,
        "X-Organization": str(world.org_a),
    }
    pairs = [(name, values[name]), (name.lower(), values[name])]
    with pytest.raises(InvalidInput) as refused:
        await resolve_request(pairs, settings)
    assert refused.value.details == {name.lower(): [{"code": "duplicate_header", "message": "Duplicate header"}]}  # as the repeat was sent


async def test_duplicate_org_headers_with_different_values_invalid(world: World, settings: Settings) -> None:
    pairs = [
        ("Authorization", f"Bearer {issue_access_token(world.alice)}"),
        ("X-Organization", str(world.org_a)),
        ("X-Organization", str(world.org_b)),
    ]
    with pytest.raises(InvalidInput):
        await resolve_request(pairs, settings)


async def test_case_variant_keys_in_a_mapping_invalid(world: World, settings: Settings) -> None:
    headers = {**bearer(world.alice), "X-Organization": str(world.org_a), "x-organization": str(world.org_b)}
    with pytest.raises(InvalidInput):
        await resolve_request(headers, settings)


async def test_multi_valued_mapping_duplicates_invalid(world: World, settings: Settings) -> None:
    """A Mapping whose items() yields duplicates (like Starlette's Headers) is checked through items()."""

    class MultiHeaders(dict[str, str]):
        def __init__(self, raw: list[tuple[str, str]]) -> None:
            super().__init__(raw)
            self._raw = raw

        def items(self):  # type: ignore[override]
            return list(self._raw)

    raw = [*bearer(world.alice).items(), ("x-organization", str(world.org_a)), ("x-organization", str(world.org_b))]
    with pytest.raises(InvalidInput):
        await resolve_request(MultiHeaders(raw), settings)


async def test_pairs_resolve_like_a_mapping(world: World, settings: Settings) -> None:
    pairs = [*bearer(world.alice).items(), ("X-Organization", str(world.org_a)), ("Accept", "a"), ("Accept", "b")]
    actor, org = await resolve_request(pairs, settings)
    assert actor.roles == frozenset({"admin"})
    assert org == world.org_a


# --- models ------------------------------------------------------------------------------------


async def test_membership_unique_per_user_and_org(world: World) -> None:
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=world.alice, organization_id=world.org_a, role="viewer").save()


async def test_user_email_unique(world: World) -> None:
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await User(email="alice@example.com", password_hash="x", name="Again").save()


def test_membership_unique_constraint_is_named() -> None:
    names = {c.name for c in Membership.__table__.constraints if c.name}
    assert "uq_memberships_user_id_organization_id" in names
