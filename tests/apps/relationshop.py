"""A Bast app for the GraphQL door's relation policies (tests/test_graphql.py): relation targets
served through `get` only or `list` only (`tests.support.relation_models`), and their policies.

It declares no models of its own (ruling R7). Build it inside `fresh_process`: importing it there
registers the relation models, and the fixture forgets them afterwards.
"""

from typing import Any

from bast import policy
from bast._context import Actor
from tests.support.relation_models import Bin, Crate, Gear, Widget

__all__ = ["Bin", "Crate", "Gear", "Widget"]


def _member(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles)


def _owner(actor: Actor, record: Any | None) -> bool:
    return "owner" in actor.roles


def _not_secret(actor: Actor, record: Any | None) -> bool:
    return record is None or record.title != "secret"


policy("crates.list")(_member)
policy("crates.get")(_member)
policy("widgets.get")(_not_secret)
policy("gears.list")(_member)
policy("bins.list")(_owner)
