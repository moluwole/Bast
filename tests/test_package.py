def test_version() -> None:
    import bast

    assert bast.__version__ == "2.0.0.dev0"


def test_public_api_types_an_app_needs() -> None:
    """An app's policies and scopes are typed with `Actor` and `Query`, and list actions return a
    `Page`: all importable from `bast` itself (the reference shop uses nothing else)."""
    import bast
    from bast._context import Actor
    from bast.models.query import Page, Query

    assert (bast.Actor, bast.Query, bast.Page) == (Actor, Query, Page)
    assert {"Actor", "Query", "Page"} <= set(bast.__all__)
