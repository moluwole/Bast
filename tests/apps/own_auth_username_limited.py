"""`own_auth_username` declaring its own rate limit (by `input:username`), so the built-in `input:email` limits
do not apply to it (tests/rate_limits/test_auth_switch_limits.py)."""

import asyncio
from typing import Any

from bast import Action, Context, RateLimit
from bast.auth import User
from bast.auth.actions import _issue_tokens  # pyright: ignore[reportPrivateUsage]
from bast.auth.passwords import verify_password
from bast.errors import Unauthenticated


class Login(Action):
    """Sign in by user name (the app's own check); the user name is the account's name."""

    policy = "public"
    rate_limits = (RateLimit("5/minute", by="input:username"),)
    path = "/auth/login"

    async def handle(self, ctx: Context, username: str, password: str) -> dict[str, Any]:
        user = await User.where(name=username).first()
        if user is None or not await asyncio.to_thread(verify_password, password, user.password_hash):
            raise Unauthenticated("Wrong user name or password")
        return {"by": "own_auth_username_limited", **await _issue_tokens(user)}
