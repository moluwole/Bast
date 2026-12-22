"""The password-characters test app (tests/auth/test_password_characters_doors.py): auth with organizations, MCP and
the realtime door, and one public tool action, `set_passphrase`, that checks a password as an app's own action does
(`check_new_password`), so the refusal of a control character can be seen on every door, the tool door included
(the built-in `Register` is not a tool)."""

from typing import Any

from bast import Action, Context
from bast.auth import check_new_password
from bast.auth.actions import NewPassword


class SetPassphrase(Action):
    """Check a new passphrase against the password policy, and set nothing."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, passphrase: NewPassword) -> dict[str, Any]:
        await check_new_password(passphrase, None, field="passphrase")
        return {"ok": True}
