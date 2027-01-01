"""An app's own `login` taking `username` and `password` (no `email`), as an app that signs in by user name would
have: it takes the name of Bast's built-in `login`, whose limits count by `input:email` (tests/rate_limits/
test_auth_switch_limits.py). Built with `auth_actions={"login": False}` and `fresh_process`."""

import asyncio
from typing import Any

from bast import Action, Context
from bast.auth import User
from bast.auth.actions import _issue_tokens  # pyright: ignore[reportPrivateUsage]
from bast.auth.passwords import verify_password
from bast.errors import Unauthenticated


class Login(Action):
    """Sign in by user name (the app's own check); the user name is the account's name."""

    policy = "public"
    path = "/auth/login"

    async def handle(self, ctx: Context, username: str, password: str) -> dict[str, Any]:
        user = await User.where(name=username).first()
        if user is None or not await asyncio.to_thread(verify_password, password, user.password_hash):
            raise Unauthenticated("Wrong user name or password")
        return {"by": "own_auth_username", **await _issue_tokens(user)}
