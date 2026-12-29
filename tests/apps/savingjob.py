"""One job that saves a row, for tests of what a cancelled commit leaves (tests/jobs/test_cancelled_commit.py)."""

from bast import Context
from bast.auth import User
from bast.jobs import Job


class SaveUser(Job):
    """Save one user."""

    policy = "public"
    retries = 1
    backoff = 0
    timeout = 60.0

    async def handle(self, ctx: Context) -> None:
        await User(email="saved@example.com", password_hash="x", name="Saved").save()
        ctx.emit("user.saved", None)
