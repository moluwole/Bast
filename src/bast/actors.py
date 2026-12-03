"""References to an actor that can be stored, and looking the actor up again from one.

A queued job stores who queued it as an `ActorRef` (type, id, organization), never the roles:
when the job runs, the actor is looked up again (`resolve_actor`), so a user deactivated or removed
from the organization, or an API key deleted, in between is refused rather than trusted.

Without a resolver installed (no `auth` feature) only system and anonymous actors exist: they come
back as they were. A `user` or `api_key` reference cannot be checked then (ConfigurationError).
A reference to an organization in an app without `organizations` is ConfigurationError, whatever
its type.

A reference carries no integrity of its own: nothing in it proves who stored it. Its integrity is
the job store's, and the job engine authenticates the envelopes it stores before it resolves a
reference from one. Build references only with `ref_of()`, from a live `Context`'s actor and
organization, never from input. In particular a `system` reference is trusted as stored: it comes
back as `system(id)`, which holds "*" (every role) in its organization, with no query and no check.
"""

from dataclasses import dataclass
from typing import Any, Final, get_args

from bast._context import ANONYMOUS, Actor, ActorType, system
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

ACTOR_TYPES: Final[frozenset[str]] = frozenset(get_args(ActorType))


@dataclass(frozen=True)
class ActorRef:
    """Who an actor is, without what they may do: the roles are looked up again on use."""

    type: ActorType
    id: str | None
    organization_id: int | None

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "id": self.id, "organization_id": self.organization_id}

    @classmethod
    def from_dict(cls, data: Any) -> "ActorRef":
        """The reference `to_dict` stored. This checks the shape only: anything that is not exactly
        such a reference (an unknown type, a key missing or extra, a value of the wrong type) is
        ValueError. It does not check where the data came from: a well-formed reference is
        believed, and a `system` one grants "*" (see the module docstring), so only decode data
        the job engine has authenticated as an envelope it stored itself."""
        if not isinstance(data, dict) or set(data) != {"type", "id", "organization_id"}:  # pyright: ignore[reportUnknownArgumentType]
            raise ValueError("an actor reference has exactly the keys type, id and organization_id")
        fields: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
        actor_type, actor_id, organization_id = fields["type"], fields["id"], fields["organization_id"]
        if not isinstance(actor_type, str) or actor_type not in ACTOR_TYPES:
            raise ValueError(f"unknown actor type {actor_type!r}")
        if actor_id is not None and not isinstance(actor_id, str):
            raise ValueError("an actor reference's id is a string or null")
        if organization_id is not None and (isinstance(organization_id, bool) or not isinstance(organization_id, int)):
            raise ValueError("an actor reference's organization_id is an integer or null")
        return cls(type=actor_type, id=actor_id, organization_id=organization_id)  # pyright: ignore[reportArgumentType]


def ref_of(actor: Actor, organization_id: int | None) -> ActorRef:
    """The reference to store for `actor` acting in `organization_id`."""
    return ActorRef(type=actor.type, id=actor.id, organization_id=organization_id)


def check_organizations_enabled(ref: ActorRef) -> None:
    """ConfigurationError if `ref` names an organization and the app has no `organizations`."""
    if ref.organization_id is not None and "organizations" not in get_hooks().features:
        raise ConfigurationError(
            f"organizations are not enabled in this app: a {ref.type} actor cannot act in organization "
            f"{ref.organization_id}"
        )


def builtin_actor(ref: ActorRef) -> Actor:
    """The actor a reference stands for when no account needs checking: a system or anonymous
    actor. Any other reference is ConfigurationError (it needs the `auth` feature to check), as is
    one naming an organization in an app without `organizations`."""
    check_organizations_enabled(ref)
    if ref.type == "system":
        if not ref.id:
            raise ConfigurationError("a system actor reference needs the system actor's name")
        return system(ref.id)
    if ref.type == "anonymous":
        return ANONYMOUS
    raise ConfigurationError(f"a {ref.type} actor cannot be checked without the 'auth' feature")


async def resolve_actor(ref: ActorRef) -> Actor:
    """The actor `ref` stands for now, looked up again by the installed resolver (`auth`, extended
    by `organizations`); without one, `builtin_actor`.

    Raises `Unauthenticated` (the account is gone or inactive, the key is gone), `PolicyDenied`
    (no longer a member of the organization, or the key belongs to another one) or
    ConfigurationError (the reference cannot be checked in this app)."""
    resolver = get_hooks().actors
    if resolver is None:
        return builtin_actor(ref)
    return await resolver.resolve(ref)
