"""The bound on a GraphQL document's shape, checked before graphql-core validates it, on every door the schema
serves (HTTP `/graphql` and the WebSocket's `subscribe`: one schema, one check).

Validation runs on the event loop and some of it costs more than the document's size: OverlappingFieldsCanBeMerged
compares every pair of fields sharing a response name at one place in the response, every pair of fragment spreads
there, and the fields there with each spread, with fragments expanded. 263 fragments of `x: id`, spread into one
selection, fit in 8 KiB and hold the loop for a large part of a second. So, before validation:

- the parser stops at `GRAPHQL_MAX_TOKENS` tokens (`parse(max_tokens=)`): a syntax error, `bad_request`;
- `shape_error` walks the parsed document once and refuses, `bad_request`, one with more than
  `GRAPHQL_MAX_SELECTIONS` selections once its fragments are expanded, more than `GRAPHQL_MAX_OVERLAPS` pairs
  of overlapping selections to compare, or an empty selection set (which Strawberry's depth limiter cannot
  measure). A refused document is not validated.

(HTTP also caps the document's size, `GRAPHQL_MAX_DOCUMENT_BYTES`, before it is parsed: a comment or a string is
one token however long, and whitespace is none. The WebSocket has its own, `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`.
Each door then caps the document's lines, `GRAPHQL_MAX_DOCUMENT_LINES`, with `lines_error`: graphql-core reads and
dedents a block string a line at a time. A document over either cap never reaches the schema.)

Counting follows what validation reads. Selections are fields, fragment spreads and inline fragments, in every
operation and every fragment definition, with each fragment counted again wherever it is spread (so a fragment
spread under two fields counts twice, and a chain of fragments that doubles is refused long before it is expanded).
A place is one point of the response: the selections merged there are those of its selection sets, of the inline
fragments and fragments they spread, and, one level down, the sub-selections of the fields that share a response
name. At each place, n fields with one response name are n(n-1)/2 pairs, n fragment spreads are n(n-1)/2 pairs,
and each field there is a pair with each spread there (validation compares a selection's fields with every fragment
it spreads). A fragment spread inside its own expansion, or one the document does not define, is not expanded:
validation reports both.

Each operation and fragment definition counts as `_DEFINITION` selections besides its contents.

The document is parsed into an `IndexedSource`, so each of validation's errors (up to 100) finds its line by
bisection rather than by a scan of the document from its start: `IndexedSource.get_location` for an error at one
node, and, for one at several, graphql-core's `graphql.language.location.get_locations`, which this module replaces
with `_get_locations` (the same answer; any other source is left to graphql-core).

The document is parsed once, here, even when it does not parse: Strawberry would parse it again to answer its
syntax error (from a plain `Source`, located by a scan), so this module replaces the `parse` Strawberry calls with
`_parse`, which raises the error of this parse instead (the same error: same text, same options, same locations).

The walk stops at the first bound it passes, so it costs at most `GRAPHQL_MAX_SELECTIONS` steps.
"""

import re
from bisect import bisect_right
from itertools import accumulate
from collections.abc import Iterator, Sequence
from typing import Any, Final

import graphql.language.location as graphql_location
import strawberry.schema.schema as strawberry_schema
from graphql import (
    ASTValidationRule,
    DocumentNode,
    GraphQLSchema,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    InlineFragmentNode,
    OperationDefinitionNode,
    SelectionSetNode,
    Source,
    SourceLocation,
    parse,
    validate,
)
from strawberry.extensions import SchemaExtension
from strawberry.schema.validation_rules.maybe_null import MaybeNullValidationRule
from strawberry.schema.validation_rules.one_of import OneOfInputValidationRule

from bast.errors import public_code

_OTHER_BREAKS: Final = re.compile("[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
"""What `str.splitlines` takes for a line break and graphql-core does not: its own are `\\r\\n`, `\\n` and `\\r`."""

_Unit = tuple[SelectionSetNode, frozenset[str]]
"""A selection set merged at a place, with the fragments expanded on the way to it."""

_SELECTIONS: Final = "This document has more than {} selections once its fragments are expanded"
_OVERLAPS: Final = (
    "This document has more than {} pairs of overlapping selections to compare (fields with one response name, "
    "fragment spreads, or a field and a fragment spread, at one place once its fragments are expanded)"
)
_EMPTY: Final = "A selection set must select at least one field"
_DEFINITION: Final = 4
"""Selections each operation and fragment definition counts as: validation's rules visit a definition at about four
times the cost of a selection (330 unused fragments of one field each took 22 ms)."""


def shape_error(document: DocumentNode, *, max_selections: int, max_overlaps: int) -> str | None:
    """Why `document` is over a bound (see the module docstring), or None when it is within both."""
    fragments = {
        definition.name.value: definition
        for definition in document.definitions
        if isinstance(definition, FragmentDefinitionNode)
    }
    places: list[list[_Unit]] = [
        [(definition.selection_set, frozenset())]
        for definition in document.definitions
        if isinstance(definition, OperationDefinitionNode)
    ]
    places += [  # every definition, a name defined twice included: validation reads them all
        [(definition.selection_set, frozenset((definition.name.value,)))]
        for definition in document.definitions
        if isinstance(definition, FragmentDefinitionNode)
    ]
    selections = _DEFINITION * len(document.definitions)
    if selections > max_selections:
        return _SELECTIONS.format(max_selections)
    overlaps = 0
    while places:
        named: dict[str, int] = {}  # response name -> fields with it at this place
        below: dict[str, list[_Unit]] = {}  # response name -> the sub-selections merged one level down
        fields = spreads = 0
        pending = places.pop()
        while pending:
            selection_set, expanded = pending.pop()
            if not selection_set.selections:
                return _EMPTY
            for selection in selection_set.selections:
                selections += 1
                if selections > max_selections:
                    return _SELECTIONS.format(max_selections)
                if isinstance(selection, FieldNode):
                    key = (selection.alias or selection.name).value
                    seen = named.get(key, 0)
                    overlaps += seen + spreads  # the fields of its name before it, and the spreads so far
                    named[key] = seen + 1
                    fields += 1
                    if selection.selection_set is not None:
                        below.setdefault(key, []).append((selection.selection_set, expanded))
                elif isinstance(selection, InlineFragmentNode):
                    pending.append((selection.selection_set, expanded))
                elif isinstance(selection, FragmentSpreadNode):  # pragma: no branch (the three kinds there are)
                    overlaps += spreads + fields  # the spreads before it, and the fields so far
                    spreads += 1
                    name = selection.name.value
                    fragment = fragments.get(name)
                    if fragment is not None and name not in expanded:
                        pending.append((fragment.selection_set, expanded | {name}))
                if overlaps > max_overlaps:
                    return _OVERLAPS.format(max_overlaps)
        places.extend(below.values())
    return None


def validate_document(
    schema: GraphQLSchema,
    document: DocumentNode,
    rules: tuple[type[ASTValidationRule], ...],
    *,
    hide_suggestions: bool,
) -> list[GraphQLError]:
    """Strawberry's `validate_document` (its rules added to `rules`), with graphql-core's `hide_suggestions`: a
    "Did you mean" compares each unknown name with every name of its type, up to 100 times a document."""
    return validate(
        schema,
        document,
        (*rules, MaybeNullValidationRule, OneOfInputValidationRule),
        hide_suggestions=hide_suggestions,
    )


def line_count(document: str) -> int:
    """How many lines graphql-core reads `document` as, without parsing it: `\\n`, `\\r` and `\\r\\n` each end one,
    inside a block string or not, and no other character does. (Three scans in C.)"""
    return document.count("\n") + document.count("\r") - document.count("\r\n") + 1


def lines_error(document: str, cap: int) -> str | None:
    """Why a document of more than `cap` lines (`GRAPHQL_MAX_DOCUMENT_LINES`) is refused, or None: each door asks
    before it hands the document to the schema, after its cap on the document's bytes."""
    return f"A GraphQL document may have at most {cap} lines" if line_count(document) > cap else None


class IndexedSource(Source):
    """A `Source` that finds an error's line by bisecting a table of where each line ends, built on its first error.

    graphql-core's `Source.get_location` scans the body from its start, a regular expression match at a time, for
    every error it locates, and validation reports up to 100 errors: a document of a few thousand tokens padded with
    newlines (which are not tokens) took most of a second to validate. The table is built by `str.splitlines`, in C,
    with every other character it takes for a line break first replaced by a space. Lines and columns are
    graphql-core's own."""

    _ends: list[int] | None = None

    def get_location(self, position: int) -> SourceLocation:
        if self._ends is None:
            lines = _OTHER_BREAKS.sub(" ", self.body).splitlines(keepends=True)
            self._ends = list(accumulate(map(len, lines)))
            if lines and not lines[-1].endswith(("\n", "\r")):
                self._ends.pop()  # the last line, which no break ends
        ends, body = self._ends, self.body
        before = bisect_right(ends, position)  # the line breaks that end at or before `position`
        if body[position : position + 1] == "\n" and body[position - 1 : position] == "\r":
            return SourceLocation(before + 2, 0)  # inside a `\r\n`, which graphql-core counts as begun
        return SourceLocation(before + 1, position + 1 - (ends[before - 1] if before else 0))


_graphql_get_locations: Final = getattr(  # graphql-core's own, even when this module is imported again
    graphql_location.get_locations, "graphql_get_locations", graphql_location.get_locations
)


def _get_locations(locations: Sequence[tuple[Source, int]]) -> list[SourceLocation]:
    """graphql-core's `get_locations`, which `GraphQLError` calls for an error at two or more nodes (a name defined
    twice, say) and which scans the body itself: positions in an `IndexedSource` are bisected instead. Any other
    source is graphql-core's to locate, as before."""
    if locations and all(isinstance(source, IndexedSource) for source, _ in locations):
        return [source.get_location(start) for source, start in locations]
    return _graphql_get_locations(locations)


_get_locations.graphql_get_locations = _graphql_get_locations  # pyright: ignore[reportFunctionMemberAccess]
graphql_location.get_locations = _get_locations  # `GraphQLError` imports it from there on each error


_SYNTAX_ERROR: Final = "bast_syntax_error"
"""The `parse_options` key under which `ShapeLimiter.on_parse` leaves the error its parse raised, for `_parse`."""

_strawberrys_parse: Final = strawberry_schema.parse  # pyright: ignore[reportPrivateImportUsage]  # graphql's
_graphql_parse: Final = getattr(  # graphql-core's own, even when this module is imported again
    _strawberrys_parse, "graphql_parse", _strawberrys_parse
)


def _parse(source: Any, **options: Any) -> DocumentNode:
    """graphql-core's `parse`, which Strawberry's `_parse_operation_document` calls with the request's
    `parse_options` when no extension has parsed the document: given `_SYNTAX_ERROR`, the error
    `ShapeLimiter.on_parse` got from parsing the same text with the same options, it raises that error and parses
    nothing, so a document that does not parse is parsed once. Strawberry answers it as it answers any syntax
    error, on every door."""
    error = options.pop(_SYNTAX_ERROR, None)
    if isinstance(error, GraphQLError):
        raise error
    return _graphql_parse(source, **options)


_parse.graphql_parse = _graphql_parse  # pyright: ignore[reportFunctionMemberAccess]
strawberry_schema.parse = _parse  # pyright: ignore[reportPrivateImportUsage]  # `_parse_operation_document` looks it up there on each request


class ShapeLimiter(SchemaExtension):
    """Caps the parser at `max_tokens`, refuses before validation a document over `shape_error`'s bounds, and
    validates one within them itself (`validate_document`, suggestions hidden unless `suggestions`):
    `pre_execution_errors` set before Strawberry validates means it does not (`strawberry.schema.schema.
    _run_validation`). A refused document is answered as any other, with code `bad_request`."""

    def __init__(self, *, max_tokens: int, max_selections: int, max_overlaps: int, suggestions: bool) -> None:
        super().__init__()
        self.max_tokens = max_tokens
        self.max_selections = max_selections
        self.max_overlaps = max_overlaps
        self.suggestions = suggestions

    def on_operation(self) -> Iterator[None]:
        self.execution_context.parse_options["max_tokens"] = self.max_tokens
        yield

    def on_parse(self) -> Iterator[None]:
        """Parse into an `IndexedSource`, which Strawberry then uses (it parses only a document not yet parsed).
        The error of a document that does not parse is left in `parse_options` for `_parse`, which Strawberry
        calls next: it raises it rather than parse the document again. The key is taken out again once
        Strawberry's parse is done. Until then, any other `on_parse` hook that parses with `parse_options`
        would see it. Bast's schema has none: `build_schema` lists its extensions itself."""
        context = self.execution_context
        if context.graphql_document is None and context.query:
            try:
                context.graphql_document = parse(IndexedSource(context.query), **context.parse_options)
            except GraphQLError as error:
                context.parse_options[_SYNTAX_ERROR] = error  # pyright: ignore[reportGeneralTypeIssues]  # for `_parse`
        yield
        context.parse_options.pop(_SYNTAX_ERROR, None)  # pyright: ignore[reportGeneralTypeIssues]

    def on_validate(self) -> Iterator[None]:
        context = self.execution_context
        document = context.graphql_document
        if document is not None and context.pre_execution_errors is None:
            error = shape_error(document, max_selections=self.max_selections, max_overlaps=self.max_overlaps)
            if error is not None:
                context.pre_execution_errors = [GraphQLError(error, extensions={"code": public_code("bad_request")})]
            elif context.validation_rules:  # every extension's rules are in: they are added in `on_operation`
                context.pre_execution_errors = validate_document(
                    context.schema._schema,  # pyright: ignore[reportPrivateUsage]  # as Strawberry passes it
                    document,
                    context.validation_rules,
                    hide_suggestions=not self.suggestions,
                )
        yield


__all__ = ["ShapeLimiter", "line_count", "lines_error", "shape_error"]
