"""A small app (`database`, `mcp`, `realtime`; no table used) whose mutation returns problems as `UserError`s in its
typed result: the same four fields with the same values on every door (tests/test_problems_doors.py).

- `create_thing` takes a `name`: `"taken"` answers `NAME_TAKEN` with its field and a retry, `"bare"` the same code
  with neither, `"slow"` Bast's shared `RATE_LIMITED`; any other name succeeds with no errors;
- `throttle` raises Bast's request-level `RateLimited` (`rate_limited`), which `ERROR_CODES` renames;
- `create_typo` builds a `UserError` by hand with a code no `ErrorCodes` class declares, which is refused, and so
  are `copy_typo` (a `UserError` copied with such a code by `model_copy`), `deprecated_copy_typo` (by Pydantic's
  deprecated `copy`) and `problem_typo` (a `Problem` with one);
- `nested` answers user errors in nested and optional positions: `list[UserError] | None`, `UserError | None`, and a
  list of models each holding a `list[UserError]`, filled when `filled` is true and null or empty otherwise.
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


class CopyTypo(Action):
    """Answer a user error copied with an undeclared code (`model_copy` skips validation): refused, never sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateThingPayload:
        [error] = user_errors([PROBLEMS["taken"]])
        return CreateThingPayload(name=None, errors=[error.model_copy(update={"code": "TYPO_BY_COPY"})])


class DeprecatedCopyTypo(Action):
    """Answer a user error copied with an undeclared code by Pydantic's deprecated `copy`: refused, never sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateThingPayload:
        [error] = user_errors([PROBLEMS["taken"]])
        return CreateThingPayload(name=None, errors=[error.copy(update={"code": "TYPO_BY_OLD_COPY"})])


class ProblemTypo(Action):
    """Answer a problem with an undeclared code: refused, never sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateThingPayload:
        return CreateThingPayload(name=None, errors=user_errors([Problem("TYPO_IN_PROBLEM", "Taken.")]))


class Line(BaseModel):
    """One line of a batch, and the problems with it."""

    sku: str
    errors: list[UserError]


class NestedPayload(BaseModel):
    """User errors in nested and optional positions."""

    maybe_errors: list[UserError] | None
    first_error: UserError | None
    lines: list[Line]


class Nested(Action):
    """Answer user errors in nested and optional positions: filled, or null and empty."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, filled: bool) -> NestedPayload:
        if not filled:
            return NestedPayload(maybe_errors=None, first_error=None, lines=[Line(sku="A-1", errors=[])])
        taken, bare, slow = user_errors([PROBLEMS["taken"], PROBLEMS["bare"], PROBLEMS["slow"]])
        return NestedPayload(
            maybe_errors=[taken, slow],
            first_error=bare,
            lines=[Line(sku="A-1", errors=[slow]), Line(sku="B-2", errors=[]), Line(sku="C-3", errors=[taken, bare])],
        )
