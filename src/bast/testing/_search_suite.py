"""The model `bast.testing.search.DriverSuite` searches. Imported only by the app the suite builds, inside the
suite's own registry snapshot: it registers `SuiteNote` each time it is imported."""

from typing import Literal

from bast import Model


class SuiteNote(Model):
    title: str
    body: str | None = None
    status: Literal["draft", "open", "closed"] = "open"
    organization_id: int  # typing-only declaration of the generated tenant column

    class Meta:
        table = "bast_suite_notes"
        search = {"text": {"title": 3, "body": 1}, "filters": ["status"], "facets": ["status"]}
