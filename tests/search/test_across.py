"""`search()` across models: each model is searched through `Model.search` (so scoped as `list` is) and the hits
are merged by reciprocal rank fusion."""

import subprocess
import sys
from typing import Any

import pytest

from bast import Bast
from bast._context import Actor, context, current_context, system
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.search.across import CrossHit, SearchResults
from bast.search.across import search as search_across
from bast.testing.search import wait_for_full_text
from tests.search.test_search_database import make_contract, make_org, shop

SYSTEM = system("test")
CLERK = Actor(type="user", id="clerk", roles=frozenset({"clerk"}))


async def make_article(title: str, body: str | None = None) -> int:
    async with context(actor=SYSTEM, org=None):
        article = shop().Article(title=title, body=body)
        await article.save()
        return article.id


async def across(actor: Actor, org: int | None, q: str, **options: Any) -> SearchResults:
    async with context(actor=actor, org=org):
        await wait_for_full_text(current_context().session)
        return await search_across(q, **options)


async def test_merges_two_models(searchshop: Bast) -> None:
    org = await make_org("acme")
    contract = await make_contract(org, "Late fee", "waived")
    article = await make_article("Late fee", "explained")
    results = await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Article])
    assert all(isinstance(hit, CrossHit) for hit in results.hits)
    assert [(hit.model, hit.record.id) for hit in results.hits] == [("Contract", contract), ("Article", article)]
    # Both are first in their model: 1 / (60 + 1) each, the tie going to the model listed first.
    assert [hit.score for hit in results.hits] == pytest.approx([1 / 61, 1 / 61])
    assert (results.hits[0].source, results.hits[0].passage) == ("", 0)
    assert [results.hits[0].snippet[s:e].lower() for s, e in results.hits[0].matches] == ["late", "fee"]
    reversed_order = await across(CLERK, org, "late fee", in_=[shop().Article, shop().Contract])
    assert [hit.model for hit in reversed_order.hits] == ["Article", "Contract"]


async def test_rank_fusion_orders_by_summed_reciprocal_rank(searchshop: Bast) -> None:
    org = await make_org("acme")
    top_contract = await make_contract(org, "Late fee schedule", "terms")
    second_contract = await make_contract(org, "Terms", "a late fee applies")
    top_article = await make_article("Late fee notes", "x")
    results = await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Article])
    assert [(hit.model, hit.record.id) for hit in results.hits] == [
        ("Contract", top_contract),
        ("Article", top_article),
        ("Contract", second_contract),
    ]
    assert [hit.score for hit in results.hits] == pytest.approx([1 / 61, 1 / 61, 1 / 62])


async def test_each_model_scoped(searchshop: Bast) -> None:
    org = await make_org("acme")
    other = await make_org("globex")
    visible = await make_contract(org, "Late fee", "waived", status="signed")
    await make_contract(org, "Late fee", "waived", status="draft")  # hidden from non-managers by the policy scope
    await make_contract(other, "Late fee", "waived", status="signed")
    results = await across(CLERK, org, "late fee", in_=[shop().Contract])
    assert [hit.record.id for hit in results.hits] == [visible]


async def test_limit(searchshop: Bast) -> None:
    org = await make_org("acme")
    for n in range(3):
        await make_contract(org, f"Late fee {n}", "waived")
        await make_article(f"Late fee {n}", "x")
    results = await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Article], limit=4)
    assert len(results.hits) == 4
    first_only = await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Article], limit=1)
    assert [hit.model for hit in first_only.hits] == ["Contract"]


async def test_outside_context_raises(searchshop: Bast) -> None:
    with pytest.raises(MissingContextError):
        await search_across("late fee", in_=[shop().Contract])


async def test_unsearchable_model_refused(searchshop: Bast) -> None:
    org = await make_org("acme")
    with pytest.raises(ConfigurationError, match="Customer is not searchable"):
        await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Customer])


POSITIVE = {"limit": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}


@pytest.mark.parametrize(
    ("options", "details"),
    [
        ({"in_": []}, {"in_": [{"code": "no_models", "message": "Name at least one model"}]}),
        ({"limit": 0}, POSITIVE),
        ({"limit": -1}, POSITIVE),
        ({"limit": 10_000}, {"limit": [{"code": "above_maximum", "message": "At most 100"}]}),
        ({"per": "passage"}, {"per": [{"code": "not_supported", "message": "Not yet available"}]}),
        ({"per": "nonsense"}, {"per": [{"code": "invalid_choice", "message": 'Must be "record"'}]}),
    ],
)
async def test_bad_arguments_refused_before_any_query(searchshop: Bast, options: dict[str, Any], details: dict[str, Any]) -> None:
    org = await make_org("acme")
    arguments: dict[str, Any] = {"in_": [shop().Contract], **options}
    with pytest.raises(InvalidInput) as refused:
        await across(CLERK, org, "late fee", **arguments)
    assert refused.value.details == details


async def test_passage_mode_arrives_with_documents(searchshop: Bast) -> None:
    org = await make_org("acme")
    with pytest.raises(InvalidInput, match="arrives with documents"):
        await across(CLERK, org, "late fee", in_=[shop().Contract], per="passage")


async def test_query_errors_surface_as_they_are(searchshop: Bast) -> None:
    org = await make_org("acme")
    with pytest.raises(InvalidInput):
        await across(CLERK, org, "!!!", in_=[shop().Contract, shop().Article])


@pytest.mark.parametrize("first", ["import bast.search.tables\nimport bast", "import bast\nimport bast.search.tables", "import bast"])
async def test_search_is_imported_from_bast_search(first: str) -> None:
    """`from bast.search import search` is the coroutine function and `bast.search` stays the package, in any import order."""
    code = (
        f"{first}\nimport inspect, types, bast\nfrom bast.search import search\nimport bast.search as package\n"
        "assert inspect.iscoroutinefunction(search)\n"
        "assert isinstance(package, types.ModuleType) and package is bast.search\n"
        "assert callable(bast.search.runtime)\n"
        "assert 'search' not in bast.__all__"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


async def test_only_the_merged_hits_are_loaded_and_snippeted(searchshop: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Vera M4: each model is ranked for up to `limit` hits, but only the `limit` hits that survive the merge have
    their records loaded and their snippets cut, not every model's whole page."""
    import bast.search.database as database
    from bast.models.query import Query

    org = await make_org("acme")
    for n in range(4):
        await make_contract(org, f"Late fee {n}", "waived")
        await make_article(f"Late fee {n}", "x")
    snippets = 0
    loaded = 0
    cut, get = database.make_snippet, Query.get

    def counted_snippet(*args: Any, **kwargs: Any) -> Any:
        nonlocal snippets
        snippets += 1
        return cut(*args, **kwargs)

    async def counted_get(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal loaded
        records = await get(self, *args, **kwargs)
        loaded += len(records)
        return records

    monkeypatch.setattr(database, "make_snippet", counted_snippet)
    monkeypatch.setattr(Query, "get", counted_get)
    results = await across(CLERK, org, "late fee", in_=[shop().Contract, shop().Article], limit=3)
    assert [hit.model for hit in results.hits] == ["Contract", "Article", "Contract"]
    assert all(hit.snippet for hit in results.hits)
    assert (snippets, loaded) == (3, 3)
