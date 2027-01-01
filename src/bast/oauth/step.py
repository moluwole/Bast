"""OAuth access tokens on the MCP door: the caller step (`OAuthTokenStep`) and the sign-in check the door
runs before the SDK (`needs_sign_in`). No SDK code is imported here."""

import hmac
from collections.abc import Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from sqlalchemy import select
from starlette.datastructures import Headers

from bast._context import Actor
from bast.actions import ActionSpec
from bast.audit import CREDENTIAL_LENGTH
from bast.auth.actions import utcnow
from bast.auth.request import account_live, lookup, lookup_rows, single_valued
from bast.auth.tokens import hash_token
from bast.doors import API_KEY_HEADER, fold_caller_steps
from bast.errors import InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerStep, CredentialRefused, get_hooks, organization_refused
from bast.oauth.accounts import account_from
from bast.oauth.material import parse_access_token, parse_refresh_token
from bast.oauth.models import OAuthConnection, OAuthToken
from bast.settings import Settings

__all__ = ["CHALLENGE_LOOKUP_LABEL", "LOOKUP_LABEL", "OAuthTokenStep", "client_label", "needs_sign_in"]

LOOKUP_LABEL: Final = "oauth.resolve"
"""The label of the caller step's read-only lookup when it runs outside the doors' shared one."""
CHALLENGE_LOOKUP_LABEL: Final = "oauth.challenge"
"""The label of the door's sign-in check (`needs_sign_in`), which runs before any caller step."""
_INVALID: Final = "Invalid OAuth token"


_HOST_LENGTH: Final = CREDENTIAL_LENGTH // 2
"""The most of the label a host may take (a longer one is cut), so the name always has room too."""


def client_label(client_name: str, client_id: str) -> str:
    """How the audit log names a client: its name and the host of its `client_id` URL, which a client cannot
    fake (any client may call itself "ChatGPT"), at most the audit column's length. The name is cut, never
    the host suffix: a long name cannot push the host out of the label (a host past `_HOST_LENGTH`, or a
    `client_id` with none, is cut first)."""
    try:
        host = urlsplit(client_id).hostname
    except ValueError:
        host = None
    suffix = f" ({(host or client_id)[:_HOST_LENGTH]})"
    return client_name[: CREDENTIAL_LENGTH - len(suffix)] + suffix


class OAuthTokenStep:
    """The MCP door's first caller step with the `oauth` feature (`bast.hooks.CallerStep`): an OAuth access
    token, or else the door's other caller steps (`inner`: the personal token step, or the app's own
    `mcp_caller_steps` followed by the organization rules), folded over the same arguments.

    `Authorization: Bearer bast_oat_...`: the person who approved the connection (`Actor` type "user"), in the
    connection's organization with that membership's role (without `organizations`, in no organization with
    the user's app-wide `UserRole`s), and `Caller.credential` the client's label (`client_label`). The token,
    its connection, the user and the membership (or roles) come back in one query, so a disconnected client,
    a deactivated user, a user who left the organization and a changed role all apply on the next call. Only
    a membership created no later than the connection counts (`bast.oauth.accounts`): a person who leaves and
    rejoins must approve the client again. The caller returned is checked (never pending). Signing out
    everywhere does not touch connections: `users.session_generation` is never read here.

    In order: the secret (`hmac.compare_digest` of its hash), the expiry, the account: any of them wrong is
    `Unauthenticated`, "Invalid OAuth token" (`CredentialRefused`, naming the client, once the secret
    matched). A refresh token sent in its place is refused the same way, unread. Then the organization header:
    if sent, it must name the connection's organization ("This token belongs to another organization"); then the
    membership, active and live, which must pass the app's membership check ("You are not a member of this
    organization"). Both are `CallerDenied`, or `OrganizationNotFound` with `ORGANIZATION_REFUSAL=not_found`. An
    OAuth token with an `X-API-Key` header, or either header sent twice, is `InvalidInput`. REST and GraphQL
    never run this step, so they refuse an OAuth token.
    """

    def __init__(self, settings: Settings, inner: Sequence[CallerStep]) -> None:
        self._settings = settings
        self._hidden = settings.organization_refusal == "not_found"
        self._inner = tuple(inner)

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        """The caller (see the class docstring)."""
        lowered = single_valued(headers, {"authorization", API_KEY_HEADER})
        token = _oauth_bearer(lowered.get("authorization"))
        if token is None:
            return await fold_caller_steps(self._inner, spec, headers, caller)
        if API_KEY_HEADER in lowered:
            raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
        prefix = parse_access_token(token)
        if prefix is None:  # a refresh token, presented as an access token
            raise Unauthenticated(_INVALID)
        return await self._token_caller(token, prefix, headers)

    async def _token_caller(self, token: str, prefix: str, headers: Headers) -> Caller:
        organizations = "organizations" in get_hooks().features
        async with lookup(LOOKUP_LABEL):
            rows = await _token_rows(prefix, organizations=organizations)
        if not rows:
            raise Unauthenticated(_INVALID)
        row = rows[0]  # the token's and connection's columns repeat on every row (one per app-wide role)
        if not hmac.compare_digest(hash_token(token), row.secret_hash):
            raise Unauthenticated(_INVALID)
        label = client_label(row.client_name, row.client_id)
        if row.expires_at <= utcnow() or not account_live(row):
            raise CredentialRefused(_INVALID, label)
        user_id = str(row.user_id)
        if not organizations:
            roles = frozenset(r.role for r in rows if r.role is not None)
            return Caller(Actor(type="user", id=user_id, roles=roles), None, credential=label)
        from bast.organizations.request import allowed_role, claim_names, claimed_organization

        org_id: int = row.organization_id
        actor = Actor(type="user", id=user_id)
        claimed = claimed_organization(headers, self._settings)
        if claimed is not None and not await claim_names(claimed, org_id):
            raise organization_refused("This token belongs to another organization", actor, self._hidden, credential=label)
        async with lookup(LOOKUP_LABEL):
            role = await allowed_role(row.user_id, org_id, row.role)
        if role is None:
            raise organization_refused("You are not a member of this organization", actor, self._hidden, credential=label)
        return Caller(Actor(type="user", id=user_id, roles=frozenset({role})), org_id, credential=label)


def _oauth_bearer(authorization: str | None) -> str | None:
    """The OAuth token (access, or a refresh token in its place) an `Authorization` header carries, else None."""
    if authorization is None:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    if parse_access_token(value) is None and parse_refresh_token(value) is None:
        return None
    return value


async def _token_rows(prefix: str, *, organizations: bool) -> Sequence[Any]:
    """The access token `prefix` names, joined to its connection and the connection's account
    (`bast.oauth.accounts.account_from`): one query, in the current lookup. No row: no such access token, or
    its connection is gone."""
    tokens, connections = OAuthToken.__table__, OAuthConnection.__table__
    start = tokens.join(connections, connections.c.id == tokens.c.connection_id)
    joined, columns = account_from(start, with_organizations=organizations)
    statement = select(*columns, tokens.c.secret_hash, tokens.c.expires_at).select_from(joined)
    return await lookup_rows(statement.where(tokens.c.prefix == prefix, tokens.c.kind == "access"))


async def needs_sign_in(headers: Headers) -> bool:
    """Whether the MCP door answers 401 with the sign-in challenge: no `Authorization` and no `X-API-Key`
    header at all, or a bearer OAuth access token that is unknown (or its connection is gone), has the wrong
    secret or is expired. Anything else (another credential, an account that may not act) is left to the
    caller steps, as a tool error: a client that signed in again would get the same answer. One read-only
    query, for an OAuth access token only."""
    authorization = headers.getlist("authorization")
    if not authorization and API_KEY_HEADER not in headers:
        return True
    if len(authorization) != 1:
        return False  # the caller step refuses a duplicate header
    scheme, _, value = authorization[0].partition(" ")
    prefix = parse_access_token(value) if scheme.lower() == "bearer" else None
    if prefix is None:
        return False
    tokens, connections = OAuthToken.__table__, OAuthConnection.__table__
    statement = (
        select(tokens.c.secret_hash, tokens.c.expires_at)
        .select_from(tokens.join(connections, connections.c.id == tokens.c.connection_id))
        .where(tokens.c.prefix == prefix, tokens.c.kind == "access")
    )
    async with lookup(CHALLENGE_LOOKUP_LABEL):
        rows = await lookup_rows(statement)
    if not rows:
        return True
    row = rows[0]
    return not hmac.compare_digest(hash_token(value), row.secret_hash) or row.expires_at <= utcnow()
