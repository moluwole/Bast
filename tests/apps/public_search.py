"""A searchable tenant `Deal` belonging to a `Buyer`, filtered and counted by its customer, for
tests/public_ids/test_search.py (built with the app-wide `public_ids`). It declares its models itself, so it is
built with the `fresh_process` fixture. Named apart from the other apps' models, which an
example imported in the same process may have declared."""

from typing import Literal

from bast import Model


class Buyer(Model):
    name: str
    organization_id: int  # typing-only declaration of the generated tenant column


class Deal(Model):
    title: str
    status: Literal["open", "signed"] = "open"
    customer: Buyer
    customer_id: int  # typing-only declaration of the generated foreign key column
    organization_id: int

    class Meta:
        search = {"text": ["title"], "filters": ["customer", "status"], "facets": ["customer", "status"]}
