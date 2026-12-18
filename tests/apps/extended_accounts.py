"""An app that extends Bast's own models (tests/test_model_extensions_doors.py, ticket 17tnw2bu3a4), built with
`auth`, `organizations`, `mail`, `mcp` and `realtime`, and `model_extensions=EXTENSIONS`.

- `AccountFields` (on User): `is_test`, `nickname` and a hidden `secret_note`.
- `OrgFields` (on Organization): `onboarding_step`, checked to be at least 0, and a nullable `created_by`.
- `MemberFields` (on Membership): `all_locations`, and a nullable `region`, a global `XaRegion`.
- `InviteFields` (on Invitation, 17tnw2bux86): `all_locations`, and a hidden `access_note`.
- `XaMembershipZone` and `XaInvitationZone`, the documented many-to-many pattern: tenant models linking a
  membership, or an invitation, and a tenant `XaZone`, each with a unique pair.
- `me_user`, `my_membership`, `test_users` (the test accounts among the caller's organization's members) and
  `org_invitations` (the caller's organization's invitations), tools any signed-in user may call, which read the
  extension fields.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Check, Context, Index, Model, field, policy
from bast._context import Actor
from bast.auth.models import User
from bast.errors import NotFound
from bast.organizations.models import Invitation, Membership, Organization


class XaRegion(Model):
    name: str = field(max_length=40)

    class Meta:
        global_model = True


class XaZone(Model):  # a tenant model
    name: str = field(max_length=40)


class AccountFields(Model, abstract=True):
    is_test: bool = False
    nickname: str | None = field(default=None, max_length=40)
    secret_note: str | None = field(default=None, hidden=True)


class OrgFields(Model, abstract=True):
    onboarding_step: int = 0
    created_by: User | None = field(on_delete="set_null")

    class Meta:
        checks = [Check("onboarding_step >= 0", name="onboarding_step_positive")]


class MemberFields(Model, abstract=True):
    all_locations: bool = True
    region: XaRegion | None = field(on_delete="set_null")


class InviteFields(Model, abstract=True):
    all_locations: bool = True
    access_note: str | None = field(default=None, hidden=True, max_length=64)


class XaMembershipZone(Model):
    membership: Membership
    zone: XaZone

    class Meta:
        requires = ("organizations",)  # Membership's feature: the app is also built without it
        indexes = [Index("membership_id", "zone_id", unique=True)]


class XaInvitationZone(Model):
    invitation: Invitation
    zone: XaZone

    class Meta:
        requires = ("organizations",)
        indexes = [Index("invitation_id", "zone_id", unique=True)]


EXTENSIONS: dict[type[Model], type[Model]] = {
    User: AccountFields,
    Organization: OrgFields,
    Membership: MemberFields,
    Invitation: InviteFields,
}


@policy("xa.user")
def _any_user(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


def _caller_id(ctx: Context) -> int:
    assert ctx.actor.id is not None
    return int(ctx.actor.id)


class MeUser(Action):
    """The calling user."""

    policy = "xa.user"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> User:
        return await User.find_or_fail(_caller_id(ctx))


class MyMembership(Action):
    """The calling user's membership in the current organization."""

    policy = "xa.user"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Membership:
        found = await Membership.where(user_id=_caller_id(ctx), organization_id=ctx.organization_id).first()
        if found is None:
            raise NotFound("Membership not found")
        return found


class TestUsers(Action):
    """The members of the caller's organization marked as test accounts, oldest first. User is shared by every
    organization, so its query is not scoped: the action keeps to the organization's members itself."""

    policy = "xa.user"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> list[User]:
        members = await Membership.where(organization_id=ctx.organization_id).get()
        member_ids = [member.user_id for member in members]
        return await User.query().where(id__in=member_ids, is_test=True).order_by("id").get()


class OrgInvitations(Action):
    """The invitations of the caller's organization, oldest first. Invitation is a global model, so its query is
    not scoped: the action keeps to the caller's organization itself."""

    policy = "xa.user"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> list[Invitation]:
        return await Invitation.where(organization_id=ctx.organization_id).order_by("id").get()
