"""A tenant model that belongs to an invitation (an app's sibling table, as design 17tnw2buww3's
`InvitationWarehouse`): what the invitation hook tests write and read with `invitation_rows`."""

from bast import Model
from bast.organizations.models import Invitation


class InvitationNote(Model):
    """A note an app keeps beside an invitation, in the invitation's organization."""

    invitation: Invitation
    invitation_id: int
    text: str
    organization_id: int

    class Meta:
        requires = ("organizations",)  # mapped only in apps with invitations: other tests' apps never see it
