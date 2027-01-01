"""An app whose actions are called with no organization (tests/organizations/test_no_organization.py): a global model
(`Hue`), two of an organization's (`Swatch`, open to any signed-in user; `Palette`, to a role) and a global one whose
rows belong to an organization (`Locker`), with actions that reach them in every way."""

from typing import Any, ClassVar

from bast import Action, Context, HasMany, Job, Model, Query, Unauthenticated, field, policy, run_action, scope
from bast._context import Actor, context, system
from bast.actions import registry, spec_for
from bast.audit import AuditEntry
from bast.cache import Cached
from bast.change_log import ChangeEntry, record_event
from bast.errors import PolicyDenied
from bast.organizations.models import Membership
from bast.search import search
from bast.storage import disk


class Hue(Model):
    name: str = field(max_length=40)
    swatches: HasMany["Swatch"]

    class Meta:
        global_model = True
        expose = ["list", "get"]
        tools = ["list", "get"]


class Swatch(Model):
    text: str = field(max_length=80)
    hue: Hue | None
    hue_id: int | None

    class Meta:
        expose = ["list", "get", "create"]
        tools = ["list", "get", "create"]
        subscriptions = True
        search = {"text": {"text": 1}}


class Palette(Model):
    text: str = field(max_length=80)

    class Meta:
        expose = ["list", "get", "create", "delete"]
        tools = ["list", "get", "create", "delete"]


class Locker(Model):
    label: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True


class Badge(Model):
    """A global row that may point at an organization's."""

    label: str = field(max_length=40)
    swatch: Swatch | None
    swatch_id: int | None

    class Meta:
        global_model = True
        expose = ["list"]


class Vault(Model):
    """A global row the app asks its callers to sign in again for."""

    label: str = field(max_length=40)

    class Meta:
        global_model = True


class SignInFirst(PolicyDenied):
    """The app's own refusal."""

    code = "sign_in_first"


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


def _signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


def _member(actor: Actor, record: Any | None) -> bool:
    return actor.has_role("member") or actor.has_role("owner")


def _own_words(actor: Actor, record: Any | None) -> bool:
    raise SignInFirst("Ask the desk")


def _own_message(actor: Actor, record: Any | None) -> bool:
    raise PolicyDenied("The desk is closed")


for _op in ("list", "get", "create"):
    policy(f"swatches.{_op}")(_signed_in)
for _op in ("list", "get", "create", "delete"):
    policy(f"palettes.{_op}")(_member)
for _op in ("list", "get"):
    policy(f"hues.{_op}")(_anyone)
policy("badges.list")(_anyone)
policy("desk.member")(_member)
policy("desk.anyone")(_anyone)
policy("desk.own_error")(_own_words)
policy("desk.own_message")(_own_message)


@scope(Vault)
def _sign_in_again(actor: Actor, query: Query[Vault]) -> Query[Vault]:
    if actor.type == "system":
        return query
    raise Unauthenticated("Sign in again to open a vault")


class _Read(Action, abstract=True):
    policy = "authenticated"
    mutates = False
    tool = True


class CountSwatches(_Read):
    """Count an organization's rows."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class CountForMembers(_Read):
    """Count, for a role."""

    tool = True
    policy = "desk.member"

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class CountForAnyone(_Read):
    """Count, for anyone."""

    tool = True
    policy = "desk.anyone"

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class CountPublic(_Read):
    """Count, public."""

    tool = True
    policy = "public"

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class CountPublicNested(_Read):
    """Count through another action, public."""

    tool = True
    policy = "public"

    async def handle(self, ctx: Context) -> int:
        return await _nested(ctx, CountForAnyone)


class CountHues(_Read):
    """Count global rows."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await Hue.query().count()


class CountBoth(_Read):
    """Global and organization rows."""

    tool = True

    async def handle(self, ctx: Context) -> list[int]:
        return [await Hue.query().count(), await Swatch.query().count()]


class CountEitherWay(_Read):
    """Meant to run with and without an organization."""

    tool = True
    needs_organization = False

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class CountEitherWayNested(_Read):
    """Meant to run without one, through another action."""

    tool = True
    needs_organization = False

    async def handle(self, ctx: Context) -> int:
        return await _nested(ctx, CountSwatches)


class StaffOnly(_Read):
    """A policy that has nothing to do with organizations."""

    tool = True
    policy = "desk.member"
    needs_organization = False

    async def handle(self, ctx: Context) -> int:
        return 1


class NameOrganization(_Read):
    """Only reads `ctx.organization_id`, so says it needs one."""

    tool = True
    needs_organization = True

    async def handle(self, ctx: Context) -> int | None:
        return ctx.organization_id


class NameOrganizationForAnyone(_Read):
    """The same, open to anyone."""

    tool = True
    policy = "desk.anyone"
    needs_organization = True

    async def handle(self, ctx: Context) -> int | None:
        return ctx.organization_id


class ReadOrganization(_Read):
    """Only reads `ctx.organization_id`."""

    tool = True

    async def handle(self, ctx: Context) -> int | None:
        return ctx.organization_id


class CountNested(_Read):
    """Through another action."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await _nested(ctx, CountSwatches)


class NameNested(_Read):
    """Through one that needs an organization."""

    tool = True

    async def handle(self, ctx: Context) -> int | None:
        return await _nested(ctx, NameOrganization)


class CountInOwnContext(_Read):
    """In a context the action opens itself."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        async with context(actor=system("desk"), org=None):
            return await Swatch.query().count()


class CountCached(_Read):
    """A cached count."""

    tool = True
    cached: ClassVar[Cached | None] = Cached(ttl=600)

    async def handle(self, ctx: Context) -> int:
        return await Swatch.query().count()


class OpenLocker(_Read):
    """Takes a global record that belongs to an organization."""

    tool = True

    async def handle(self, ctx: Context, locker: Locker) -> str:
        return locker.label


class OpenAnyLocker(_Read):
    """Takes one of any organization's."""

    tool = True
    across_organizations = ("locker",)

    async def handle(self, ctx: Context, locker: Locker) -> str:
        return locker.label


class PeekSwatch(_Read):
    """Takes an organization's record, or none."""

    tool = True
    path = "/peek-swatch"

    async def handle(self, ctx: Context, swatch: Swatch | None = None) -> str:
        return "none" if swatch is None else swatch.text


class OwnError(_Read):
    """A policy with an error of its own."""

    tool = True
    policy = "desk.own_error"

    async def handle(self, ctx: Context) -> int:
        return 1


class OwnMessage(_Read):
    """A policy with a message of its own."""

    tool = True
    policy = "desk.own_message"

    async def handle(self, ctx: Context) -> int:
        return 1


class MyOrganizations(_Read):
    """The caller's organizations."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await Membership.where(user_id=int(ctx.actor.id or 0)).count()


class EitherWayHues(_Read):
    """Global rows, whose relations are empty without an organization."""

    tool = True
    needs_organization = False

    async def handle(self, ctx: Context) -> list[Hue]:
        return await Hue.query().get()


class ReadUnlinkedBadge(_Read):
    """The relation of a global row that points at nothing."""

    tool = True

    async def handle(self, ctx: Context) -> bool:
        return await Badge(label="free").related("swatch") is None


class CountAsSystem(_Read):
    """Through an action run as the system."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await run_action(spec_for(CountSwatches), {}, actor=system("desk"), organization_id=None, via="internal")


class ListAsSystem(_Read):
    """Through a generated action run as the system."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        page = await run_action(registry["list_swatches"], {}, actor=system("desk"), organization_id=None, via="internal")
        return len(page.items)


class CountAudit(_Read):
    """The organization's audit entries."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await AuditEntry.for_current_org().count()


class CountChanges(_Read):
    """The organization's change log entries."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return await ChangeEntry.for_current_org().count()


class ReadHistory(_Read):
    """A global record's change log entries, by action."""

    tool = True

    async def handle(self, ctx: Context, hue: Hue) -> list[str]:
        return [entry.action for entry in await ChangeEntry.for_record(hue).get()]


class ReadHistoryEitherWay(ReadHistory):
    """The same, wanted without an organization too."""

    tool = True
    needs_organization = False


class ReadHistoryPublic(ReadHistory):
    """The same, for the public."""

    tool = True
    policy = "public"


class ReadHistoryForAnyone(ReadHistory):
    """The same, behind a policy that lets anyone in."""

    tool = True
    policy = "desk.anyone"


class StoreFile(Action):
    """Keep a file, for anyone."""

    policy = "desk.anyone"
    tool = True

    async def handle(self, ctx: Context) -> str:
        await disk().put("a.txt", b"x")
        return "stored"


class OpenVault(Action):
    """Takes a record the app asks to sign in again for."""

    policy = "authenticated"

    async def handle(self, ctx: Context, vault: Vault) -> str:
        return vault.label


class PinBadge(Action):
    """Save a global row that points at an organization's."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> str:
        await Badge(label="b", swatch_id=1).save()
        return "pinned"


class RepinBadges(Action):
    """Point global rows at an organization's in one statement."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> int:
        return await Badge.query().update(swatch_id=1)


class WriteSwatch(Action):
    """Save a row."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> str:
        await Swatch(text="w").save()
        return "saved"


class RenamePalettes(Action):
    """Bulk update."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> int:
        return await Palette.query().update(text="b")


class FindSwatches(_Read):
    """Search an organization's records."""

    tool = True

    async def handle(self, ctx: Context) -> list[str]:
        return [hit.record.text for hit in (await Swatch.search("teal")).hits]


class FindAcross(_Read):
    """Search several models at once."""

    tool = True

    async def handle(self, ctx: Context) -> int:
        return len((await search("teal", in_=[Swatch])).hits)


class NoteEvent(Action):
    """Record a change log event about an organization's record."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> str:
        async with context(actor=system("desk"), org=1):
            swatch = await Swatch.query().first()
        await record_event("swatch.seen", swatch)
        return "recorded"


class QueueCount(Action):
    """Queue a job."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context) -> str:
        await CountJob.dispatch()
        return "queued"


class QueueHistory(Action):
    """Queue a job that reads a global record's entries."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context, hue: Hue) -> str:
        await HistoryJob.dispatch(hue_id=hue.id)
        return "queued"


HISTORY: list[tuple[str, int | None, list[str]]] = []


class HistoryJob(Job):
    """Read them, later."""

    policy = "authenticated"

    async def handle(self, ctx: Context, hue_id: int) -> None:
        entries = await ChangeEntry.for_record(await Hue.find_or_fail(hue_id)).get()
        HISTORY.append((ctx.actor.type, ctx.organization_id, [entry.action for entry in entries]))


COUNTED: list[tuple[str, int | None, int]] = []


class CountJob(Job):
    """Count, later."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> None:
        COUNTED.append((ctx.actor.type, ctx.organization_id, await Swatch.query().count()))


async def _nested(ctx: Context, action: type[Action]) -> Any:
    return await run_action(spec_for(action), {}, actor=ctx.actor, organization_id=ctx.organization_id, via="internal")
