"""Who a `TestClient` view calls as (`Acting`), what that sends through each door, and the seed helpers
(`client.users`, `client.orgs`, `client.api_keys`).

A user sends `Authorization: Bearer <access token>`, an API key `X-API-Key: <secret>`, both with the
organization header when the view is in an organization. Internal calls run as the caller the doors
would resolve from those same headers (`bast.doors.resolve_caller`): the same actor id, the same roles,
the same organization, so a policy comparing the actor with a row's owner sees no difference between
the doors. A system actor has no credentials: it runs internal calls only.

The auth and organization models are imported where they are used, so `import bast.testing` (and
an app without `auth`) loads none of them.
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Literal
from uuid import uuid4

from starlette.datastructures import Headers

from bast._context import context, system
from bast.actions import ActionSpec
from bast.doors import API_KEY_HEADER, resolve_caller
from bast.errors import ConfigurationError
from bast.hooks import Caller

if TYPE_CHECKING:
    from bast.app import Bast
    from bast.auth.models import ApiKey, User
    from bast.organizations.models import Organization

SEED_ACTOR: Final = system("seed")
"""Who the seed helpers write as."""

SYSTEM_ONLY_INTERNAL: Final = "A system actor can only call via='internal'"

Kind = Literal["client", "system", "anonymous", "user", "api_key", "headers"]


@dataclass(frozen=True)
class TestApiKey:
    """An API key made by `client.api_keys.create`: its row (`model`, holding only the secret's
    hash) and the plain `secret`, which is what `as_api_key` sends. The secret is left out of its
    repr (and so of `Acting`'s), which pytest prints in failures and CI keeps in its logs."""

    __test__ = False  # not a pytest test class

    model: "ApiKey"
    secret: str = field(repr=False)


@dataclass(frozen=True)
class Acting:
    """Who a view calls as, and in which organization.

    - "client": the client itself: anonymous over HTTP, the system actor "test" inside.
    - "system": the system actor `name`, inside only.
    - "anonymous", "user" (`user`), "api_key" (`key`): what the doors resolve from their headers.
    - "headers" (`headers`): exactly those headers, as given (a forged credential, say).

    `org`: the organization id the view acts in; None with `org_given` is none at all, and a user
    without `org_given` acts in their only membership (looked up at each call).
    """

    kind: Kind = "client"
    name: str = "test"
    user: "User | None" = None
    key: TestApiKey | None = None
    org: int | None = None
    org_given: bool = False
    headers: tuple[tuple[str, str], ...] = ()

    def in_org(self, org: int) -> "Acting":
        return replace(self, org=org, org_given=True)


CLIENT: Final = Acting()


def org_id(app: "Bast", org: "Organization | int") -> int:
    """The id of `org` (an `Organization` or its id); ConfigurationError when `app` has no organizations."""
    require_feature(app, "organizations", "acting in an organization")
    return org if isinstance(org, int) else _saved_id(org)


def require_feature(app: "Bast", feature: str, what: str) -> None:
    if feature not in app.features:
        raise ConfigurationError(f"{what} needs the {feature!r} feature, which this app does not have")


# --- what each door sends ---------------------------------------------------------------------------


async def caller_headers(app: "Bast", acting: Acting) -> dict[str, str]:
    """The headers `acting` sends on every HTTP request: its credentials and its organization."""
    headers: dict[str, str] = {}
    if acting.kind == "headers":
        return dict(acting.headers)
    if acting.user is not None:
        from bast.auth.tokens import access_subject, issue_access_token

        _saved_id(acting.user)  # an unsaved user is refused before a token is built for them
        token = issue_access_token(access_subject(acting.user), generation=acting.user.session_generation or 0)
        headers["Authorization"] = f"Bearer {token}"
    elif acting.key is not None:
        headers[API_KEY_HEADER] = acting.key.secret
    organization = await organization_of(app, acting)
    if organization is not None:
        headers[app.settings.organization_header] = await organization_header(organization)
    return headers


async def organization_header(organization: int) -> str:
    """The organization header's value naming organization `organization`: its public id when the app has
    public ids (`public_ids`), as a client would send it, else its id."""
    from bast.models.ids import organization_public_id

    public = organization_public_id()
    if public is None:
        return str(organization)
    from bast.auth.request import lookup
    from bast.organizations.models import Organization

    async with lookup("testing.organization"):
        found = await Organization.where(id=organization).first()
    if found is None:
        raise ValueError(f"No organization {organization}")
    return str(getattr(found, public))


async def organization_of(app: "Bast", acting: Acting) -> int | None:
    """The organization `acting` acts in: the one given, else a user's only membership (with
    `organizations`, whatever its status: a suspended member's calls are then refused, as the app would
    refuse them); ValueError for a user with none, or several, naming them."""
    if acting.org_given or acting.user is None or "organizations" not in app.features:
        return acting.org
    from bast.auth.request import lookup
    from bast.organizations.models import Membership

    user_id = _saved_id(acting.user)
    async with lookup("testing.as_user"):
        memberships = await Membership.where(user_id=user_id).get()
    organizations = sorted(membership.organization_id for membership in memberships)
    if len(organizations) == 1:
        return organizations[0]
    who = f"User {user_id} ({acting.user.email})"
    if not organizations:
        raise ValueError(f"{who} has no membership: pass org= to as_user, or use .in_org(org)")
    listed = ", ".join(str(organization) for organization in organizations)
    raise ValueError(
        f"{who} has {len(organizations)} memberships (organizations {listed}): "
        "pass org= to as_user, or use .in_org(org), to say which one"
    )


async def internal_caller(
    app: "Bast", spec: ActionSpec, acting: Acting, inputs: Mapping[str, Any] | None = None
) -> Caller:
    """Who an internal call of `spec` runs as, for a user, an API key or no one: the caller the REST and
    GraphQL doors resolve from `acting`'s headers (`bast.doors.resolve_caller` with the installed caller
    steps, `Hooks.callers`, not the MCP door's `Hooks.tool_callers`; it raises their errors). A system
    actor (the client's own, `as_system`) has no headers: the client runs it as it is. `inputs` are the call's,
    for an action that takes its organization from an argument."""
    headers = await caller_headers(app, acting)
    return await resolve_caller(spec, Headers(headers=headers), app.settings, raw_input=inputs)


def _saved_id(model: Any) -> int:
    value = getattr(model, "id", None)
    if not isinstance(value, int):
        raise ValueError(f"{type(model).__name__} is not saved: it has no id")
    return value


# --- seed helpers ------------------------------------------------------------------------------------


class Users:
    """`client.users`: make users (as the system actor "seed")."""

    def __init__(self, app: "Bast") -> None:
        self._app = app

    async def create(
        self,
        *,
        email: str | None = None,
        name: str = "Test User",
        password: str = "password-for-tests",
        org: "str | Organization | None" = None,
        role: str | None = None,
        roles: Sequence[str] = (),
        **fields: Any,
    ) -> "User":
        """A saved `User` (`password` stored as its argon2 hash; `email` lower-cased, a fresh address
        by default) who can log in.

        With `organizations`: a member of `org` with `role`; a string `org` creates that organization,
        None creates "<name>'s organization". `role` defaults to "owner" when this call creates the
        organization, and to "member" when `org` is an existing `Organization`, so a seeded user does
        not gain the owner's rights in an organization by default. `roles=` (app-wide roles) is refused there.
        Without it: `org` must be None, `role` is unused, and each of `roles` is an app-wide `UserRole`.

        `fields` are the app's extension fields of `User` (`Bast(model_extensions=...)`), set before the save;
        any other name is a `TypeError`.
        """
        require_feature(self._app, "auth", "client.users.create")
        organizations = "organizations" in self._app.features
        if organizations and roles:
            raise ConfigurationError(
                "roles= are app-wide roles (UserRole), which apps with the 'organizations' feature do not have: "
                "give the membership's role with role="
            )
        if not organizations and org is not None:
            require_feature(self._app, "organizations", "client.users.create(org=...)")
        from bast.auth.models import User, UserRole
        from bast.auth.passwords import hash_password

        _check_extension_fields(User, fields, "client.users.create")
        address = (email if email is not None else f"user-{uuid4().hex[:12]}@example.test").strip().lower()
        password_hash = await asyncio.to_thread(hash_password, password)
        async with context(actor=SEED_ACTOR, org=None, label="testing.seed.users"):
            user = User(email=address, password_hash=password_hash, name=name, **fields)
            await user.save()
            if organizations:
                from bast.organizations.models import Membership

                if org is None or isinstance(org, str):
                    organization = await _new_organization(f"{name}'s organization" if org is None else org)
                    organization_id = _saved_id(organization)
                    membership_role = role or "owner"
                else:
                    organization_id = _saved_id(org)
                    membership_role = role or "member"
                await Membership(user_id=user.id, organization_id=organization_id, role=membership_role).save()
            for each in roles:
                await UserRole(user_id=user.id, role=each).save()
        return user


class Orgs:
    """`client.orgs`: make organizations (as the system actor "seed")."""

    def __init__(self, app: "Bast") -> None:
        self._app = app

    async def create(self, name: str, **fields: Any) -> "Organization":
        """A saved `Organization` named `name`, with a slug made from it (unique). `fields` are the app's
        extension fields of `Organization` (`Bast(model_extensions=...)`), set before the save; any other
        name is a `TypeError`."""
        require_feature(self._app, "organizations", "client.orgs.create")
        from bast.organizations.models import Organization

        _check_extension_fields(Organization, fields, "client.orgs.create")
        async with context(actor=SEED_ACTOR, org=None, label="testing.seed.orgs"):
            return await _new_organization(name, **fields)


class ApiKeys:
    """`client.api_keys`: make API keys (as the system actor "seed")."""

    def __init__(self, app: "Bast") -> None:
        self._app = app

    async def create(
        self, *, org: "Organization | int | None" = None, role: str = "member", name: str = "test key"
    ) -> TestApiKey:
        """A saved `ApiKey` with `role`, bound to `org` (required with `organizations`, refused without
        it), built as the `create_api_key` action builds one: only the secret's hash is stored."""
        require_feature(self._app, "auth", "client.api_keys.create")
        organization: int | None = None
        if org is not None:
            organization = org_id(self._app, org)
        elif "organizations" in self._app.features:
            raise ValueError("With the 'organizations' feature an API key belongs to an organization: pass org=")
        from bast.auth.models import ApiKey
        from bast.auth.tokens import new_api_key

        plaintext, prefix, secret_hash = new_api_key()
        async with context(actor=SEED_ACTOR, org=None, label="testing.seed.api_keys"):
            key = ApiKey(name=name, prefix=prefix, secret_hash=secret_hash, role=role)
            if organization is not None:
                key.organization_id = organization  # pyright: ignore[reportAttributeAccessIssue]
            await key.save()
        return TestApiKey(model=key, secret=plaintext)


def _check_extension_fields(model: Any, fields: dict[str, Any], where: str) -> None:
    """`TypeError` for a name that is not an extension field of `model` (or an extension belongs-to's `_id`)."""
    info = model.__bast__
    allowed = set(info.extension_fields)
    allowed |= {f"{name}_id" for name in info.extension_relations}
    for name in fields:
        if name not in allowed:
            raise TypeError(f"{where}: {model.__name__} has no extension field {name!r}")


async def _new_organization(name: str, **fields: Any) -> "Organization":
    """A saved organization named `name` (and the extension `fields`), in the open context, its slug unique as
    registration makes it."""
    from bast._naming import slugify
    from bast.organizations.models import Organization

    base = slugify(name)
    slug, n = base, 1
    while await Organization.with_deleted().where(slug=slug).first() is not None:  # a soft-deleted one's too
        n += 1
        slug = f"{base}-{n}"
    organization = Organization(name=name, slug=slug, **fields)
    await organization.save()
    return organization
