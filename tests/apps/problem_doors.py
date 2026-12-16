"""A small app (`database`, `mcp`, `realtime`; no table used) whose mutation returns problems as `UserError`s in its
typed result: the same four fields with the same values on every door (tests/test_problems_doors.py).

- `create_thing` takes a `name`: `"taken"` answers `NAME_TAKEN` with its field and a retry, `"bare"` the same code
  with neither, `"slow"` Bast's shared `RATE_LIMITED`; any other name succeeds with no errors;
- `throttle` raises Bast's request-level `RateLimited` (`rate_limited`), which `ERROR_CODES` renames;
- `create_typo` builds a `UserError` by hand with a code no `ErrorCodes` class declares, which is refused.
"""

from pydantic import BaseModel

import bast
from bast import Action, Context, Problem, UserError, user_errors
from bast.errors import RateLimited


class AppCode(bast.ErrorCodes):
    """The app's own codes, beside Bast's shared ones."""

    NAME_TAKEN = "NAME_TAKEN"


class CreateThingPayload(BaseModel):
    """A thing's name when it was made, and the problems that stopped it otherwise."""

    name: str | None
    errors: list[UserError]


PROBLEMS: dict[str, Problem] = {
    "taken": Problem(AppCode.NAME_TAKEN, "Taken.", field="name", retry_after_seconds=30),
    "bare": Problem(AppCode.NAME_TAKEN, "Taken."),
    "slow": Problem(AppCode.RATE_LIMITED, "Slow down.", retry_after_seconds=5),
}


class CreateThing(Action):
    """Make a thing, or answer why not."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: str) -> CreateThingPayload:
        problem = PROBLEMS.get(name)
        if problem is not None:
            return CreateThingPayload(name=None, errors=user_errors([problem]))
        return CreateThingPayload(name=name, errors=[])


class Throttle(Action):
    """Raise Bast's request-level `rate_limited`: the code `ERROR_CODES` renames, unlike a user error's."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateThingPayload:
        raise RateLimited(retry_after=5)


class CreateTypo(Action):
    """Answer a user error built by hand with an undeclared code: refused, never sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateThingPayload:
        problem = Problem(AppCode.NAME_TAKEN, "Taken.", field="name")
        error = UserError(code="TYPO", message=problem.message, field=problem.field)
        return CreateThingPayload(name=None, errors=[error])
