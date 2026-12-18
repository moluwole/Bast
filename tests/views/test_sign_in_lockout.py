"""The cookie sign-in counts against the sign-in lockout as `Login` does (design 17tnw2buww3, 4.1): the same
subject, so wrong passwords on the page lock out `Login` too, and a locked page answers 429 with `Retry-After`."""

from pathlib import Path
from typing import Any

from pydantic import SecretStr

from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.views.support import FEATURES, browser, built_app, make_world, session_cookie, sign_in

LOCKOUT: dict[str, Any] = {"login_lockout_attempts": 3, "rate_limit_store": "memory", "app_key": SecretStr("v" * 40)}


async def test_wrong_passwords_on_the_page_lock_the_page_and_login(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, features=(*FEATURES, "rate_limits"), **LOCKOUT):
        await make_world()
        async with browser(app) as page:
            for _ in range(3):
                assert (await sign_in(page, "solo@x.io", "not the password")).status_code == 401
            locked = await sign_in(page, "solo@x.io")
            assert locked.status_code == 429
            assert 1 <= int(locked.headers["retry-after"]) <= 900
            assert session_cookie(page) is None
            refused = await page.post("/api/auth/login", json={"email": "solo@x.io", "password": "correct horse battery"})
            assert refused.status_code == 429 and refused.json()["error"]["code"] == "login_locked"
