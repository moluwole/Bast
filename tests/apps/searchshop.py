"""A small app with the `search` feature on: a `Customer`, a searchable tenant `Contract` (with a
hidden field, and a policy scope hiding drafts from non-managers) and a searchable global `Article`.

It declares its models itself, so it is built with the `fresh_process` fixture: importing it again registers the
models and the scope inside that test's registry snapshot.
"""

from typing import Literal

from bast import Model, field
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope
from tests.conftest import ALL_FEATURES

FEATURES = (*ALL_FEATURES, "search")


class Customer(Model):
    name: str
    organization_id: int  # typing-only declaration of the generated tenant column


class Contract(Model):
    title: str
    body: str | None = None
    status: Literal["draft", "open", "signed"] = "open"
    customer: Customer
    customer_id: int  # typing-only declaration of the generated foreign key column
    internal_note: str | None = field(default=None, hidden=True)
    organization_id: int  # typing-only declaration of the generated tenant column

    class Meta:
        search = {"text": {"title": 3, "body": 1}, "filters": ["status", "customer"], "facets": ["status"]}


class Article(Model):
    title: str
    body: str | None = None

    class Meta:
        global_model = True
        search = {"text": ["title", "body"]}


@scope(Contract)
def drafts_for_managers(actor: Actor, query: Query[Contract]) -> Query[Contract]:
    """Only managers see draft contracts."""
    if actor.has_role("manager"):
        return query
    return query.where(status__in=["open", "signed"])
