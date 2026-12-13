"""Removing a member deletes their personal MCP tokens in that organization, and only those."""

from bast import Bast
from bast._context import context, system
from bast.mcp.tokens import McpToken, new_mcp_token
from bast.organizations import RemoveMember
from tests.auth.test_auth_actions import run, user_actor
from tests.mcp.test_token_actions import make_world, shop  # noqa: F401  # pyright: ignore[reportUnusedImport]

SYSTEM = system("test")


async def _token(user_id: int, org_id: int, name: str) -> str:
    _, prefix, secret_hash = new_mcp_token()
    async with context(actor=SYSTEM, org=None):
        await McpToken(
            user_id=user_id, organization_id=org_id, name=name, prefix=prefix, secret_hash=secret_hash
        ).save()
    return prefix


async def test_removal_deletes_their_mcp_tokens_in_that_organization_only(shop: Bast) -> None:  # noqa: F811
    world = await make_world()  # ada owns A and is a member of B; bo is a member of A
    ada_here = await _token(world.ada, world.org_a, "laptop")
    ada_there = await _token(world.ada, world.org_b, "laptop")
    bo_here = await _token(world.bo, world.org_a, "laptop")

    await run(RemoveMember, {"user_id": world.bo}, actor=user_actor(world.ada, "owner"), org=world.org_a)

    async with context(actor=SYSTEM, org=None):
        left = {t.prefix for t in await McpToken.query().get()}
    assert left == {ada_here, ada_there}
    assert bo_here not in left
