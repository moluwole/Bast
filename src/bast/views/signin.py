"""The cookie sign-in's routes and actions (the `views` feature with `auth`).

| Route | Runs | Then |
|---|---|---|
| `GET SIGN_IN_PATH` | renders `bast/sign_in.html` | |
| `POST SIGN_IN_PATH` | `sign_in` | a new session, its cookie set, 303 to `next` (a path on this site) or `/` |
| `POST /sign-out` | `sign_out` | the session deleted, its cookie cleared, 303 to the sign-in page |
| `POST /sign-out-everywhere` | `sign_out_everywhere` | every session and token of the account ended, 303 to the sign-in page |
| `GET /change-password` | renders `bast/change_password.html` | |
| `POST /change-password` | `change_password`, then `renew_session` | every session and token ended; a new session for this browser |
| `POST /organization` | `switch_organization` (with `organizations`) | membership checked, a new session in that organization |

`sign_in`, `sign_out`, `renew_session` and `switch_organization` are internal actions: no door serves them, only
these routes run them, through the pipeline (`via="page"`), so each run is rate-limited and audited like any action
(`sign_in` with `login`'s limits and counters). `sign_in` checks the password exactly as `Login` does
(`bast.auth.actions.signed_in_user`), through the hooks of the app's `Login` override when it has one: the same
answers, the same timing.

**No fixation.** Every route that starts a session makes a new id and deletes the one the browser presented; an id is
only ever read from the session cookie, never from a URL or a form. The new session gets a new CSRF secret, and the
anonymous CSRF cookie is cleared.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Final, cast
from urllib.parse import urlencode

from pydantic import Field

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import Password, generation_of, locked_user, login_flow, signed_in_user, user_id_of
from bast.auth.models import account_live
from bast.errors import InvalidInput, PolicyDenied, Unauthenticated
from bast.hooks import get_hooks
from bast.models.query import BIGINT_MAX
from bast.settings import get_settings
from bast.views import sessions as session_clock
from bast.views.cookies import cookie_header, hash_id
from bast.views.models import BrowserSession as BrowserSession  # registers the session model with `auth`
from bast.views.pages import Page, PageSpec, Redirect, Rendered, local_path
from bast.views.sessions import new_record, remembered_lifetime, store

SIGN_OUT_PATH: Final = "/sign-out"
SIGN_OUT_EVERYWHERE_PATH: Final = "/sign-out-everywhere"
CHANGE_PASSWORD_PATH: Final = "/change-password"
ORGANIZATION_PATH: Final = "/organization"
SIGN_IN_TEMPLATE: Final = "bast/sign_in.html"
CHANGE_PASSWORD_TEMPLATE: Final = "bast/change_password.html"

SessionHash = Annotated[str | None, Field(default=None, max_length=64)]
"""The sha256 hex of the session the browser presented (redacted from the audit log by its name)."""


@dataclass(frozen=True)
class StartedSession:
    """A session just stored: its id goes into the cookie, and nowhere else."""

    session_id: str
    max_age: int | None = None
    """For a remembered sign-in, the seconds its persistent cookie lasts; None: a cookie that ends with the browser."""


# --- actions -----------------------------------------------------------------------------------------------------


def _calling_user(ctx: Context) -> int:
    user_id = user_id_of(ctx.actor)
    if user_id is None:
        raise PolicyDenied("Only a signed-in user can do this")
    return user_id


async def _start(
    ctx: Context,
    user_id: int,
    organization_id: int | None,
    replaced: str | None,
    *,
    remember: bool = False,
    carry: bool = False,
) -> StartedSession:
    """Store a new session for the locked user `user_id` in `organization_id`, deleting `replaced` and the user's
    ended sessions; in the current action's transaction. With `remember`, the session lasts `remembered_lifetime`
    and its cookie persists that long. With `carry` (a renewal or a switch, never a sign-in), a remembered `replaced`
    session of the same user is carried over: the new one is remembered too and keeps its expiry, its cookie
    persisting for the seconds left, so neither extends a sign-in."""
    user = await locked_user(ctx, user_id)
    if user is None or not account_live(user):
        raise Unauthenticated("Invalid email or password")
    settings = get_settings()
    sessions = store()
    now = session_clock.utcnow()
    keeps: datetime | None = None
    if replaced is not None and carry:
        old = await sessions.load(replaced, "organizations" in get_hooks().features)
        if old is not None and old[0].user_id == user_id and old[0].remembered:
            keeps = _aware(old[0].expires_at)
            if keeps <= now:
                raise Unauthenticated("Your session has ended; sign in again")
            remember = True
    if replaced is not None:
        await sessions.delete(replaced)
    await sessions.delete_stale(user_id, now, settings.session_idle_timeout, generation_of(user))
    session_id, record = new_record(
        user_id, generation_of(user), organization_id, settings, remember=remember, expires_at=keeps
    )
    await sessions.create(record)
    if not remember:
        return StartedSession(session_id, None)
    if keeps is None:
        return StartedSession(session_id, remembered_lifetime(settings))
    return StartedSession(session_id, max(1, math.ceil((keeps - now).total_seconds())))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _only_organization(user_id: int) -> int | None:
    """The user's organization when they have exactly one active membership of a live organization the app's
    membership check allows (pages act in it from sign-in); else None."""
    if "organizations" not in get_hooks().features:
        return None
    from bast.organizations.request import allowed_role, live_memberships

    if get_hooks().membership_check is None:
        memberships = await live_memberships(user_id, limit=2)
        return memberships[0].organization_id if len(memberships) == 1 else None
    # A membership the app's check refuses counts as none, as on every door: ask about each until two pass.
    allowed: list[int] = []
    for membership in await live_memberships(user_id):
        if await allowed_role(user_id, membership.organization_id, membership.role) is not None:
            allowed.append(membership.organization_id)
            if len(allowed) == 2:
                break
    return allowed[0] if len(allowed) == 1 else None


class SignIn(Action):
    """Sign a browser in with email and password (the cookie sign-in)."""

    policy = "public"
    requires = ("auth", "views")
    internal = True

    async def handle(
        self,
        ctx: Context,
        email: Annotated[str, Field(max_length=320)],
        password: Password,
        replaced_session: SessionHash,
        remember: bool = False,
    ) -> StartedSession:
        views = get_hooks().views
        user = await signed_in_user(ctx, email, password, login_flow(views.login if views is not None else None))
        return await _start(ctx, user.id, await _only_organization(user.id), replaced_session, remember=remember)


class SignOut(Action):
    """Sign a browser out: its session ends on the server. Succeeds whether or not the session was live."""

    policy = "public"
    requires = ("auth", "views")
    internal = True

    async def handle(self, ctx: Context, session_hash: SessionHash) -> dict[str, Any]:
        if session_hash is not None:
            await store().delete(session_hash)
        return {"ok": True}


class RenewSession(Action):
    """Give the signed-in browser a new session in the same organization (after its password changed, which ended
    every session)."""

    policy = "authenticated"
    requires = ("auth", "views")
    internal = True

    async def handle(
        self, ctx: Context, replaced_session: SessionHash, organization: Annotated[int | None, Field(default=None, ge=1, le=BIGINT_MAX)]
    ) -> StartedSession:
        return await _start(ctx, _calling_user(ctx), organization, replaced_session, carry=True)


class SwitchOrganization(Action):
    """Move the signed-in browser to another of the user's organizations: a new session acting in it."""

    policy = "authenticated"
    requires = ("auth", "views", "organizations")
    internal = True

    async def handle(
        self, ctx: Context, organization: Annotated[int, Field(ge=1, le=BIGINT_MAX)], replaced_session: SessionHash
    ) -> StartedSession:
        from bast.organizations.request import allowed_role, live_memberships

        user_id = _calling_user(ctx)
        found = await live_memberships(user_id, organization)
        if not found or await allowed_role(user_id, organization, found[0].role) is None:
            # Suspended, soft-deleted, of a soft-deleted organization, or refused: the same as no membership.
            raise PolicyDenied("You are not a member of this organization")
        return await _start(ctx, user_id, organization, replaced_session, carry=True)


OWN_ACTIONS: Final = ("sign_in", "sign_out", "renew_session", "switch_organization")
"""The internal actions only these routes run (the page door's own)."""


# --- the routes --------------------------------------------------------------------------------------------------


class BuiltinPage(Page):
    """The `Page` the feature's own routes get: it may run the door's own actions and set the session cookie."""

    @property
    def presented_session(self) -> str | None:
        """The hash of the session the browser presented, live or not (to delete when it is replaced)."""
        cookie = self._request.cookies.get(self._runtime.cookies.session)
        return None if cookie is None else hash_id(cookie)

    async def run_own(self, action: str, /, **inputs: Any) -> Any:
        return await self._run(self._door.find(action, builtin=True), inputs, _as_is)

    def start(self, started: StartedSession) -> None:
        """Set the new session's cookie, and clear the anonymous CSRF cookie."""
        cookies = self._runtime.cookies
        self._state.cookies.append(
            cookie_header(cookies.session, started.session_id, secure=cookies.secure, max_age=started.max_age)
        )
        self._state.cookies.append(cookie_header(cookies.csrf, "", secure=cookies.secure, clear=True))
        self._state.signed_in = True

    def end(self) -> None:
        """Clear the session cookie."""
        cookies = self._runtime.cookies
        self._state.cookies.append(cookie_header(cookies.session, "", secure=cookies.secure, clear=True))

    def next_path(self, value: str | None) -> str:
        """`value` if it is a path on this site, else `/` (no open redirect)."""
        return local_path(value) or "/"


def _as_is(value: Any) -> Any:
    """The door's own actions' results, unconverted (a `StartedSession` goes to the cookie, not to a template)."""
    return value


def _sign_in_redirect() -> Redirect:
    return Redirect(get_settings().sign_in_path)


def _builtin_page(page: Page) -> BuiltinPage:
    assert isinstance(page, BuiltinPage)
    return page


async def sign_in_form(page: Page) -> Rendered | Redirect:
    own = _builtin_page(page)
    target = own.next_path(page.query.get("next"))
    if page.user is not None:
        return Redirect(target)
    return await page.render(SIGN_IN_TEMPLATE, next=target, email="", error=None)


async def sign_in(page: Page) -> Rendered | Redirect:
    own = _builtin_page(page)
    target = own.next_path(page.form.get("next"))
    email = page.form.get("email", "")
    try:
        started = await own.run_own(
            "sign_in",
            email=email,
            password=page.form.get("password", ""),
            replaced_session=own.presented_session,
            remember=page.form.get("remember") in ("on", "true", "1"),
        )
    except (Unauthenticated, PolicyDenied, InvalidInput) as exc:
        message = "Enter your email and password" if isinstance(exc, InvalidInput) else exc.message
        return await page.render(SIGN_IN_TEMPLATE, status=exc.status, next=target, email=email, error=message)
    own.start(started)
    return Redirect(target)


async def sign_out(page: Page) -> Redirect:
    own = _builtin_page(page)
    await own.run_own("sign_out", session_hash=own.presented_session)
    own.end()
    return _sign_in_redirect()


async def sign_out_everywhere(page: Page) -> Redirect:
    own = _builtin_page(page)
    await page.run("sign_out_everywhere")
    own.end()
    return _sign_in_redirect()


async def change_password_form(page: Page) -> Rendered | Redirect:
    if page.user is None:
        return Redirect(f"{get_settings().sign_in_path}?{urlencode({'next': CHANGE_PASSWORD_PATH})}")
    return await page.render(CHANGE_PASSWORD_TEMPLATE, error=None, done=False)


async def change_password(page: Page) -> Rendered | Redirect:
    own = _builtin_page(page)
    try:
        await page.run(
            "change_password",
            current_password=page.form.get("current_password", ""),
            new_password=page.form.get("new_password", ""),
        )
    except InvalidInput as exc:
        return await page.render(CHANGE_PASSWORD_TEMPLATE, status=422, error=_input_message(exc), done=False)
    started = await own.run_own(
        "renew_session", replaced_session=own.presented_session, organization=page.organization_id
    )
    own.start(started)
    return await page.render(CHANGE_PASSWORD_TEMPLATE, error=None, done=True)


async def switch_organization(page: Page) -> Redirect:
    own = _builtin_page(page)
    raw = page.form.get("organization", "")
    started = await own.run_own("switch_organization", organization=raw, replaced_session=own.presented_session)
    own.start(started)
    return Redirect(own.next_path(page.form.get("next")))


def _input_message(exc: InvalidInput) -> str:
    """A readable message for a refused change-password form: a password-policy refusal names each rule it failed."""
    details: Any = getattr(exc, "details", None)
    reasons: Any = cast("dict[str, Any]", details).get("new_password") if isinstance(details, dict) else None
    if isinstance(reasons, list) and reasons:
        return f"{exc.message}: {'; '.join(str(reason) for reason in reasons)}."  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if exc.message and exc.message != InvalidInput.default_message:
        return exc.message
    if isinstance(details, list) and details:
        first: Any = details[0]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(first, dict):
            msg: Any = first.get("msg")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(msg, str):
                return msg
    return "Check the form and try again"


def routes(features: frozenset[str]) -> list[PageSpec]:
    """The built-in routes (the `views` feature with `auth`), for the app being built with `features`."""
    settings = get_settings()
    specs = [
        PageSpec(settings.sign_in_path, "GET", sign_in_form, builtin=True),
        PageSpec(settings.sign_in_path, "POST", sign_in, builtin=True),
        PageSpec(SIGN_OUT_PATH, "POST", sign_out, builtin=True),
        PageSpec(SIGN_OUT_EVERYWHERE_PATH, "POST", sign_out_everywhere, builtin=True),
        PageSpec(CHANGE_PASSWORD_PATH, "GET", change_password_form, builtin=True),
        PageSpec(CHANGE_PASSWORD_PATH, "POST", change_password, builtin=True),
    ]
    if "organizations" in features:
        specs.append(PageSpec(ORGANIZATION_PATH, "POST", switch_organization, builtin=True))
    return specs
