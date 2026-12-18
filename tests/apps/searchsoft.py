"""A small app with the `search` feature on and one searchable global soft-delete model, `Memo`
(tests/search/test_soft_delete_search.py).

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from bast import SoftDelete


class Memo(SoftDelete):
    title: str
    body: str | None = None

    class Meta:
        global_model = True
        search = {"text": ["title", "body"]}
