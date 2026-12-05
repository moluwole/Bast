"""Helpers the notes tests share: who signs up, and what they write."""

from bast.organizations.models import Organization
from bast.testing import TestClient

PASSWORD = "correct horse battery"


# --8<-- [start:sign-up]
async def sign_up(client: TestClient, email: str, organization: str) -> tuple[TestClient, Organization]:
    """A user who owns a new organization, and a view of the client that calls as them."""
    org = await client.orgs.create(organization)
    user = await client.users.create(email=email, name=email.split("@")[0], password=PASSWORD, org=org, role="owner")
    return client.as_user(user, org), org
# --8<-- [end:sign-up]


async def make_note(who: TestClient, title: str = "Plan the week") -> int:
    notebook = (await who.call("create_notebook", {"name": "Work"})).ok()
    note = (await who.call("create_note", {"notebook_id": notebook["id"], "title": title, "body": "Mon: write docs"})).ok()
    return note["id"]
