"""Resolving the organization a request acts in (the `organizations` feature's caller step)."""

import re
from dataclasses import replace
from typing import Any, Final

from sqlalchemy import BindParameter, Executable, and_, bindparam, false, select
from starlette.datastructures import Headers as RequestHeaders

from bast._context import Actor
from bast.actions import ActionSpec
from bast.actors import ActorRef
from bast.auth.models import User
from bast.auth.request import (
    Headers,
    account_columns,
    account_usable,
    confirm_user,
    invalid_access_token,
    lookup,
    lookup_rows,
    single_valued,
    stored_actor_lookup,
    stored_record_id,
    user_condition,
    with_session,
)
from bast.auth.tokens import AccessSubject
from bast.errors import FieldError, InvalidInput, Unauthenticated
from bast.hooks import ActorResolver, Caller, CallerDenied, get_hooks, organization_refused, user_confirmed
from bast.models.ids import (
    OrganizationClaim,
    organization_public_id,
    organization_pk_statement,
    organization_public_statement,
    parse_organization_claim,
)
from bast.organizations.models import Membership, MembershipStatus
from bast.settings import Settings

_USER_ID_RE: Final = re.compile(r"[0-9]{1,18}")
"""A local user's actor id: its primary key as text (an identity provider's subject is anything else)."""


class OrganizationStep:
    """The `organizations` feature's caller step (`bast.hooks.CallerStep`), run after the `auth`
    step: which organization the caller acts in, from the organization header.

    - No header: the caller as the `auth` step left it (a user in no organization, an API key in
      its own), with the user's account checked (see `bast.auth.request.confirm_user`).
    - A user: must be a member of that organization (`CallerDenied` otherwise) and gets that
      membership's role. The account and the membership come back in one query; a gone or
      inactive account is `Unauthenticated`, before membership is considered.
    - An API key: the header must name the key's own organization (`CallerDenied` otherwise).
    - No credentials: `Unauthenticated`.

    A header that is not an organization id, or is sent twice (in any letter case), is
    `InvalidInput`, unless the user's account is gone or inactive (`Unauthenticated` wins, as it
    did when the `auth` step checked the account itself).

    The `CallerDenied` refusals are `OrganizationNotFound` instead with `ORGANIZATION_REFUSAL=not_found`, and
    when the organization came from an action argument (`bast.hooks.organization_refused`). An organization
    that does not exist, or is soft-deleted, is refused exactly as one the user is not a member of, and so is a
    soft-deleted or suspended membership: the same query finds no live membership of a live organization. An API
    key of a soft-deleted organization is refused by the `auth` step (`bast.auth.request`), in its own query.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._hidden = settings.organization_refusal == "not_found"

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        """Which organization the caller acts in, from the organization header (see the class docstring)."""
        return await self.resolve_headers(headers, caller)

    async def resolve_headers(self, headers: Headers, caller: Caller) -> Caller:
        """`resolve` for any headers: a mapping or an iterable of `(name, value)` pairs."""
        try:
            claim = claimed_organization(headers, self._settings)
        except InvalidInput:
            await confirm_user(caller)  # an unusable account is Unauthenticated first
            raise
        if claim is None:
            return await confirm_user(caller)
        actor = caller.actor
        if actor.type == "user":
            if caller.pending_user_id is not None:
                role, org_id, user_id = await _account_and_membership(
                    caller.pending_user_id, claim, caller.pending_generation, by_key=False, session=caller.pending_session
                )
                actor = Actor(type="user", id=str(user_id))  # the checked user: the token may name them by public id
            else:
                assert actor.id is not None
                role, org_id = await _member_role(int(actor.id), claim)
            if role is None or org_id is None:
                raise organization_refused("You are not a member of this organization", actor, self._hidden)
            member = Actor(type="user", id=actor.id, roles=frozenset({role}))
            return Caller(member, org_id, credential_id=caller.credential_id)
        if actor.type == "api_key":
            if caller.organization_id is None or not await claim_names(claim, caller.organization_id):
                raise organization_refused("This API key belongs to another organization", actor, self._hidden)
            return caller
        raise Unauthenticated("Authentication is required to act in an organization")


def claimed_organization(headers: Headers, settings: Settings) -> OrganizationClaim | None:
    """The organization the organization header names (None: no header): its primary key, or its public id
    when the organization has one (`bast.models.ids.parse_organization_claim`; an integer is then refused);
    `InvalidInput` if it is not an organization id, or is sent twice (in any letter case)."""
    name = settings.organization_header.lower()
    value = single_valued(headers, {name}).get(name)
    if value is None:
        return None
    try:
        return parse_organization_claim(value)
    except ValueError:
        pass
    header = settings.organization_header  # raised outside the `except`: no __context__
    detail = "Must be an integer" if organization_public_id() is None else "Must be an organization id"
    raise InvalidInput(f"{header} must be an organization id", details={header: FieldError(code="not_an_organization_id", message=detail)})


async def claim_names(claim: OrganizationClaim, organization_id: int) -> bool:
    """Whether `claim` names organization `organization_id`: equal primary keys, or (a public id) the
    organization's own public id, read in the current caller lookup."""
    statement = organization_public_statement(organization_id)
    if statement is None:
        return claim == organization_id
    async with lookup("organizations.resolve"):
        rows = await lookup_rows(statement)
    return bool(rows) and rows[0][0] == claim


class OrganizationArgumentClaims:
    """`Hooks.organization_claims`: the primary key of the organization an organization argument names."""

    async def primary_key(self, claim: Any) -> int | None:
        if isinstance(claim, int):
            return claim
        statement = organization_pk_statement(claim)
        if statement is None:
            return None
        async with lookup("organizations.argument"):
            rows = await lookup_rows(statement)
        found: int | None = rows[0][0] if rows else None  # the organizations table's own key
        return found


class OrganizationRulesStep:
    """REST's organization rules for a caller another app's steps resolved (`bast.hooks.CallerStep`): run last
    on the MCP door when the app replaces its caller steps (`Bast(..., mcp_caller_steps=...)`), so a custom
    identity step cannot put a caller in an organization the user is not a member of.

    A user (the steps' own checks are not trusted; on REST the `auth` step has checked the account):
    - the organization is the one the steps named, else the one the header names; a header naming another
      than the steps' is `CallerDenied`, one that is not an organization id (or is sent twice) `InvalidInput`;
    - in an organization: an active account (`Unauthenticated`, before the header is considered) and a
      member (`CallerDenied`), in one query, with that membership's role, as on REST. A user id that is not
      a local user's (an identity provider's subject) is a member of nothing (`CallerDenied`);
    - in no organization: a local user's account is checked (`Unauthenticated`); the actor is kept as the
      steps returned it.

    Anyone else: in no organization, exactly `OrganizationStep`; in one the steps named, an API key keeps it
    (the steps vouch for the key) unless the header names another (`CallerDenied`), and any other actor is
    `Unauthenticated`. A pending user is checked with its token's session generation and session. The caller's
    `credential` is kept; the caller returned is never pending. Its `CallerDenied` refusals become
    `OrganizationNotFound` as `OrganizationStep`'s do.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._hidden = settings.organization_refusal == "not_found"

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        """`caller`, checked against the organization rules (see the class docstring)."""
        actor = caller.actor
        if actor.type == "user":
            return await self._user(headers, caller)
        if caller.organization_id is None:
            checked = await OrganizationStep(self._settings).resolve_headers(headers, caller)
            return replace(checked, credential=caller.credential)
        claimed = claimed_organization(headers, self._settings)
        if actor.type == "api_key":
            if claimed is not None and not await claim_names(claimed, caller.organization_id):
                raise organization_refused("This API key belongs to another organization", actor, self._hidden)
            return caller
        raise Unauthenticated("Authentication is required to act in an organization")

    async def _user(self, headers: Headers, caller: Caller) -> Caller:
        actor, generation, session = caller.actor, caller.pending_generation, caller.pending_session
        user_id = caller.pending_user_id
        if user_id is None and actor.id is not None and _USER_ID_RE.fullmatch(actor.id):
            user_id, session = int(actor.id), None  # the steps' own user: no token of Bast's, no session
        try:
            claimed = claimed_organization(headers, self._settings)
        except InvalidInput:
            if user_id is not None:
                await _check_account(user_id, generation, session)  # an unusable account is Unauthenticated first
            raise
        named = caller.organization_id
        if named is None and claimed is None:
            if user_id is not None:
                actor = _checked_actor(actor, await _check_account(user_id, generation, session))
            return Caller(actor, None, credential=caller.credential, credential_id=caller.credential_id)
        organization = named if named is not None else claimed
        role, org_id = None, named
        if user_id is not None:
            role, org_id, key = await _account_and_membership(
                user_id, organization, generation, by_key=named is not None, session=session
            )
            actor = _checked_actor(actor, key)
        if named is not None and claimed is not None and not await claim_names(claimed, named):
            raise organization_refused("This caller belongs to another organization", actor, self._hidden)
        if role is None or org_id is None:
            raise organization_refused("You are not a member of this organization", actor, self._hidden)
        member = Actor(type="user", id=actor.id, roles=frozenset({role}))
        return Caller(member, org_id, credential=caller.credential, credential_id=caller.credential_id)


def _checked_actor(actor: Actor, user_id: int) -> Actor:
    """`actor` once its account is checked: named by the user's primary key (the token may name them by public id)."""
    return replace(actor, id=str(user_id))


async def _check_account(user_id: AccessSubject, generation: int | None, session: str | None = None) -> int:
    """One query: the user's primary key; `Unauthenticated` if the account is gone, inactive or soft-deleted, or (with a
    token's `generation`) signed out of that generation, or (with its `session`) logged out of that sign-in."""
    users = User.__table__
    async with lookup("organizations.resolve"):
        from_, extra = with_session(users, users, session)
        statement = (
            select(*account_columns(users), users.c.id, users.c.session_generation, *extra)
            .select_from(from_)
            .where(user_condition(users, user_id))
        )
        rows = await lookup_rows(statement)
    if not rows or not account_usable(rows[0], generation, session):
        raise invalid_access_token()
    user_confirmed(user_id, generation, session)
    key: int = rows[0].id
    return key


async def allowed_role(user_id: int, org_id: int, role: str | None) -> str | None:
    """`role`, the role of the user's active membership in organization `org_id`, if the app's membership check
    (`Bast(membership_check=...)`) lets them act there; None (refused as a non-member is) if it does not.

    With no check, `role` as it is. The check runs only for an active membership (None is never checked) and
    in the current lookup, so it may read models; only `True` lets the member act, and an exception it
    raises propagates (an error, never a pass)."""
    check = get_hooks().membership_check
    if role is None or check is None:
        return role
    return role if await check(user_id, org_id, role) is True else None


# --- the membership queries: built once per configuration, bound per request ---------------------------
#
# Building a statement and hashing it for SQLAlchemy's compiled cache cost far more than running it does
# (tens of microseconds a request, on the hot path of every organization-scoped call); a statement built
# once with bound parameters is hashed once. Each is rebuilt when the tables it reads are not the ones it
# was built from (a new `registry.configure()`), or the organization's public id changes. The check is by
# identity: `configure()` always builds new tables, and the entry holds the old ones, so an id is never reused.

_STATEMENTS: dict[tuple[str, bool, bool, bool], tuple[tuple[Any, ...], Executable]] = {}


def _public_id(by_key: bool) -> str | None:
    """The organization's public id field, when a header's claim (`by_key=False`) is matched by public id; None
    when the organization is matched by its primary key."""
    return None if by_key else organization_public_id()


def live_membership_join(memberships: Any, organizations: Any) -> Any:
    """`memberships` joined to the organization each belongs to, when that organization is live: the membership a
    request may act through needs a live organization (`Organization.is_deleted` false). Outer-join it whole, so
    a membership of a soft-deleted organization joins as no membership does."""
    return memberships.join(
        organizations, and_(organizations.c.id == memberships.c.organization_id, organizations.c.is_deleted == false())
    )


def live_membership(memberships: Any) -> Any:
    """The conditions on `memberships` of a membership a user may act through: active, and not soft-deleted."""
    return and_(memberships.c.status == MembershipStatus.ACTIVE, memberships.c.is_deleted == false())


def _statement(kind: str, by_key: bool, user_public: str | None = None, with_a_session: bool = False) -> Executable:
    """The membership statement `kind` (`member` or `account`), built once for the current tables. Its
    organization condition is against the bound `organization`: `Membership.organization_id`, a primary key
    (`by_key`), or a header's claim, matched by the organization's public id when it has one.

    Either way the membership is joined to its organization, which must be live, and must itself be active and
    live (`live_membership_join`, `live_membership`): a soft-deleted organization or membership is refused exactly
    as no membership is, in the same one query. The `account` statement does it with flat outer joins, the claimed
    organization when live, then the user's live membership of that organization (`users LEFT JOIN organizations ON
    <claimed and live> LEFT JOIN memberships ON <user, that organization, live>`), so the account still comes back,
    and is checked first, when there is no live membership, and every step is a key probe: a join nested on the
    right of a LEFT JOIN is materialized by SQLite, every live membership of the organization per request. The public
    id is matched on the joined organization row itself: no subquery. `with_a_session` (an access token with a `sid`)
    LEFT JOINs the session's unrevoked refresh token too, against the bound `session` (`bast.auth.request.session_join`),
    still a key probe (`(user_id, session_id)`)."""
    users, memberships = User.__table__, Membership.__table__
    from bast.models import registry

    organizations = registry.models["Organization"].__table__
    public = _public_id(by_key)
    built_from = (users, memberships, public, organizations, user_public)
    key = (kind, by_key, user_public is not None, with_a_session)
    cached = _STATEMENTS.get(key)
    if cached is not None and all(a is b for a, b in zip(cached[0], built_from, strict=True)):
        return cached[1]
    organization: BindParameter[Any] = bindparam("organization")
    matches = memberships.c.organization_id == organization if public is None else organizations.c[public] == organization
    joined = live_membership_join(memberships, organizations)
    statement: Executable
    if kind == "member":
        statement = (
            select(memberships.c.role, memberships.c.organization_id)
            .select_from(joined)
            .where(memberships.c.user_id == bindparam("user_id"), matches, live_membership(memberships))
        )
    else:
        claimed = organizations.c.id == organization if public is None else organizations.c[public] == organization
        live_organization = and_(claimed, organizations.c.is_deleted == false())
        member_of_it = and_(
            memberships.c.user_id == users.c.id,
            memberships.c.organization_id == organizations.c.id,
            live_membership(memberships),
        )
        from_, extra = with_session(
            users.outerjoin(organizations, live_organization).outerjoin(memberships, member_of_it),
            users,
            bindparam("session") if with_a_session else None,
        )
        statement = (
            select(
                *account_columns(users),
                users.c.id,
                users.c.session_generation,
                memberships.c.role,
                memberships.c.organization_id,
                *extra,
            )
            .select_from(from_)
            .where((users.c.id if user_public is None else users.c[user_public]) == bindparam("user_id"))
        )
    _STATEMENTS[key] = (built_from, statement)
    return statement


async def live_memberships(user_id: int, organization_id: int | None = None, limit: int | None = None) -> list[Any]:
    """The user's memberships they may act through (`organization_id`, `role`), oldest first: active, live, of a live
    organization, read as the organization step reads them (`live_membership_join`), in
    one query. A soft-deleted organization or membership is none."""
    from bast._context import current_context
    from bast.models import registry

    memberships = Membership.__table__
    statement = (
        select(memberships.c.organization_id, memberships.c.role)
        .select_from(live_membership_join(memberships, registry.models["Organization"].__table__))
        .where(memberships.c.user_id == user_id, live_membership(memberships))
        .order_by(memberships.c.id)
    )
    if organization_id is not None:
        statement = statement.where(memberships.c.organization_id == organization_id)
    if limit is not None:
        statement = statement.limit(limit)
    return list((await current_context().session.execute(statement)).all())


async def _account_and_membership(
    user_id: AccessSubject, organization: Any, generation: int | None, *, by_key: bool, session: str | None = None
) -> tuple[str | None, int | None, int]:
    """The user's role in `organization` (its primary key with `by_key`, else a header's claim: a primary key
    or a public id, `claimed_organization`), that organization's id ((None, None, ...): not a member) and the user's
    primary key, with the account checked in the same query: `Unauthenticated` if it is gone, inactive or
    soft-deleted, or (with its token's `session`) logged out of that sign-in. `user_id` is the user's primary key, or
    their public id as an access token names them."""
    async with lookup("organizations.resolve"):
        return await _membership_role(user_id, organization, generation, by_key=by_key, session=session)


async def _member_role(user_id: int, claim: Any) -> tuple[str | None, int | None]:
    """The user's role in the organization a header's `claim` names, and its id ((None, None): not a member):
    one query, for a caller whose account the `auth` step has checked."""
    statement = _statement("member", by_key=False)
    async with lookup("organizations.resolve"):
        rows = await lookup_rows(statement, {"user_id": user_id, "organization": claim})
        if not rows:
            return None, None
        org_id: int = rows[0].organization_id
        return await allowed_role(user_id, org_id, rows[0].role), org_id


async def _membership_role(
    user_id: AccessSubject, organization: Any, generation: int | None, *, by_key: bool, session: str | None = None
) -> tuple[str | None, int | None, int]:
    """`_account_and_membership`'s one query, in the current lookup."""
    public = None if isinstance(user_id, int) else User.__bast__.public_id
    statement = _statement("account", by_key, public, with_a_session=session is not None)
    values: dict[str, Any] = {"user_id": user_id, "organization": organization}
    if session is not None:
        values["session"] = session
    rows = await lookup_rows(statement, values)
    if not rows or not account_usable(rows[0], generation, session):
        raise invalid_access_token()
    user_confirmed(user_id, generation, session)
    # One membership per user and organization, and at most one unrevoked refresh token per session (a rotation
    # revokes the old one in its own transaction): every row carries the same account and membership.
    row = rows[0]
    key: int = row.id
    if row.organization_id is None:
        return None, None, key
    return await allowed_role(key, row.organization_id, row.role), row.organization_id, key


async def resolve_stored_member(user_id: int, org_id: int) -> Actor:
    """The user with their role in organization `org_id`, looked up again (a queued job's actor):
    `Unauthenticated` if the account is gone or inactive, `CallerDenied` if they are no longer an
    active member (or the app's membership check refuses them). One query, in a read-only lookup of its own (`bast.auth.request.stored_actor_lookup`)."""
    async with stored_actor_lookup():
        role, _, _ = await _membership_role(user_id, org_id, None, by_key=True)  # a stored actor: no token generation
    if role is None:
        raise CallerDenied("You are not a member of this organization", Actor(type="user", id=str(user_id)))
    return Actor(type="user", id=str(user_id), roles=frozenset({role}))


async def _check_organization_live(organization_id: int, actor: Actor) -> None:
    """`CallerDenied` if organization `organization_id` is soft-deleted: one query, in a read-only lookup of its
    own. An organization that does not exist is left as it was (nothing can be written in it). The same check as
    `bast.organizations.actions._open_invitation` and `_locked_open_invitation` (a missing one: refused, as an invalid
    invitation) and `bast.notifications.sending._organization_deleted` (a missing one: left to the member check)."""
    from bast.models import registry

    table = registry.models["Organization"].__table__
    async with stored_actor_lookup():
        rows = await lookup_rows(select(table.c.is_deleted).where(table.c.id == organization_id))
    if rows and rows[0].is_deleted:
        raise CallerDenied("This organization has been deleted", actor)


class OrganizationActorResolver:
    """The `organizations` feature's `bast.hooks.ActorResolver`, wrapping the `auth` one (`inner`):
    a user in an organization must still be a member, and gets that membership's role. Everything
    else is `inner`'s (an API key's organization is checked there, against the key's own).

    A soft-deleted organization refuses every stored actor in it (`CallerDenied`, as for a member who left): a
    user's and an API key's in their own one query (their membership, or their key, joined to the organization),
    any other actor (the system actor of a scheduled or `queue_as` job) by one more query."""

    def __init__(self, inner: ActorResolver) -> None:
        self.inner = inner

    async def resolve(self, ref: ActorRef) -> Actor:
        if ref.type == "user" and ref.organization_id is not None:
            return await resolve_stored_member(stored_record_id(ref), ref.organization_id)
        actor = await self.inner.resolve(ref)
        if ref.organization_id is not None and ref.type != "api_key":
            await _check_organization_live(ref.organization_id, actor)
        return actor
