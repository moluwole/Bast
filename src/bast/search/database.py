"""`Model.search` on the app's own database: one statement joins the model's scoped query to `search_entries`.

The scoped query (`Query.scoped_select`: organization first, then the actor's policy scopes, then the search's
filters) is the only scope there is: entries hold no status or policy data, so every path, the hits, the
records loaded for them and the facet counts, is built on it. The join to the model's table is also what hides
an entry whose record is gone. An entry matches only its own organization's record (`organization_id` equal on
both sides, or null for a global model), so a stray entry can never surface in another organization.

    SELECT ranked.record_id, ranked.score, ranked.source, ranked.passage, search_entries.text_1 .. text_4 FROM (
        SELECT *, ROW_NUMBER() OVER (PARTITION BY record_id ORDER BY score DESC, source, passage) AS nth FROM (
            SELECT search_entries.id AS entry_id, contracts.id AS record_id, <score> AS score, search_entries.source, ...
            FROM <match source> JOIN contracts ON search_entries.model = 'Contract'
                AND search_entries.record_id = contracts.id AND search_entries.organization_id = contracts.organization_id
            WHERE <scoped conditions> AND <match>
        ) AS matched
    ) AS ranked JOIN search_entries ON search_entries.id = ranked.entry_id
    WHERE nth = 1 ORDER BY score DESC, record_id LIMIT <size + 1> OFFSET <offset>

The score is computed in the innermost `SELECT`, next to the match, since SQLite's `bm25` and MySQL's `MATCH`
work only there. A hit is one record: its best entry wins (`nth = 1`). The window and the sort carry only narrow
columns; the entry's text is joined back by its id for the page's rows alone, so a broad query over long bodies
never sorts their text, and only the first `SNIPPET_SCAN_CHARS` characters of each text, what the snippet reads."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast

from sqlalchemy import ColumnElement, Subquery, and_, func, select

from bast._context import Context, current_context
from bast._missing_organization import refuse
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, FieldError, InvalidInput
from bast.hooks import get_hooks
from bast.models.extensions import organization_column
from bast.models.ids import in_organization
from bast.search.declaration import SearchSpec
from bast.search.drivers import RankedEntry
from bast.search.results import (
    MAX_DEPTH,
    SearchHit,
    SearchPage,
    cursor_key,
    decode_cursor,
    encode_cursor,
    open_cursor,
    seal_cursor,
)
from bast.search.snippets import SNIPPET_SCAN_CHARS, make_snippet
from bast.search.sql import TEXT_COLUMNS, language_settings, match_and_rank, text_prefix
from bast.search.tables import entries
from bast.search.terms import Terms, parse_terms
from bast.settings import get_settings

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query
    from bast.search.drivers import Candidate, ExternalDriver

MAX_FACET_VALUES: Final = 50
"""The most values counted per facet field, the most frequent first."""


class DatabaseDriver:
    """Search on the app's own database (the `database` backend): matching and ranking run inside the
    database, joined to the model's scoped query. An in-database driver (`bast.search.drivers.InDatabaseDriver`)."""

    kind: ClassVar[Literal["in_database"]] = "in_database"

    def __init__(self, language: str) -> None:
        self.language = language

    def _matched(self, query: "Query[Any]", ctx: Context, terms: Terms) -> Subquery:
        """Every entry that matches `terms` and whose record `query` allows in `ctx`, with its score (and its id,
        not its text)."""
        model = query.model
        info = model.__bast__
        table = model.__table__
        dialect = dialect_name(ctx.session)
        match = match_and_rank(dialect, terms, language_settings(self.language, dialect))
        same_org: ColumnElement[bool]
        if info.tenant:
            same_org = entries.c.organization_id == table.c.organization_id
        else:
            same_org = entries.c.organization_id.is_(None)
        on = and_(entries.c.model == info.name, entries.c.record_id == table.c.id, same_org)
        statement = (
            query.scoped_select(ctx)
            .with_only_columns(
                entries.c.id.label("entry_id"),
                table.c.id.label("record_id"),
                match.score.label("score"),
                entries.c.source,
                entries.c.passage,
            )
            .select_from(match.source.join(table, on))
            .where(match.where)
        )
        return statement.subquery("matched")

    async def search(self, query: "Query[Any]", ctx: Context, terms: Terms, *, offset: int, limit: int) -> list[RankedEntry]:
        """At most `limit` records' best entries, from the `offset`th on, best first (ties by record id)."""
        matched = self._matched(query, ctx, terms)
        nth = func.row_number().over(
            partition_by=matched.c.record_id,
            order_by=(matched.c.score.desc(), matched.c.source, matched.c.passage),
        )
        ranked = select(matched, nth.label("nth")).subquery("ranked")
        dialect = dialect_name(ctx.session)
        statement = (
            select(
                ranked.c.record_id,
                ranked.c.score,
                ranked.c.source,
                ranked.c.passage,
                *(text_prefix(dialect, entries.c[name], SNIPPET_SCAN_CHARS).label(name) for name in TEXT_COLUMNS),
            )
            .select_from(ranked.join(entries, entries.c.id == ranked.c.entry_id))
            .where(ranked.c.nth == 1)
            .order_by(ranked.c.score.desc(), ranked.c.record_id.asc())
            .offset(offset)
            .limit(limit)
        )
        result = await ctx.session.execute(statement)
        return [
            RankedEntry(
                record_id=int(row.record_id),
                score=float(row.score),
                source=row.source,
                passage=int(row.passage),
                texts=tuple(getattr(row, name) for name in TEXT_COLUMNS),
            )
            for row in result
        ]

    async def facets(
        self, query: "Query[Any]", ctx: Context, terms: Terms, fields: Mapping[str, str]
    ) -> dict[str, dict[str, int]]:
        """For each facet (output name to column), how many matched records have each value: at most
        `MAX_FACET_VALUES` values, the most frequent first (ties by value), nulls not counted."""
        table = query.model.__table__
        matched = self._matched(query, ctx, terms)
        hits = select(matched.c.record_id).distinct().subquery("hits")
        counts: dict[str, dict[str, int]] = {}
        for name, column_name in fields.items():
            column = table.c[column_name]
            n = func.count()
            statement = (
                select(column, n.label("n"))
                .select_from(hits.join(table, table.c.id == hits.c.record_id))
                .where(column.is_not(None))
                .group_by(column)
                .order_by(n.desc(), column.asc())
                .limit(MAX_FACET_VALUES)
            )
            result = await ctx.session.execute(statement)
            counts[name] = {_facet_key(value): int(count) for value, count in result}
        return counts


def _facet_key(value: object) -> str:
    """A facet value as text: `true`/`false` for a bool, the id for a belongs-to."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _names(model: "type[Model]") -> dict[str, str]:
    """What a search filter or facet may be called (a column, or a belongs-to relation's name) to its column."""
    names: dict[str, str] = {}
    for spec in model.__bast__.fields.values():
        names[spec.name] = spec.name
        if spec.relation is not None:
            names[spec.relation] = spec.name
    return names


def _public(model: "type[Model]", column: str) -> str:
    """The name a facet is reported under: the belongs-to relation's name, else the column's."""
    spec = model.__bast__.fields[column]
    return spec.relation if spec.relation is not None else column


def _filters(model: "type[Model]", spec: SearchSpec, filters: Mapping[str, Any]) -> dict[str, Any]:
    """The filters by the key the caller gave, each to its column and value, or `InvalidInput` naming a key that
    is not a declared filter. A None value is no filter, as with `list`."""
    names = _names(model)
    out: dict[str, tuple[str, Any]] = {}
    for key, value in filters.items():
        column = names.get(key)
        if column is None or column not in spec.filters:
            declared = ", ".join(_public(model, name) for name in spec.filters) or "none"
            raise InvalidInput(
                f"Cannot filter a search of {model.__name__} on {key!r}",
                details={key: FieldError(code="unknown_filter", message=f"Not a search filter of {model.__name__} (filters: {declared})")},
            )
        if value is not None:
            out[key] = (column, value)
    return out


def _filtered[M: "Model"](query: "Query[M]", filters: Mapping[str, tuple[str, Any]]) -> "Query[M]":
    """`query` with `filters`, each value coerced as `list` coerces it; a value that is not one
    is `InvalidInput` naming the key the caller gave."""
    for key, (column, value) in filters.items():
        try:
            query = query.where(**{column: value})
        except InvalidInput:
            raise InvalidInput(f"Invalid filter value for {key!r}", details={key: FieldError(code="invalid_value", message="Invalid value")}) from None
    return query


def _facets(model: "type[Model]", spec: SearchSpec, facets: "bool | Sequence[str]") -> dict[str, str]:
    """The facets asked for, output name to column: all declared ones for `True`, none for `False`."""
    if facets is True:
        return {_public(model, column): column for column in spec.facets}
    if facets is False:
        return {}
    names = _names(model)
    asked = [facets] if isinstance(facets, str) else list(facets)
    out: dict[str, str] = {}
    for name in asked:
        column = names.get(name) if isinstance(name, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
        if column is None or column not in spec.facets:
            declared = ", ".join(_public(model, c) for c in spec.facets) or "none"
            raise InvalidInput(
                f"Cannot count {model.__name__} search results by {name!r}",
                details={"facets": FieldError(code="unknown_facet", message=f"{name!r} is not a facet of {model.__name__} (facets: {declared})")},
            )
        out[_public(model, column)] = column
    return out


def _page_size(first: int | None) -> int:
    settings = get_settings()
    size = settings.default_page_size if first is None else first
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("first must be a positive integer", details={"first": FieldError(code="must_be_positive", message="Must be a positive integer")})
    return min(size, settings.max_page_size)


@dataclass(frozen=True)
class Ranked:
    """A hit before its record is loaded and its snippet cut: what a search ranked, for `finish` to complete."""

    record_id: int
    score: float
    source: str
    passage: int
    texts: tuple[str | None, ...]
    record: "Model | None" = None
    """The record, when ranking had to load it already (an external backend's re-load)."""


@dataclass(frozen=True)
class RankedPage[M: "Model"]:
    """A ranked page of one model's search (`rank_model`): its hits, best first, not yet loaded; and the facets
    and the cursor, as `SearchPage` has them."""

    query: "Query[M]"
    terms: Terms
    hits: list[Ranked]
    facets: dict[str, dict[str, int]]
    next_cursor: str | None


async def search_model[M: "Model"](
    model: type[M],
    q: str,
    *,
    first: int | None,
    after: str | None,
    facets: "bool | Sequence[str]",
    across_organizations: bool,
    filters: Mapping[str, Any],
) -> SearchPage[M]:
    """`Model.search`: see there. Runs on the installed backend's driver: in the database, joined to the scoped
    query, or on an external index whose candidates are re-loaded through it (`bast.search.reload`)."""
    page = await rank_model(
        model, q, first=first, after=after, facets=facets, across_organizations=across_organizations, filters=filters
    )
    return SearchPage(hits=await finish(page, page.hits), facets=page.facets, next_cursor=page.next_cursor)


async def rank_model[M: "Model"](
    model: type[M],
    q: str,
    *,
    first: int | None,
    after: str | None = None,
    facets: "bool | Sequence[str]" = False,
    across_organizations: bool = False,
    filters: Mapping[str, Any] | None = None,
) -> RankedPage[M]:
    """The ranked page `Model.search` returns, before its records are loaded (on the database backend) and its
    snippets cut: `finish` does both, for the hits kept (`search()` across models keeps only the merged ones).

    A global model whose rows belong to an organization is held to the context's, as its generated list is
    (`bast.models.ids.in_organization`), unless `across_organizations`. That changes nothing for any other model: a
    tenant model's own filter always applies."""
    spec = model.__bast__.search
    if spec is None:
        raise ConfigurationError(f"{model.__name__} is not searchable: declare what it searches in Meta.search")
    if not isinstance(across_organizations, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput(
            "across_organizations must be True or False",
            details={"across_organizations": FieldError(code="invalid_value", message="Must be True or False")},
        )
    terms = parse_terms(q)
    given = _filters(model, spec, filters or {})
    # The cursor's key is built from the values as the caller gave them: a primary key resolved from a public id
    # would be recoverable from it (a database cursor is not sealed, and its key is a short hash).
    by_column = {column: str(value) for column, value in given.values()}
    every = model.query()
    query = every if across_organizations else in_organization(every, model)
    owner = organization_column(model) if query is not every else None  # set: the search holds to one organization
    by_key = await _resolved(model, given)
    facet_columns = _facets(model, spec, facets)
    if by_key is None:  # a belongs-to filter names no record the caller can see: nothing matches
        return RankedPage(
            query=query, terms=terms, hits=[], facets={output: {} for output in facet_columns}, next_cursor=None
        )
    size = _page_size(first)
    query = _filtered(query, by_key)
    key = cursor_key(model.__bast__.name, terms, by_column, sorted(facet_columns), across=across_organizations)
    runtime = get_hooks().search
    if runtime is None:
        raise ConfigurationError("the search feature is off: add 'search' to features in config/app.py")
    driver = runtime.driver
    if after is None:
        offset = 0
    else:  # an external backend's cursor is sealed: its offset counts the candidates the caller's scopes hid
        offset = open_cursor(after, key) if driver.kind == "external" else decode_cursor(after, key)
    size = min(size, MAX_DEPTH - offset)
    ctx = current_context()
    if driver.kind == "external":
        page = await _rank_external(driver, model, query, ctx, terms, by_key, facet_columns, offset, size, key, owner)
        return replace(page, facets=await _shown_facets(model, facet_columns, page.facets))
    ranked = await driver.search(query, ctx, terms, offset=offset, limit=size + 1)
    more = len(ranked) > size and offset + size < MAX_DEPTH
    hits = [Ranked(entry.record_id, entry.score, entry.source, entry.passage, entry.texts) for entry in ranked[:size]]
    counts = await driver.facets(query, ctx, terms, facet_columns) if facet_columns else {}
    cursor = encode_cursor(offset + size, key) if more else None
    return RankedPage(query=query, terms=terms, hits=hits, facets=await _shown_facets(model, facet_columns, counts), next_cursor=cursor)


async def _resolved(model: "type[Model]", by_key: dict[str, tuple[str, Any]]) -> dict[str, tuple[str, Any]] | None:
    """`by_key` with each belongs-to filter on a model with a public id given as that public id and turned into
    the primary key the column holds (`bast.models.ids`), read in the caller's scope; None when one names no
    record the caller can see. An integer there is `InvalidInput`, as any value that is not the target's id."""
    from bast.models.ids import public_filter_value, public_references_of, resolve_filters

    targets = public_references_of(model)
    named: dict[str, Any] = {}
    for key, (column, value) in by_key.items():
        if column in targets:
            try:
                named[column] = public_filter_value(targets[column], value)
            except ValueError:
                raise InvalidInput(f"Invalid filter value for {key!r}", details={key: FieldError(code="invalid_value", message="Invalid value")}) from None
    if not named:
        return by_key
    resolved = await resolve_filters(model, named)
    if resolved is None:
        return None
    return {key: (column, resolved[column] if column in resolved else value) for key, (column, value) in by_key.items()}


async def _shown_facets(
    model: "type[Model]", facet_columns: Mapping[str, str], counts: dict[str, dict[str, int]]
) -> dict[str, dict[str, int]]:
    """`counts` with each belongs-to facet on a model with a public id keyed by that public id, not the primary
    key the column holds: a facet shows no primary key."""
    from bast.models.ids import public_references_of, shown_keys

    targets = public_references_of(model)
    shown = dict(counts)
    for output, column in facet_columns.items():
        target = targets.get(column)
        if target is None or output not in counts:
            continue
        keys = [int(value) for value in counts[output] if value.isdigit()]
        names = await shown_keys(target, keys)
        shown[output] = {str(names[int(value)]): n for value, n in counts[output].items() if value.isdigit() and int(value) in names}
    return shown


async def finish[M: "Model"](page: RankedPage[M], hits: Sequence[Ranked]) -> list[SearchHit[M]]:
    """`hits` (of `page`, in their order) as `SearchHit`s: the records not loaded yet are loaded through the page's
    scoped query (a record deleted since it was ranked is dropped), and each snippet is cut."""
    wanted = [hit.record_id for hit in hits if hit.record is None]
    loaded: list[Any] = await page.query.where(id__in=wanted).get() if wanted else []
    records: dict[int, Any] = {record.id: record for record in loaded}
    out: list[SearchHit[M]] = []
    for hit in hits:
        record: M | None = cast("M", hit.record) if hit.record is not None else records.get(hit.record_id)
        if record is None:  # deleted since the ranking ran
            continue
        snippet, matches = make_snippet(hit.texts, page.terms)
        out.append(SearchHit(record, hit.score, snippet, matches, hit.source, hit.passage))
    return out


async def _rank_external[M: "Model"](
    driver: "ExternalDriver",
    model: type[M],
    query: "Query[M]",
    ctx: Context,
    terms: Terms,
    by_key: Mapping[str, tuple[str, Any]],
    facet_columns: Mapping[str, str],
    offset: int,
    size: int,
    key: str,
    owner: str | None,
) -> RankedPage[M]:
    """A search on an external driver: the organization and the filters run in the driver, and every candidate is
    re-loaded through `query`, so the caller's policy scopes decide what becomes a hit. The driver counts the
    facets, only for a model with no policy scope (refused at startup, and here for a scope registered since).
    `owner`: the column `query` holds a global model to the context's organization by. The driver keeps such a model
    in one partition, so it is given that column as one more filter, and reads no other organization's entry; facets
    are refused. A model held to an organization, searched with none, is an empty page, and the driver is not called."""
    from bast.policies import has_scopes
    from bast.search.reload import reload_scoped

    info = model.__bast__
    name = info.name
    if facet_columns and has_scopes(model):  # startup refuses this; a scope registered since is refused here
        raise ConfigurationError(
            f"{model.__name__} has a policy scope: the search backend counts facets in its own index, which would "
            "reveal records the scope hides. Search it without facets, or use the database backend"
        )
    if facet_columns and owner is not None:
        raise ConfigurationError(
            f"{model.__name__} rows belong to an organization, and the model is global: an external search backend counts "
            "no facets of one organization. Search it without facets, pass across_organizations=True to count every "
            "organization's, or use the database backend"
        )
    if (info.tenant or owner is not None) and ctx.organization_id is None:
        refuse(ctx)
        # No organization sees no tenant record, as on the database backend. The driver is not asked: `None` means
        # "the global model's" to it, and a driver that read it as "no filter" would count every organization.
        return RankedPage(query=query, terms=terms, hits=[], facets={output: {} for output in facet_columns}, next_cursor=None)
    organization = ctx.organization_id if info.tenant else None
    values = {column: query.filter_value(column, value) for column, value in by_key.values()}
    if owner is not None:
        own = query.filter_value(owner, ctx.organization_id)
        if values.setdefault(owner, own) != own:  # a filter names another organization
            return RankedPage(query=query, terms=terms, hits=[], facets={}, next_cursor=None)

    async def fetch(limit: int, at: int) -> "list[Candidate]":
        return await driver.query(name, terms, organization, values, limit, at)

    hits, next_offset = await reload_scoped(query, fetch, offset=offset, size=size)
    counts = await driver.facets(name, terms, organization, values, facet_columns) if facet_columns else {}
    cursor = seal_cursor(next_offset, key) if next_offset is not None else None
    return RankedPage(query=query, terms=terms, hits=hits, facets=counts, next_cursor=cursor)


__all__ = ["DatabaseDriver", "Ranked", "RankedEntry", "RankedPage", "finish", "rank_model", "search_model"]
