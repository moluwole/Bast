"""The bound on a GraphQL document's shape, checked before graphql-core validates it, on every door the schema
serves (HTTP `/graphql` and the WebSocket's `subscribe`: one schema, one check).

Validation runs on the event loop and some of it costs more than the document's size: OverlappingFieldsCanBeMerged
compares every pair of fields sharing a response name at one place in the response, every pair of fragment spreads
there, and the fields there with each spread, with fragments expanded. 263 fragments of `x: id`, spread into one selection, fit in 8 KiB and hold
the loop for a large part of a second. So, before validation:

- the parser stops at `GRAPHQL_MAX_TOKENS` tokens (`parse(max_tokens=)`): a syntax error, `bad_request`;
- `shape_error` walks the parsed document once and refuses, `bad_request`, one with more than
  `GRAPHQL_MAX_SELECTIONS` selections once its fragments are expanded, more than `GRAPHQL_MAX_OVERLAPS` pairs
  of overlapping selections to compare, or an empty selection set (which Strawberry's depth limiter cannot
  measure). A refused document is not validated.

(HTTP also caps the document's size, `GRAPHQL_MAX_DOCUMENT_BYTES`, before it is parsed: comments, whitespace and
the text of strings are not tokens. The WebSocket has its own, `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`.)

Counting follows what validation reads. Selections are fields, fragment spreads and inline fragments, in every
operation and every fragment definition, with each fragment counted again wherever it is spread (so a fragment
spread under two fields counts twice, and a chain of fragments that doubles is refused long before it is expanded).
A place is one point of the response: the selections merged there are those of its selection sets, of the inline
fragments and fragments they spread, and, one level down, the sub-selections of the fields that share a response
name. At each place, n fields with one response name are n(n-1)/2 pairs, n fragment spreads are n(n-1)/2 pairs,
and each field there is a pair with each spread there (validation compares a selection's fields with every fragment
it spreads). A fragment
spread inside its own expansion, or one the document does not define, is not expanded: validation reports both.

The walk stops at the first bound it passes, so it costs at most `GRAPHQL_MAX_SELECTIONS` steps.
"""

from collections.abc import Iterator
from typing import Final

from graphql import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    InlineFragmentNode,
    OperationDefinitionNode,
    SelectionSetNode,
)
from strawberry.extensions import SchemaExtension

_Unit = tuple[SelectionSetNode, frozenset[str]]
"""A selection set merged at a place, with the fragments expanded on the way to it."""

_SELECTIONS: Final = "This document has more than {} selections once its fragments are expanded"
_OVERLAPS: Final = (
    "This document has more than {} pairs of overlapping selections to compare (fields with one response name, "
    "fragment spreads, or a field and a fragment spread, at one place once its fragments are expanded)"
)
_EMPTY: Final = "A selection set must select at least one field"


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
    places += [[(definition.selection_set, frozenset((name,)))] for name, definition in fragments.items()]
    selections = overlaps = 0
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


class ShapeLimiter(SchemaExtension):
    """Caps the parser at `max_tokens` and refuses, before validation, a document over `shape_error`'s bounds:
    `pre_execution_errors` set before Strawberry validates means it does not (`strawberry.schema.schema.
    _run_validation`), and the error is answered as any refused document, with code `bad_request`."""

    def __init__(self, *, max_tokens: int, max_selections: int, max_overlaps: int) -> None:
        super().__init__()
        self.max_tokens = max_tokens
        self.max_selections = max_selections
        self.max_overlaps = max_overlaps

    def on_operation(self) -> Iterator[None]:
        self.execution_context.parse_options["max_tokens"] = self.max_tokens
        yield

    def on_validate(self) -> Iterator[None]:
        context = self.execution_context
        document = context.graphql_document
        if document is not None and context.pre_execution_errors is None:
            error = shape_error(document, max_selections=self.max_selections, max_overlaps=self.max_overlaps)
            if error is not None:
                context.pre_execution_errors = [GraphQLError(error, extensions={"code": "bad_request"})]
        yield


__all__ = ["ShapeLimiter", "shape_error"]
