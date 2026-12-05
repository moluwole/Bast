from typing import Any

from bast import Actor, policy


def signed_in(actor: Actor, record: Any | None = None) -> bool:
    """A user or an API key."""
    return actor.type != "anonymous"


def is_manager(actor: Actor, record: Any | None = None) -> bool:
    """Owners and admins of the organization the call acts in."""
    return actor.has_role("owner") or actor.has_role("admin")


for name in ["memos.list", "memos.get", "memos.write"]:
    policy(name)(signed_in)

policy("memos.approve")(is_manager)
