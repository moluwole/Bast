"""Personal MCP tokens: the `McpToken` model, the material of a token, and the token check, a caller step
on the MCP door only (`PersonalTokenStep`). No SDK code is imported here."""

import hmac
import re
import secrets
import string
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final

from sqlalchemy import and_, delete, select
from starlette.datastructures import Headers

from bast._context import Actor, Context
from bast.actions import ActionSpec
from bast.auth.actions import REVOKE_BATCH, utcnow
from bast.auth.models import User, UserRole
from bast.auth.request import account_columns, account_live, lookup, lookup_rows, single_valued
from bast.auth.tokens import hash_token
from bast.doors import API_KEY_HEADER
from bast.errors import CredentialExpired, InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerStep, CredentialRefused, get_hooks, organization_refused
from bast.models.base import Model
from bast.models.fields import field
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.organizations.models import Organization  # only with the `organizations` feature

MCP_TOKEN_HEAD: Final = "bast_mcp"
"""What every personal MCP token starts with."""

MCP_TOKEN_PREFIX_LENGTH: Final = 8
MCP_TOKEN_SECRET_LENGTH: Final = 32
# No `_`, so `bast_mcp_<prefix>_<secret>` splits unambiguously, and it parses as neither an API key nor a JWT.
_ALPHABET: Final = string.ascii_letters + string.digits
_TOKEN_RE: Final = re.compile(
    rf"{MCP_TOKEN_HEAD}_([A-Za-z0-9]{{{MCP_TOKEN_PREFIX_LENGTH}}})_[A-Za-z0-9]{{{MCP_TOKEN_SECRET_LENGTH}}}"
)


class McpToken(Model):
    """A personal token an AI client uses on the MCP door to act as `user`, in one organization.

    Global (read before an organization is known, like `ApiKey`): code reading it filters by organization
    itself. Looked up by `prefix`; `secret_hash` is the sha256 hex of the full token. Revoking deletes the row.
    A user's token names are unique in an organization (without `organizations`, unique per user).
    """

    user: User
    user_id: int
    organization: "Organization" = field(requires="organizations")
    name: str = field(max_length=200)
    prefix: str = field(unique=True, max_length=16)
    secret_hash: str = field(hidden=True, max_length=64)
    expires_at: datetime | None = None

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "organization_id", "name"),)

    class Meta:
        table = "bast_mcp_tokens"
        global_model = True
        requires = ("auth", "mcp")


def new_mcp_token() -> tuple[str, str, str]:
    """A fresh personal token: (plaintext `bast_mcp_<prefix8>_<secret32>`, prefix, sha256 hex of the plaintext).

    Show the plaintext once; store only the prefix and the hash.
    """
    prefix = "".join(secrets.choice(_ALPHABET) for _ in range(MCP_TOKEN_PREFIX_LENGTH))
    secret = "".join(secrets.choice(_ALPHABET) for _ in range(MCP_TOKEN_SECRET_LENGTH))
    plaintext = f"{MCP_TOKEN_HEAD}_{prefix}_{secret}"
    return plaintext, prefix, hash_token(plaintext)


def parse_mcp_token(value: str) -> str | None:
    """The prefix of a well-formed personal MCP token, or None."""
    match = _TOKEN_RE.fullmatch(value)
    return match.group(1) if match else None


async def delete_user_tokens(ctx: Context, user_id: int, organization_id: int | None = None) -> None:
    """Delete `user_id`'s personal MCP tokens (in `organization_id` only, when given), in the current action.

    The ids are read first and the delete goes by id, REVOKE_BATCH to a statement, as `_revoke_refresh_tokens`
    does: a DELETE filtered by user makes InnoDB lock every row it scans. Used when a member is removed (their
    tokens in that organization) and when the user is soft-deleted (all of them)."""
    table = McpToken.__table__
    found = select(table.c.id).where(table.c.user_id == user_id)
    if organization_id is not None:
        found = found.where(table.c.organization_id == organization_id)
    ids = list((await ctx.session.execute(found.order_by(table.c.id))).scalars().all())
    for start in range(0, len(ids), REVOKE_BATCH):
        await ctx.session.execute(delete(table).where(table.c.id.in_(ids[start : start + REVOKE_BATCH])))


# --- the token check ------------------------------------------------------------------------------------

LOOKUP_LABEL: Final = "mcp.resolve"
"""The label of the token check's read-only lookup when it runs outside the doors' shared one."""


def _invalid_token() -> Unauthenticated:
    """The one error for every token that does not let its holder in: unknown, wrong secret, or its user
    inactive or soft-deleted (nothing tells them apart). An expired token whose secret matched is `CredentialExpired` instead."""
    return Unauthenticated("Invalid MCP token")


def _refused_token(name: str) -> CredentialRefused:
    """`_invalid_token` for a token whose secret matched and whose user is inactive or soft-deleted: the client sees the same
    error; the audit entry of the refusal names the token."""
    return CredentialRefused("Invalid MCP token", name)


class PersonalTokenStep:
    """The MCP door's caller step (`bast.hooks.CallerStep`) with the `auth` feature: a personal MCP token, or
    else the REST caller steps (`inner`).

    `Authorization: Bearer bast_mcp_<prefix>_<secret>`: the token's user (`Actor` type "user"), in the
    organization the token is bound to (with `organizations`, with that membership's role; without it, in
    no organization with the user's app-wide `UserRole`s), and `Caller.credential` the token's name. The
    token, its user and the membership (or roles) come back in one query, so a revoked token, a deactivated
    user, a user who left the organization and a changed role all apply on the next call. Only a membership
    created no later than the token counts: a user who leaves and rejoins needs a new token. The caller
    returned is checked (never pending). Signing out everywhere (`users.session_generation`) does not
    touch personal tokens: it is never read here.

    In order: the secret (`hmac.compare_digest` of its hash), the expiry, the account: a wrong secret or an
    inactive account is `Unauthenticated`, "Invalid MCP token" (`CredentialRefused` once the secret matched); a
    token past its `expires_at` whose secret matched is `CredentialExpired` (`session_expired`), "Your MCP token
    has expired". Every refusal after the secret matched carries the token's name, so its audit entry names the
    token. Then the organization header: if sent, it must name the token's
    organization (`CallerDenied`, "This token belongs to another organization"; not an organization id, or
    sent twice: `InvalidInput`). Then the membership: it must be active, and pass the app's membership check
    (`Bast(membership_check=...)`), else `CallerDenied`, "You are not a member of this organization", as for no
    membership. Both refusals are `OrganizationNotFound` with `ORGANIZATION_REFUSAL=not_found` or an
    organization from an action argument (`bast.hooks.organization_refused`). A personal token with an `X-API-Key` header, or either header sent twice, is
    `InvalidInput`.

    Anything else (an access token, an API key, no credentials): `inner` folded over the same arguments, as
    on REST. REST and GraphQL never run this step, so they refuse a personal token (it is not a JWT).
    """

    def __init__(self, settings: Settings, inner: Sequence[CallerStep]) -> None:
        self._settings = settings
        self._hidden = settings.organization_refusal == "not_found"
        self._inner = tuple(inner)

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        """The caller (see the class docstring)."""
        lowered = single_valued(headers, {"authorization", API_KEY_HEADER})
        token = _personal_token(lowered.get("authorization"))
        if token is None:
            for step in self._inner:
                caller = await step.resolve(spec, headers, caller)
            return caller
        if API_KEY_HEADER in lowered:
            raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
        return await self._token_caller(token, headers)

    async def _token_caller(self, token: str, headers: Headers) -> Caller:
        prefix = parse_mcp_token(token)
        assert prefix is not None
        organizations = "organizations" in get_hooks().features
        async with lookup(LOOKUP_LABEL):
            rows = await _token_rows(prefix, organizations=organizations)
        if not rows:
            raise _invalid_token()
        row = rows[0]  # the token's columns repeat on every row (one per app-wide role)
        if not hmac.compare_digest(hash_token(token), row.secret_hash):
            raise _invalid_token()
        if row.expires_at is not None and row.expires_at <= utcnow():
            raise CredentialExpired("Your MCP token has expired", credential=row.name)
        if not account_live(row):  # inactive or soft-deleted: the same answer
            raise _refused_token(row.name)
        actor = Actor(type="user", id=str(row.user_id))
        if not organizations:
            roles = frozenset(r.role for r in rows if r.role is not None)
            return Caller(Actor(type="user", id=actor.id, roles=roles), None, credential=row.name)
        from bast.organizations.request import claim_names, claimed_organization

        org_id: int = row.organization_id
        claimed = claimed_organization(headers, self._settings)
        if claimed is not None and not await claim_names(claimed, org_id):
            raise organization_refused("This token belongs to another organization", actor, self._hidden, credential=row.name)
        role: str | None = row.role
        if role is not None and get_hooks().membership_check is not None:  # checked once the secret matched
            from bast.organizations.request import allowed_role

            async with lookup(LOOKUP_LABEL):
                role = await allowed_role(row.user_id, org_id, role)
        if role is None:
            raise organization_refused("You are not a member of this organization", actor, self._hidden, credential=row.name)
        return Caller(Actor(type="user", id=actor.id, roles=frozenset({role})), org_id, credential=row.name)


def _personal_token(authorization: str | None) -> str | None:
    """The personal token an `Authorization` header carries (`Bearer bast_mcp_...`), else None."""
    if authorization is None:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or parse_mcp_token(value) is None:
        return None
    return value


async def _token_rows(prefix: str, *, organizations: bool) -> Sequence[Any]:
    """The token `prefix` names with its user and, with `organizations`, the user's membership in the token's
    organization if it is no newer than the token (one row, role None if there is none), else with the user's app-wide roles (a row per role,
    one with role None if there are none): one query, in the current lookup. No row: no such token."""
    tokens, users = McpToken.__table__, User.__table__
    joined = tokens.join(users, users.c.id == tokens.c.user_id)
    columns = [tokens.c.user_id, tokens.c.name, tokens.c.secret_hash, tokens.c.expires_at, *account_columns(users)]
    if organizations:
        from bast.models import registry
        from bast.organizations.models import Membership
        from bast.organizations.request import live_membership, live_membership_join

        memberships = Membership.__table__
        # A membership newer than the token is not the one it was minted under: leaving cuts a token off for good
        # (re-adding a member restores the row joined anew). One that is not active and live, or whose organization
        # is soft-deleted, is not joined: the token is refused as a non-member's is.
        on = and_(
            memberships.c.user_id == tokens.c.user_id,
            memberships.c.organization_id == tokens.c.organization_id,
            memberships.c.created_at <= tokens.c.created_at,
            live_membership(memberships),
        )
        member = live_membership_join(memberships, registry.models["Organization"].__table__)
        statement = select(*columns, tokens.c.organization_id, memberships.c.role).select_from(
            joined.outerjoin(member, on)
        )
    else:
        user_roles = UserRole.__table__
        statement = select(*columns, user_roles.c.role).select_from(
            joined.outerjoin(user_roles, user_roles.c.user_id == users.c.id)
        )
    return await lookup_rows(statement.where(tokens.c.prefix == prefix))
