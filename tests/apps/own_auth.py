"""The own-auth test app (tests/auth/test_auth_actions_switch.py): an app with its own `register`, `login` and
`logout` (as Mayventory has), taking the names of Bast's built-ins, which it turns off with
`auth_actions={"login": False, "register": False, "logout": False}`. It keeps Bast's users, refresh tokens and
token verification: its `login` checks the password itself, then issues Bast's tokens.

Every answer carries `"by": "own_auth"`, so a test can tell the app's handler from Bast's.

- `register` (public) creates a `User`;
- `login` (public) answers access and refresh tokens for a right email and password, one refusal otherwise;
- `logout` (signed in) answers who signed out (it ends no session: the test only needs to see it run);
- `whoami` (signed in) answers the caller's user id.

It is built with the `fresh_process` fixture (its actions register at import).
"""

import asyncio
from typing import Any

from bast import Action, Context
from bast.auth import User, hash_password
from bast.auth.actions import _issue_tokens, locked_user  # pyright: ignore[reportPrivateUsage]
from bast.auth.passwords import verify_password
from bast.errors import Unauthenticated

BY = "own_auth"


class Register(Action):
    """Create an account (the app's own rules)."""

    policy = "public"
    path = "/auth/register"

    async def handle(self, ctx: Context, email: str, password: str, name: str) -> dict[str, Any]:
        password_hash = await asyncio.to_thread(hash_password, password)
        user = User(email=email.strip().lower(), password_hash=password_hash, name=name)
        await user.save()
        return {"by": BY, "user_id": user.id}


class Login(Action):
    """Sign in with email and password (the app's own check); answers Bast's tokens."""

    policy = "public"
    path = "/auth/login"

    async def handle(self, ctx: Context, email: str, password: str) -> dict[str, Any]:
        user = await User.where(email=email.strip().lower()).first()
        if user is None or not await asyncio.to_thread(verify_password, password, user.password_hash):
            raise Unauthenticated("Wrong email or password")
        locked = await locked_user(ctx, user.id)
        if locked is None:
            raise Unauthenticated("Wrong email or password")
        return {"by": BY, **await _issue_tokens(locked)}


class Logout(Action):
    """Sign out (the app's own)."""

    policy = "authenticated"
    path = "/auth/logout"

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"by": BY, "user_id": ctx.actor.id}


class Whoami(Action):
    """The caller's user id."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"by": BY, "user_id": ctx.actor.id}
