"""`Model.search` on the app's own database (tests/apps/searchshop.py): scoped exactly as `list` is, by organization
first and then the policy's list scopes, for the hits, the records and the facet counts alike."""

from typing import Any

import pytest

from bast import Bast
from bast._dialects import MYSQL_FAMILY
from bast._context import Actor, context, current_context, system
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, InvalidInput
from bast.hooks import get_hooks
from bast.organizations import Organization
from bast.search.results import SearchHit, SearchPage, cursor_key, decode_cursor, encode_cursor
from bast.search.terms import parse_terms
from bast.testing.search import wait_for_full_text

SYSTEM = system("test")
CLERK = Actor(type="user", id="clerk", roles=frozenset({"clerk"}))
MANAGER = Actor(type="user", id="boss", roles=frozenset({"manager"}))


def shop() -> Any:
    """The searchshop module (imported by the app the `searchshop` fixture built)."""
    import tests.apps.searchshop as module

    return module


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def make_customer(org: int, name: str = "Ada") -> int:
    async with context(actor=SYSTEM, org=org):
        customer = shop().Customer(name=name)
        await customer.save()
        return customer.id


async def make_contract(org: int, title: str, body: str | None = None, *, customer: int | None = None, **fields: Any) -> int:
    customer_id = customer if customer is not None else await make_customer(org)
    async with context(actor=SYSTEM, org=org):
        contract = shop().Contract(title=title, body=body, customer_id=customer_id, **fields)
        await contract.save()
        return contract.id


async def search(actor: Actor, org: int | None, q: str, model: str = "Contract", **options: Any) -> SearchPage[Any]:
    async with context(actor=actor, org=org):
        await wait_for_full_text(current_context().session)
        return await getattr(shop(), model).search(q, **options)


def ids(page: SearchPage[Any]) -> list[int]:
    return [hit.record.id for hit in page.hits]


async def test_finds_and_ranks_by_weight(searchshop: Bast) -> None:
    org = await make_org("acme")
    in_body = await make_contract(org, "Payment terms", "a late fee applies to overdue invoices")
    in_title = await make_contract(org, "Late fee schedule", "payment terms for overdue invoices")
    await make_contract(org, "Office lease", "nothing about it")
    page = await search(CLERK, org, "late fee")
    assert ids(page) == [in_title, in_body]
    hit = page.hits[0]
    assert isinstance(hit, SearchHit)
    assert isinstance(hit.record, shop().Contract)
    assert hit.score > page.hits[1].score
    assert (hit.source, hit.passage, hit.passages) == ("", 0, ())
    assert [hit.snippet[start:end].lower() for start, end in hit.matches] == ["late", "fee"]
    assert page.facets == {}
    assert page.next_cursor is None


async def test_a_title_match_outranks_a_body_match_however_common_the_word_in_titles(searchshop: Bast) -> None:
    """The weight classes decide, not how rare a word is in each class: on MySQL and MariaDB each class's relevance
    has its own inverse document frequency (InnoDB, per FULLTEXT index), so a word in many titles and one body made
    the body match outrank the title matches until the ranking counted which classes matched first."""
    org = await make_org("acme")
    titled = [await make_contract(org, f"Late fee {name}", "terms") for name in ("schedule", "waiver", "notice")]
    in_body = await make_contract(org, "Terms", "a late fee applies")
    page = await search(CLERK, org, "late fee")
    assert set(ids(page)[:3]) == set(titled)
    assert ids(page)[3] == in_body


async def test_all_terms_must_match(searchshop: Bast) -> None:
    org = await make_org("acme")
    both = await make_contract(org, "Late fee", "waived")
    await make_contract(org, "Late delivery", "nothing")
    await make_contract(org, "Fee schedule", "nothing")
    assert ids(await search(CLERK, org, "late fee")) == [both]


async def test_phrase(searchshop: Bast) -> None:
    org = await make_org("acme")
    adjacent = await make_contract(org, "Billing", "a late fee was charged")
    await make_contract(org, "Billing", "the fee was late")
    assert ids(await search(CLERK, org, '"late fee"')) == [adjacent]


async def test_org_isolation(searchshop: Bast) -> None:
    acme = await make_org("acme")
    globex = await make_org("globex")
    ours = await make_contract(acme, "Late fee", "waived", status="signed")
    await make_contract(globex, "Late fee", "waived", status="signed")
    await make_contract(globex, "Late fee", "waived", status="open")
    page = await search(CLERK, acme, "late fee", facets=True)
    assert ids(page) == [ours]
    assert page.facets == {"status": {"signed": 1}}
    nobody = await search(CLERK, None, "late fee", facets=True)
    assert ids(nobody) == []
    assert nobody.facets == {"status": {}}


async def test_policy_scope_hides_from_hits_and_facets(searchshop: Bast) -> None:
    org = await make_org("acme")
    signed = await make_contract(org, "Late fee", "waived", status="signed")
    draft = await make_contract(org, "Late fee", "waived", status="draft")
    clerk = await search(CLERK, org, "late fee", facets=True)
    assert ids(clerk) == [signed]
    assert clerk.facets == {"status": {"signed": 1}}
    assert "draft" not in clerk.facets["status"]
    manager = await search(MANAGER, org, "late fee", facets=True)
    assert sorted(ids(manager)) == sorted([signed, draft])
    assert manager.facets == {"status": {"draft": 1, "signed": 1}}


async def test_system_actor_bypasses_scope_not_org(searchshop: Bast) -> None:
    acme = await make_org("acme")
    globex = await make_org("globex")
    draft = await make_contract(acme, "Late fee", "waived", status="draft")
    await make_contract(globex, "Late fee", "waived", status="draft")
    assert ids(await search(SYSTEM, acme, "late fee")) == [draft]


async def test_filters(searchshop: Bast) -> None:
    org = await make_org("acme")
    ada = await make_customer(org, "Ada")
    bob = await make_customer(org, "Bob")
    signed_ada = await make_contract(org, "Late fee", "waived", status="signed", customer=ada)
    open_ada = await make_contract(org, "Late fee", "waived", status="open", customer=ada)
    signed_bob = await make_contract(org, "Late fee", "waived", status="signed", customer=bob)
    assert sorted(ids(await search(CLERK, org, "late fee", status="signed"))) == sorted([signed_ada, signed_bob])
    assert sorted(ids(await search(CLERK, org, "late fee", customer=ada))) == sorted([signed_ada, open_ada])
    assert ids(await search(CLERK, org, "late fee", customer=str(bob), status="signed")) == [signed_bob]
    assert ids(await search(CLERK, org, "late fee", customer_id=bob)) == [signed_bob]
    # A filter never widens the policy's scope.
    await make_contract(org, "Late fee", "waived", status="draft", customer=ada)
    assert ids(await search(CLERK, org, "late fee", status="draft")) == []


async def test_undeclared_filter_refused(searchshop: Bast) -> None:
    org = await make_org("acme")
    await make_contract(org, "Late fee")
    with pytest.raises(InvalidInput) as refused:
        await search(CLERK, org, "late fee", title="Late fee")
    assert refused.value.details == {
        "title": [{"code": "unknown_filter", "message": "Not a search filter of Contract (filters: status, customer)"}]
    }
    with pytest.raises(InvalidInput) as hidden:
        await search(CLERK, org, "late fee", internal_note="x")
    assert "internal_note" in hidden.value.details
    with pytest.raises(InvalidInput) as bad_value:
        await search(CLERK, org, "late fee", customer="not a number")
    assert "customer" in bad_value.value.details  # the key the caller gave, not the column behind it
    with pytest.raises(InvalidInput) as bad_facet:
        await search(CLERK, org, "late fee", facets=["customer"])
    assert bad_facet.value.details == {
        "facets": [{"code": "unknown_facet", "message": "'customer' is not a facet of Contract (facets: status)"}]
    }


async def test_facet_counts(searchshop: Bast) -> None:
    org = await make_org("acme")
    for status in ("signed", "signed", "signed", "open"):
        await make_contract(org, "Late fee", "waived", status=status)
    await make_contract(org, "Office lease", "nothing", status="open")  # not matched: not counted
    page = await search(MANAGER, org, "late fee", facets=["status"])
    assert page.facets == {"status": {"signed": 3, "open": 1}}
    assert list(page.facets["status"]) == ["signed", "open"]  # by count, highest first
    filtered = await search(MANAGER, org, "late fee", facets=True, status="open")
    assert filtered.facets == {"status": {"open": 1}}


async def test_pagination_and_cursor(searchshop: Bast) -> None:
    org = await make_org("acme")
    customer = await make_customer(org)
    made = {await make_contract(org, f"Lease {n}", "late fee", customer=customer) for n in range(25)}
    seen: list[int] = []
    after: str | None = None
    sizes: list[int] = []
    for _ in range(3):
        page = await search(CLERK, org, "late fee", first=10, after=after)
        sizes.append(len(page.hits))
        seen += ids(page)
        after = page.next_cursor
    assert sizes == [10, 10, 5]
    assert after is None
    assert len(seen) == len(set(seen)) == 25
    assert set(seen) == made
    scores = [hit.score for hit in (await search(CLERK, org, "late fee", first=25)).hits]
    assert scores == sorted(scores, reverse=True)


async def test_first_is_capped_and_checked(searchshop: Bast) -> None:
    org = await make_org("acme")
    await make_contract(org, "Late fee")
    with pytest.raises(InvalidInput) as refused:
        await search(CLERK, org, "late fee", first=0)
    assert refused.value.details == {"first": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}


async def test_cursor_for_other_query_refused(searchshop: Bast) -> None:
    org = await make_org("acme")
    customer = await make_customer(org)
    for n in range(3):
        await make_contract(org, f"Lease {n}", "late fee", customer=customer)
    page = await search(CLERK, org, "late fee", first=1)
    assert page.next_cursor is not None
    others: list[tuple[str, dict[str, Any]]] = [("lease", {}), ("late fee", {"status": "open"}), ("late fee", {"facets": True})]
    for q, other in others:
        with pytest.raises(InvalidInput) as refused:
            await search(CLERK, org, q, first=1, after=page.next_cursor, **other)
        assert "after" in refused.value.details
    with pytest.raises(InvalidInput) as garbage:
        await search(CLERK, org, "late fee", after="not-a-cursor")
    assert "after" in garbage.value.details
    # The same search, written differently (case, spacing), keeps its cursor.
    again = await search(CLERK, org, "  Late   FEE ", first=1, after=page.next_cursor)
    assert len(again.hits) == 1


def test_a_search_in_one_organization_keeps_its_cursor_key() -> None:
    """A cursor a client holds stays good: only a search across organizations has a key of its own."""
    terms = parse_terms('late "due date"')
    assert cursor_key("Note", terms, {"status": "open"}, ["status"]) == "a09df0c9d550b846"
    assert cursor_key("Note", terms, {"status": "open"}, ["status"], across=True) != "a09df0c9d550b846"


def test_cursor_key_ignores_facet_order() -> None:
    terms = parse_terms("late fee")
    assert cursor_key("Contract", terms, {}, ["a", "b"]) == cursor_key("Contract", terms, {}, ["b", "a"])


def test_cursor_that_is_not_text_refused() -> None:
    key = cursor_key("Contract", parse_terms("late fee"), {}, ())
    for after in (12, None, b"abc", "x" * 513):
        with pytest.raises(InvalidInput) as refused:
            decode_cursor(after, key)  # pyright: ignore[reportArgumentType]
        assert "after" in refused.value.details, after


def test_cursor_round_trip() -> None:
    key = cursor_key("Contract", parse_terms("late fee"), {"status": "signed"}, ("status",))
    assert len(key) == 16
    assert decode_cursor(encode_cursor(40, key), key) == 40
    with pytest.raises(InvalidInput):
        decode_cursor(encode_cursor(40, key), "0" * 16)


async def test_depth_cap(searchshop: Bast) -> None:
    org = await make_org("acme")
    await make_contract(org, "Late fee")
    key = cursor_key("Contract", parse_terms("late fee"), {}, ())
    with pytest.raises(InvalidInput) as refused:
        await search(CLERK, org, "late fee", after=encode_cursor(1000, key))
    assert refused.value.details == {"after": [{"code": "cursor_too_deep", "message": "A search shows at most the first 1000 hits"}]}
    with pytest.raises(InvalidInput):
        decode_cursor(encode_cursor(1000, key), key)
    page = await search(CLERK, org, "late fee", after=encode_cursor(999, key))
    assert (page.hits, page.next_cursor) == ([], None)


async def test_stopword_only_query_never_errors(searchshop: Bast) -> None:
    """Review Focus 1, as ruling R9 reads it: a query of only stopwords or short words never errors, on every
    database. Whether it finds anything follows the engine: PostgreSQL, MySQL and MariaDB drop stopwords (no
    hits); SQLite's FTS5 and SQL Server (no stoplist) index them, so they match like any other word."""
    org = await make_org("acme")
    await make_contract(org, "Late fee", "charged on overdue invoices")
    with_stopwords = await make_contract(org, "Invoice", "the tenant pays an overdue fee")
    async with searchshop.database.engine.connect() as conn:
        drops_stopwords = dialect_name(conn) in ("postgresql", *MYSQL_FAMILY)
    for q in ("the", "an"):
        page = await search(CLERK, org, q, facets=True)
        if drops_stopwords:
            assert (ids(page), page.facets) == ([], {"status": {}}), q
        else:
            assert (ids(page), page.facets) == ([with_stopwords], {"status": {"open": 1}}), q
    for q in ("of the", "ab", '"to be or not"'):  # in no text on any database
        page = await search(CLERK, org, q, facets=True)
        assert (ids(page), page.next_cursor, page.facets) == ([], None, {"status": {}}), q


async def test_an_underscore_is_no_word_on_any_engine(searchshop: Bast) -> None:
    """Review Focus 2 and N3: a run with no letter or digit (`_`) is no word, so every database agrees: `q="_"` is
    unusable (`InvalidInput`, like `!!!`), and `fee _` finds exactly what `fee` finds (SQL Server never gets an
    AND'd `"_"` that matches nothing)."""
    org = await make_org("acme")
    late = await make_contract(org, "Late fee", "charged on overdue invoices")
    overdue = await make_contract(org, "Invoice", "the tenant pays an overdue fee")
    await make_contract(org, "Office lease", "nothing about it")
    for q in ("_", "__ _"):
        with pytest.raises(InvalidInput) as refused:
            await search(CLERK, org, q)
        assert "q" in refused.value.details, q
    page = await search(CLERK, org, "fee _", facets=True)
    assert (sorted(ids(page)), page.facets) == (sorted([late, overdue]), {"status": {"open": 2}})
    assert sorted(ids(await search(CLERK, org, "fee"))) == sorted(ids(page))


async def test_a_phrase_with_a_stopword_or_a_short_word_never_errors(searchshop: Bast) -> None:
    """Minor 9, aimed at MySQL and MariaDB, where `+"fee of the month"` and `+"a late fee"` hold words InnoDB never
    indexes (stopwords, words under 3 characters): such a phrase never errors, finds the text that holds it
    verbatim, and the dropped words still keep their place, as PostgreSQL's `phraseto_tsquery` keeps the distance
    (`"fee of month"` is not `fee of the month`). The same on every database."""
    org = await make_org("acme")
    month = await make_contract(org, "Billing", "the fee of the month is due")
    late = await make_contract(org, "Billing", "we charge a late fee on overdue invoices")
    await make_contract(org, "Billing", "the month fee is charged late")
    found = {q: ids(await search(CLERK, org, q)) for q in ('"fee of the month"', '"a late fee"', '"charge a late"')}
    assert found == {'"fee of the month"': [month], '"a late fee"': [late], '"charge a late"': [late]}
    assert ids(await search(CLERK, org, '"fee of month"')) == []


async def test_unusable_query_refused(searchshop: Bast) -> None:
    org = await make_org("acme")
    with pytest.raises(InvalidInput) as refused:
        await search(CLERK, org, "!!!")
    assert "q" in refused.value.details


async def test_global_model_search(searchshop: Bast) -> None:
    async with context(actor=SYSTEM, org=None):
        article = shop().Article(title="Release notes", body="The late fee changed")
        await article.save()
        other = shop().Article(title="Roadmap", body="Nothing yet")
        await other.save()
    acme = await make_org("acme")
    await make_contract(acme, "Release notes", "late fee")  # a tenant entry is never an Article hit
    for org in (None, acme):
        page = await search(CLERK, org, "late fee", model="Article")
        assert ids(page) == [article.id]
        assert isinstance(page.hits[0].record, shop().Article)


async def test_orphaned_entry_never_a_hit(searchshop: Bast) -> None:
    """An entry whose record is gone (deleted behind Bast's back) is hidden by the join to the scoped query."""
    from sqlalchemy import text

    org = await make_org("acme")
    kept = await make_contract(org, "Late fee", "kept")
    gone = await make_contract(org, "Late fee", "gone")
    async with searchshop.database.engine.begin() as conn:
        await conn.execute(text("DELETE FROM contracts WHERE id = :id"), {"id": gone})
    page = await search(MANAGER, org, "late fee", facets=True)
    assert ids(page) == [kept]
    assert page.facets == {"status": {"open": 1}}  # the orphan is not counted either


async def test_feature_off_raises(searchshop: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="is not searchable"):
            await shop().Customer.search("ada")
        monkeypatch.setattr(get_hooks(), "search", None)
        with pytest.raises(ConfigurationError, match="search feature is off"):
            await shop().Contract.search("late fee")


async def test_long_body_is_found(searchshop: Bast) -> None:
    """Review Focus 5: a 1 MB body is stored whole and matched; the snippet stays about 30 words. (On MySQL and
    MariaDB a model's free-text `str` is a TEXT column, at most 64 KB, so the body there is just under that.)"""
    org = await make_org("acme")
    async with searchshop.database.engine.connect() as conn:
        repeats = 2_200 if dialect_name(conn) in MYSQL_FAMILY else 40_000
    filler = "lorem ipsum dolor sit amet " * repeats  # about 1 MB (60 KB on MySQL and MariaDB)
    body = "contract opening words " + "padding " * 500 + "zebra crossing clause " + filler
    found = await make_contract(org, "Long one", body)
    page = await search(CLERK, org, "zebra crossing")
    assert ids(page) == [found]
    hit = page.hits[0]
    assert len(hit.snippet.split()) <= 32
    assert [hit.snippet[start:end] for start, end in hit.matches] == ["zebra", "crossing"]


async def test_ranking_reads_the_text_only_for_the_page(searchshop: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """The window and the sort run over narrow columns (entry id, record id, score, source, passage): no subquery of
    the ranking statement carries an entry's text, which is joined back only for the page's rows. A broad query
    over long bodies then sorts small rows, not every matched entry's text."""
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import visitors
    from sqlalchemy.sql.selectable import Subquery

    from bast.search.sql import TEXT_COLUMNS

    org = await make_org("acme")
    found = await make_contract(org, "Late fee schedule", "payment terms")
    statements: list[Select[Any]] = []
    execute = AsyncSession.execute

    async def recording(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(statement, Select):
            statements.append(statement)
        return await execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", recording)
    page = await search(CLERK, org, "late fee")
    assert ids(page) == [found]
    assert [hit.snippet for hit in page.hits] == ["Late fee schedule"]  # the text, joined back for the page

    def subqueries(statement: Select[Any]) -> list[Subquery]:
        return [element for element in visitors.iterate(statement) if isinstance(element, Subquery)]

    [ranking] = [s for s in statements if any(sub.name == "ranked" for sub in subqueries(s))]
    carried = {(sub.name, name) for sub in subqueries(ranking) for name in sub.c.keys() if name in TEXT_COLUMNS}
    assert carried == set()
    assert {column.name for column in ranking.selected_columns} >= set(TEXT_COLUMNS)


@pytest.mark.parametrize("word", ["Straße", "Weiß", "İstanbul", "ﬁnance"])
async def test_a_word_typed_as_stored_is_found(searchshop: Bast, word: str) -> None:
    """A word typed exactly as it is stored is found, on every database, even when its casefold is not its lowercase
    (`ß` folds to `ss`, `İ` to `i` and a combining dot, the ligature `ﬁ` to `fi`): the engine folds the query word
    the way it folds the stored text, so Bast hands it the word as typed, not casefolded."""
    org = await make_org("acme")
    wanted = await make_contract(org, f"{word} office")
    await make_contract(org, "Other office")
    page = await search(CLERK, org, word)
    assert ids(page) == [wanted]
    hit = page.hits[0]
    assert [hit.snippet[start:end] for start, end in hit.matches] == [word]


async def test_a_hit_carries_only_the_text_its_snippet_reads(searchshop: Bast) -> None:
    """Vera H1: the database hands back at most `SNIPPET_SCAN_CHARS` characters of each of a hit's texts, not the
    whole 1 MB body, and the snippet is cut from them. (MySQL and MariaDB keep a free-text `str` in a TEXT column,
    at most 64 KB, so the body there is just under that.)"""
    from bast.search.snippets import SNIPPET_SCAN_CHARS

    org = await make_org("acme")
    async with searchshop.database.engine.connect() as conn:
        repeats = 2_200 if dialect_name(conn) in MYSQL_FAMILY else 40_000
    body = "zebra crossing clause " + "lorem ipsum dolor sit amet " * repeats
    found = await make_contract(org, "Long one", body)
    async with context(actor=CLERK, org=org) as ctx:
        await wait_for_full_text(ctx.session)
        driver: Any = get_hooks().search.driver  # pyright: ignore[reportOptionalMemberAccess]
        [entry] = await driver.search(shop().Contract.query(), ctx, parse_terms("zebra"), offset=0, limit=10)
    assert entry.record_id == found
    assert entry.texts[0] == "Long one"
    assert entry.texts[1] == body[:SNIPPET_SCAN_CHARS]
    page = await search(CLERK, org, "zebra")
    assert [page.hits[0].snippet[start:end] for start, end in page.hits[0].matches] == ["zebra"]


async def test_the_documented_differences_between_databases(searchshop: Bast) -> None:
    """The "Per database" notes of docs/features/search.md: a quoted phrase can run from the end of one searched
    field into the start of the next on PostgreSQL, MySQL and MariaDB, never on SQL Server or SQLite; CJK text is not
    split into words on any database, so a word inside a run of it is not found."""
    org = await make_org("acme")
    across = await make_contract(org, "alpha", "zebra crossing")
    await make_contract(org, "日本語のテキスト")
    async with searchshop.database.engine.connect() as conn:
        spans_fields = dialect_name(conn) in {"postgresql", *MYSQL_FAMILY}
    assert ids(await search(CLERK, org, '"alpha zebra"')) == ([across] if spans_fields else [])
    assert ids(await search(CLERK, org, "日本語")) == []
