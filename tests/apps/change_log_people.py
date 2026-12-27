"""An app whose global records are changed by people of several organizations, and whose history is read through every
door (tests/test_change_log_people.py)."""

from bast import Action, ChangeLogged, Context, OffsetPage, Page, field
from bast.auth import UserStamps
from bast.change_log import ChangeEntry


class Plan(UserStamps, ChangeLogged):
    name: str = field(max_length=40)

    class Meta:
        global_model = True


class Note(UserStamps, ChangeLogged):
    """An organization's own record."""

    name: str = field(max_length=40)


class Sheet(ChangeLogged):
    """A column named like a stamp that is none: the app's own data."""

    name: str = field(max_length=40)
    updated_by_id: int | None

    class Meta:
        global_model = True


class RenamePlan(Action):
    """Change a global record, in an organization or in none."""

    policy = "authenticated"
    needs_organization = False

    async def handle(self, ctx: Context, plan: Plan, name: str) -> str:
        plan.name = name
        await plan.save()
        return name


class _Read(Action, abstract=True):
    policy = "authenticated"
    mutates = False
    tool = True


class PlanHistory(_Read):
    """The entries, as they are."""

    tool = True

    async def handle(self, ctx: Context, plan: Plan) -> list[ChangeEntry]:
        return await ChangeEntry.for_record(plan).get()


class PlanHistoryEitherWay(PlanHistory):
    """The same, wanted without an organization too."""

    tool = True
    needs_organization = False


class PlanHistoryPublic(PlanHistory):
    """The same, for the public."""

    tool = True
    policy = "public"


class PlanHistoryPage(_Read):
    """A cursor page of them."""

    tool = True

    async def handle(self, ctx: Context, plan: Plan) -> Page[ChangeEntry]:
        return await ChangeEntry.for_record(plan).paginate(50)


class PlanHistoryNumbered(_Read):
    """A numbered page of them."""

    tool = True

    async def handle(self, ctx: Context, plan: Plan) -> OffsetPage[ChangeEntry]:
        return await ChangeEntry.for_record(plan).page(1, 50)
