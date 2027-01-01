"""`set_ai_limit` over REST with a real client (Quinn L1): denied until the app registers `ai_limits.set`, it sets
the caller's own organization's limit only, and answers the limit as a string."""

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

import bast
from bast.testing import TestClient
from tests.ai.usage_app import build, tables


DEFAULT = Decimal(100)


@pytest.fixture
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> AsyncIterator[TestClient]:
    # every model priced (a positive limit needs it), AI_USAGE_LIMIT the default of every organization
    async with tables(build(tmp_path, monkeypatch, ai_usage_limit=DEFAULT)) as app, TestClient(app) as running:
        yield running


def _allow_owners() -> None:
    @bast.policy("ai_limits.set")
    def _owners(actor: bast.Actor, record: object) -> bool:  # pyright: ignore[reportUnusedFunction]
        return actor.type == "user" and actor.has_role("owner")


async def _limit_of(organization_id: int) -> Decimal | None:
    from bast import ai

    return await ai.runtime().usage.limit_for(organization_id)


async def test_denied_by_default_over_rest(client: TestClient) -> None:
    org = await client.orgs.create("Acme")
    owner = await client.users.create(org=org, role="owner")
    result = await client.as_user(owner, org).call("set_ai_limit", {"limit": "5"})
    assert (result.status, result.error) == (403, "forbidden")
    assert await _limit_of(org.id) == DEFAULT  # nothing was written


async def test_an_allowing_policy_sets_the_callers_organization_only(client: TestClient) -> None:
    _allow_owners()
    acme, bolt = await client.orgs.create("Acme"), await client.orgs.create("Bolt")
    owner = await client.users.create(org=acme, role="owner")
    result = await client.as_user(owner, acme).call("set_ai_limit", {"limit": "12.5"})
    assert result.status == 200
    assert result.raw is not None and result.raw.json() == {"limit": "12.5"}  # a string, normalized
    assert await _limit_of(acme.id) == Decimal("12.5")
    assert await _limit_of(bolt.id) == DEFAULT  # another organization keeps the default


async def test_a_member_of_another_organization_cannot_set_its_limit(client: TestClient) -> None:
    _allow_owners()
    acme, bolt = await client.orgs.create("Acme"), await client.orgs.create("Bolt")
    owner = await client.users.create(org=acme, role="owner")
    result = await client.as_user(owner).in_org(bolt).call("set_ai_limit", {"limit": "1"})
    assert result.status in (403, 404)
    assert await _limit_of(bolt.id) == DEFAULT


async def test_a_member_who_is_not_allowed_is_denied(client: TestClient) -> None:
    _allow_owners()
    acme = await client.orgs.create("Acme")
    member = await client.users.create(org=acme, role="member")
    result = await client.as_user(member, acme).call("set_ai_limit", {"limit": "1"})
    assert (result.status, result.error) == (403, "forbidden")


async def test_null_goes_back_to_the_default_and_zero_is_no_limit(client: TestClient) -> None:
    _allow_owners()
    acme = await client.orgs.create("Acme")
    caller = client.as_user(await client.users.create(org=acme, role="owner"), acme)
    zero = await caller.call("set_ai_limit", {"limit": "0"})
    assert zero.raw is not None and zero.raw.json() == {"limit": "0"}
    back = await caller.call("set_ai_limit", {"limit": None})
    assert back.raw is not None and back.raw.json() == {"limit": None}
