"""Cookie sign-in sessions: the cookie, where sessions are kept, and who a page request is from.

A session is a random 256-bit id (`secrets.token_urlsafe(32)`) that only the browser holds, in the session cookie;
the server keeps its sha256 (`token_hash`) with the user, the user's `session_generation` at sign-in, the
organization pages act in, a CSRF secret, the last-seen time and the absolute expiry. Kept in the database
(`BrowserSession`, `SESSION_STORE=database`, the default) or in Redis (`SESSION_STORE=redis`).

**The cookie** is `__Host-bast_session`, `HttpOnly; Secure; SameSite=Lax; Path=/`, with no `Domain` and no
`Max-Age` (the server enforces the timeouts), unless the browser was signed in with "keep me signed in"
(`remember`): then its `Max-Age` is the session's whole life, `REMEMBER_SESSION_MAX_AGE` (or
`SESSION_ABSOLUTE_TIMEOUT` unset), and so is the session's absolute expiry; such a session is exempt from
`SESSION_IDLE_TIMEOUT`. A session that replaces one (`renew_session` after a password change,
`switch_organization`; never a new sign-in) keeps a remembered one's expiry and "remembered", with `Max-Age` the
seconds left, so neither extends a sign-in. Only when `DEBUG` is on and `APP_URL` is plain http on `localhost`,
`127.0.0.1` or `[::1]` is it `bast_session` without `Secure`, which a browser refuses for a `__Host-` name. That is
decided from the settings, never from the request.

**Who is calling** (`resolve`): the page door's only caller step. It never reads `Authorization`, `X-API-Key` or
the organization header. In one read-only lookup:

1. no cookie, or one that is not an id's shape: anonymous;
2. no such session, idle for `SESSION_IDLE_TIMEOUT` (unless remembered) or past its absolute expiry: anonymous, the cookie is
   cleared and the session deleted;
3. the account gone, inactive or soft-deleted, of another `session_generation` (signed out everywhere since: a reset, a password
   change, reuse detection, a confirmed address change), or unverified under `EMAIL_VERIFICATION=required`:
   the same;
4. otherwise the user, with their app-wide roles (without `organizations`) or the role of their membership in
   the session's organization (with it). A membership that is gone, is not active (suspended), or that the app's
   membership check (`Bast(membership_check=...)`) refuses leaves the user signed in in no organization.

The result is the `Caller` a bearer token for the same user and organization gives, so policies and tenancy see
no difference.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol

from sqlalchemy import and_, delete, false, select, update

from bast._context import Actor, context, current_context, system
from bast.auth.models import User, UserRole
from bast.auth.request import account_columns, account_live, lookup, lookup_rows
from bast.hooks import Caller, get_hooks
from bast.settings import Settings
from bast.views.cookies import (
    ANONYMOUS_VISITOR,
    Resolved,
    SessionRecord,
    SignedInUser,
    hash_id,
    is_secret_shape,
    new_secret,
)

if TYPE_CHECKING:
    import redis.asyncio as aioredis

_ACTOR: Final = system("views")
REDIS_PREFIX: Final = "bast:session:"


def utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class _Account:
    live: bool  # `account_live`: active and not soft-deleted
    generation: int
    email_verified: bool | None
    email: str
    name: str


class SessionStore(Protocol):
    """Where sessions are kept. `load` runs in the page door's read-only caller lookup; `create` and `delete` in
    the action that signs in or out; `touch` and `discard` in contexts of their own."""

    async def load(self, token_hash: str, organizations: bool) -> tuple[SessionRecord, _Account | None, list[str]] | None:
        """The session, its account (None when the user is gone) and the roles that apply: the app-wide roles
        without `organizations`, the role of the membership in the session's organization with it."""
        ...

    async def create(self, record: SessionRecord) -> None: ...

    async def delete(self, token_hash: str) -> None: ...

    async def delete_stale(self, user_id: int, now: datetime, idle_timeout: int, generation: int) -> None:
        """Delete `user_id`'s sessions that have ended (past their expiry, idle and not remembered, or of another
        generation: signed out everywhere): cleanup, run at sign-in under the user's lock. An ended session signs nobody in either way."""
        ...

    async def purge(self, now: datetime, idle_timeout: int) -> int:
        """Delete every session past its expiry, or past its idle timeout and not remembered (`panther
        sessions:purge`); how many."""
        ...

    async def touch(self, token_hash: str, when: datetime, seen: datetime) -> None:
        """Write `when` as the session's last-seen time, unless another request already moved it past `seen` (the
        time this request read): of a burst of requests on a stale session, one writes."""
        ...

    async def close(self) -> None: ...


def _account_columns() -> list[Any]:
    users = User.__table__
    return [
        *account_columns(users),
        users.c.session_generation,
        users.c.email_verified,
        users.c.email,
        users.c.name,
    ]


def _roles_join(statement: Any, base: Any, organization: Any, organizations: bool) -> Any:
    """`statement` selecting from `base` (the users table, or a join that includes it) left-joined to the user's
    roles: app-wide ones without `organizations`, with it the active, live membership in `organization` (a column
    or a value) of a live organization, as the organization step reads it (a suspended or soft-deleted membership,
    or one of a soft-deleted organization, is as good as gone)."""
    users = User.__table__
    if organizations:
        from bast.models import registry
        from bast.organizations.models import Membership
        from bast.organizations.request import live_membership, live_membership_join

        memberships = Membership.__table__
        joined = live_membership_join(memberships, registry.models["Organization"].__table__)
        return statement.add_columns(memberships.c.role).select_from(
            base.outerjoin(
                joined,
                and_(
                    memberships.c.user_id == users.c.id,
                    memberships.c.organization_id == organization,
                    live_membership(memberships),
                ),
            )
        )
    user_roles = UserRole.__table__
    return statement.add_columns(user_roles.c.role).select_from(
        base.outerjoin(user_roles, user_roles.c.user_id == users.c.id)
    )


def _account(row: Any) -> _Account:
    return _Account(
        live=account_live(row),
        generation=row.session_generation or 0,
        email_verified=row.email_verified,
        email=row.email,
        name=row.name,
    )


class DatabaseSessions:
    """Sessions in the database (`BrowserSession`): `load` is one query, the session joined to its user and roles."""

    async def load(self, token_hash: str, organizations: bool) -> tuple[SessionRecord, _Account | None, list[str]] | None:
        from bast.views.models import BrowserSession

        sessions, users = BrowserSession.__table__, User.__table__
        statement = select(
            sessions.c.user_id,
            sessions.c.generation,
            sessions.c.selected_organization_id,
            sessions.c.csrf_secret,
            sessions.c.last_seen_at,
            sessions.c.expires_at,
            sessions.c.remembered,
            *_account_columns(),
        )
        base = sessions.join(users, users.c.id == sessions.c.user_id)
        statement = _roles_join(statement, base, sessions.c.selected_organization_id, organizations)
        statement = statement.where(sessions.c.token_hash == token_hash)
        rows = await lookup_rows(statement)
        if not rows:
            return None  # no such session (or its user is gone: a session is deleted with its user)
        first = rows[0]
        record = SessionRecord(
            token_hash=token_hash,
            user_id=first.user_id,
            generation=first.generation or 0,
            organization_id=first.selected_organization_id,
            csrf_secret=first.csrf_secret,
            last_seen_at=first.last_seen_at,
            expires_at=first.expires_at,
            remembered=bool(first.remembered),
        )
        return record, _account(first), [row.role for row in rows if row.role is not None]

    async def create(self, record: SessionRecord) -> None:
        from bast.views.models import BrowserSession

        await BrowserSession(
            user_id=record.user_id,
            token_hash=record.token_hash,
            generation=record.generation,
            selected_organization_id=record.organization_id,
            csrf_secret=record.csrf_secret,
            last_seen_at=record.last_seen_at,
            expires_at=record.expires_at,
            remembered=record.remembered,
        ).save()

    async def delete(self, token_hash: str) -> None:
        from bast.views.models import BrowserSession

        table = BrowserSession.__table__
        await current_context().session.execute(delete(table).where(table.c.token_hash == token_hash))

    async def delete_stale(self, user_id: int, now: datetime, idle_timeout: int, generation: int) -> None:
        """Delete `user_id`'s sessions that have ended (past their expiry, idle and not remembered, or of another
        generation): cleanup, run at sign-in under the user's lock."""
        from bast.views.models import BrowserSession

        table = BrowserSession.__table__
        idle_since = now - timedelta(seconds=idle_timeout)
        await current_context().session.execute(
            delete(table).where(
                table.c.user_id == user_id,
                (table.c.expires_at <= now)
                | ((table.c.last_seen_at <= idle_since) & (table.c.remembered == false()))
                | (table.c.generation != generation),
            )
        )

    async def purge(self, now: datetime, idle_timeout: int) -> int:
        from bast.views.models import BrowserSession

        table = BrowserSession.__table__
        idle_since = now - timedelta(seconds=idle_timeout)
        result = await current_context().session.execute(
            delete(table).where(
                (table.c.expires_at <= now) | ((table.c.last_seen_at <= idle_since) & (table.c.remembered == false()))
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def touch(self, token_hash: str, when: datetime, seen: datetime) -> None:
        from bast.views.models import BrowserSession

        table = BrowserSession.__table__
        await current_context().session.execute(
            update(table)
            .where(table.c.token_hash == token_hash, table.c.last_seen_at <= seen)
            .values(last_seen_at=when)
        )

    async def close(self) -> None:
        return None


_TOUCH_SCRIPT: Final = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local field = '"last_seen_at": '
local at = string.find(raw, field, 1, true)
if not at then return 0 end
local first = at + #field
local last = (string.find(raw, '[,}]', first)) - 1
if tonumber(string.sub(raw, first, last)) > tonumber(ARGV[2]) then return 0 end
redis.call('SET', KEYS[1], string.sub(raw, 1, first - 1) .. ARGV[1] .. string.sub(raw, last + 1), 'KEEPTTL', 'XX')
return 1
"""


class RedisSessions:
    """Sessions in Redis: one key per session, `bast:session:<token hash>`, holding its record as JSON and expiring
    at its absolute expiry; a set per user (`bast:session:user:<id>`) names its sessions for a sign-out everywhere.
    `load` reads the key, then the account and roles from the database in the page door's lookup."""

    def __init__(self, url: str, *, prefix: str = REDIS_PREFIX) -> None:
        import redis.asyncio as aioredis_module

        # Short timeouts: the session is read on every signed-in page request, so a slow Redis must fail fast.
        self._client: aioredis.Redis = aioredis_module.from_url(url, socket_timeout=1.0, socket_connect_timeout=1.0)
        self._prefix = prefix

    def _key(self, token_hash: str) -> str:
        return f"{self._prefix}{token_hash}"

    def _user_key(self, user_id: int) -> str:
        return f"{self._prefix}user:{user_id}"

    async def load(self, token_hash: str, organizations: bool) -> tuple[SessionRecord, _Account | None, list[str]] | None:
        raw = await self._client.get(self._key(token_hash))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            record = SessionRecord(
                token_hash=token_hash,
                user_id=int(data["user_id"]),
                generation=int(data["generation"]),
                organization_id=None if data["organization_id"] is None else int(data["organization_id"]),
                csrf_secret=str(data["csrf_secret"]),
                last_seen_at=datetime.fromtimestamp(float(data["last_seen_at"]), UTC),
                expires_at=datetime.fromtimestamp(float(data["expires_at"]), UTC),
                remembered=data.get("remembered") is True,  # a session written before the field: not remembered
            )
        except (ValueError, KeyError, TypeError):
            return None
        users = User.__table__
        statement = _roles_join(select(*_account_columns()), User.__table__, record.organization_id, organizations)
        rows = await lookup_rows(statement.where(users.c.id == record.user_id))
        if not rows:
            return record, None, []
        return record, _account(rows[0]), [row.role for row in rows if row.role is not None]

    def _encode(self, record: SessionRecord) -> str:
        return json.dumps(
            {
                "user_id": record.user_id,
                "generation": record.generation,
                "organization_id": record.organization_id,
                "csrf_secret": record.csrf_secret,
                "last_seen_at": _aware(record.last_seen_at).timestamp(),
                "expires_at": _aware(record.expires_at).timestamp(),
                "remembered": record.remembered,
            }
        )

    async def create(self, record: SessionRecord) -> None:
        expires_ms = int(_aware(record.expires_at).timestamp() * 1000)
        user_key = self._user_key(record.user_id)
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.set(self._key(record.token_hash), self._encode(record), pxat=expires_ms)
            pipe.sadd(user_key, record.token_hash)
            pipe.pexpireat(user_key, expires_ms, gt=True)
            pipe.pexpireat(user_key, expires_ms, nx=True)
            await pipe.execute()

    async def delete(self, token_hash: str) -> None:
        await self._client.delete(self._key(token_hash))

    async def delete_stale(self, user_id: int, now: datetime, idle_timeout: int, generation: int) -> None:
        user_key = self._user_key(user_id)
        members = [m.decode() if isinstance(m, bytes) else str(m) for m in await self._client.smembers(user_key)]
        if not members:
            return
        raws = await self._client.mget([self._key(member) for member in members])
        idle_since = (_aware(now) - timedelta(seconds=idle_timeout)).timestamp()
        ended: list[str] = []
        for member, raw in zip(members, raws, strict=True):
            try:
                data = json.loads(raw) if raw is not None else None
                live = (
                    data is not None
                    and int(data["generation"]) == generation
                    and (data.get("remembered") is True or float(data["last_seen_at"]) > idle_since)
                )
            except (ValueError, KeyError, TypeError):
                live = False
            if not live:
                ended.append(member)
        if ended:
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.delete(*[self._key(member) for member in ended])
                pipe.srem(user_key, *ended)
                await pipe.execute()

    async def purge(self, now: datetime, idle_timeout: int) -> int:
        return 0  # (`sessions:purge` does not call it for Redis) every key expires at its session's absolute expiry; a user's set is pruned at their next sign-in

    async def touch(self, token_hash: str, when: datetime, seen: datetime) -> None:
        # One round trip, atomic: rewrite last_seen_at only if no other request moved it past `seen`. The script
        # swaps that one number in the JSON `_encode` wrote and leaves every other byte as it is.
        await self._client.eval(  # pyright: ignore[reportGeneralTypeIssues, reportUnknownMemberType]
            _TOUCH_SCRIPT, 1, self._key(token_hash), repr(_aware(when).timestamp()), repr(_aware(seen).timestamp())
        )

    async def close(self) -> None:
        await self._client.aclose()


def store() -> SessionStore:
    """The installed session store (the `views` feature with `auth`)."""
    runtime = get_hooks().views
    if runtime is None or runtime.sessions is None:
        from bast.errors import ConfigurationError

        raise ConfigurationError("cookie sign-in needs the 'views' and 'auth' features")
    return runtime.sessions


async def resolve(cookie: str | None, settings: Settings) -> Resolved:
    """Who a page request with session cookie `cookie` is from (the module docstring's rules). Runs its query in
    the current lookup (the page door's shared caller lookup)."""
    if cookie is None:
        return ANONYMOUS_VISITOR
    if not is_secret_shape(cookie):
        return Resolved(Caller(), clear_cookie=True)
    token_hash = hash_id(cookie)
    organizations = "organizations" in get_hooks().features
    async with lookup("views.session"):
        loaded = await store().load(token_hash, organizations)
    if loaded is None:
        return Resolved(Caller(), clear_cookie=True)
    record, account, roles = loaded
    now = utcnow()
    if (
        account is None
        or record.expired(now, settings.session_idle_timeout)
        or not account.live
        or account.generation != record.generation
        or (settings.email_verification == "required" and account.email_verified is False)
    ):
        return Resolved(Caller(), ended=token_hash, clear_cookie=True)
    if organizations and record.organization_id is not None and roles and get_hooks().membership_check is not None:
        from bast.organizations.request import allowed_role

        async with lookup("views.session"):
            role = await allowed_role(record.user_id, record.organization_id, roles[0])
        roles = [] if role is None else [role]
    actor = Actor(type="user", id=str(record.user_id), roles=frozenset(roles))
    organization_id = record.organization_id if organizations and roles else None
    user = SignedInUser(id=record.user_id, email=account.email, name=account.name)
    if organizations and record.organization_id is not None and not roles:
        actor = Actor(type="user", id=str(record.user_id))  # no longer a member: signed in, in no organization
    return Resolved(Caller(actor, organization_id), user=user, session=record)


async def after_request(resolved: Resolved, settings: Settings) -> None:
    """Housekeeping once a page request is answered, each in a short transaction of its own: delete the session it
    found ended, or write the live session's last-seen time when it is stale (at most once a `TOUCH_EVERY`)."""
    if resolved.ended is not None:
        async with context(actor=_ACTOR, org=None, label="views.session_ended"):
            await store().delete(resolved.ended)
        return
    session = resolved.session
    if session is not None and session.needs_touch(utcnow(), settings.session_idle_timeout):
        async with context(actor=_ACTOR, org=None, label="views.session_seen"):
            await store().touch(session.token_hash, utcnow(), session.last_seen_at)


def remembered_lifetime(settings: Settings) -> int:
    """Seconds a remembered cookie session lasts: `REMEMBER_SESSION_MAX_AGE`, or `SESSION_ABSOLUTE_TIMEOUT` unset."""
    return settings.remember_session_max_age or settings.session_absolute_timeout


def new_record(
    user_id: int,
    generation: int,
    organization_id: int | None,
    settings: Settings,
    *,
    remember: bool = False,
    expires_at: datetime | None = None,
) -> tuple[str, SessionRecord]:
    """A new session id and the record the server keeps of it: it ends `SESSION_ABSOLUTE_TIMEOUT` from now, after
    `SESSION_IDLE_TIMEOUT` unused; with `remember`, `remembered_lifetime` from now (or at `expires_at`, the expiry of
    the remembered session it replaces), with no idle timeout."""
    session_id = new_secret()
    now = utcnow()
    if remember and expires_at is not None:
        ends = expires_at
    else:
        ends = now + timedelta(seconds=remembered_lifetime(settings) if remember else settings.session_absolute_timeout)
    record = SessionRecord(
        token_hash=hash_id(session_id),
        user_id=user_id,
        generation=generation,
        organization_id=organization_id,
        csrf_secret=new_secret(),
        last_seen_at=now,
        expires_at=ends,
        remembered=remember,
    )
    return session_id, record


async def purge(settings: Settings) -> int:
    """Delete every ended session (past its expiry or idle timeout) from the installed store; how many. A session
    ends on its own when presented; this removes those of browsers that never come back (`panther sessions:purge`)."""
    async with context(actor=_ACTOR, org=None, label="views.sessions_purge"):
        return await store().purge(utcnow(), settings.session_idle_timeout)
