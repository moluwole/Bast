"""`Meta.search`: what a model searches, filters and facets on, checked when the model is declared.

This runs at class declaration, whatever features the app has, so it imports only the error types and
the field helpers."""

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from bast.errors import ConfigurationError
from bast.models.fields import FieldSpec, is_filterable, literal_values

if TYPE_CHECKING:
    from bast.models.base import Relation

KEYS: Final = ("text", "filters", "facets")
LATER_KEYS: Final = ("meaning", "files")
MAX_WEIGHTS: Final = 4
FACET_KINDS: Final = "Literal, bool, int or a belongs-to relation"
SEARCH_PARAMETERS: Final = frozenset({"q", "first", "after", "facets", "across_organizations"})
"""`Model.search`'s own parameters: a filter or facet by one of these names could never be asked for."""


@dataclass(frozen=True)
class SearchSpec:
    """A checked `Meta.search`: `text` is (field, weight class 1-4) in order, class 1 weighing most."""

    text: tuple[tuple[str, int], ...]
    filters: tuple[str, ...]
    facets: tuple[str, ...]
    fingerprint: str


def _fingerprint(text: tuple[tuple[str, int], ...], filters: tuple[str, ...], facets: tuple[str, ...]) -> str:
    canonical = json.dumps({"text": text, "filters": filters, "facets": facets}, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _names(where: str, raw: Any) -> list[str]:
    if not isinstance(raw, list | tuple) or not all(isinstance(item, str) for item in cast(list[Any], raw)):
        raise ConfigurationError(f"{where} must be a list of field names")
    return list(cast(list[str], raw))


def _column(where: str, name: str, declared: dict[str, FieldSpec], relations: "dict[str, Relation]") -> FieldSpec:
    """The field `name` stands for: a column, or a belongs-to relation's `<name>_id`."""
    relation = relations.get(name)
    column = relation.column if relation is not None and relation.kind == "belongs_to" else None
    if column is not None and column in declared:
        return declared[column]
    if name in declared:
        return declared[name]
    known = sorted(set(declared) | {n for n, r in relations.items() if r.kind == "belongs_to"})
    raise ConfigurationError(f"{where}: {name!r} is not a field of the model; fields: {', '.join(known)}")


def _not_hidden(where: str, spec: FieldSpec, name: str) -> None:
    if spec.hidden:
        raise ConfigurationError(f"{where}: {name!r} is a hidden field, and a hidden field can never be searched")


def _text(where: str, raw: Any, declared: dict[str, FieldSpec], relations: "dict[str, Relation]") -> tuple[tuple[str, int], ...]:
    weights: dict[str, int]
    if isinstance(raw, dict):
        weights = {}
        for name, weight in cast(dict[Any, Any], raw).items():
            if not isinstance(name, str) or isinstance(weight, bool) or not isinstance(weight, int) or weight < 1:
                raise ConfigurationError(f"{where}.text: each weight must be a positive whole number")
            weights[name] = weight
    else:
        weights = {name: 1 for name in _names(f"{where}.text", raw)}
    if not weights:
        raise ConfigurationError(f"{where}.text must name at least one text field")
    distinct = sorted(set(weights.values()), reverse=True)
    if len(distinct) > MAX_WEIGHTS:
        raise ConfigurationError(f"{where}.text uses {len(distinct)} different weights; at most {MAX_WEIGHTS} are allowed")
    classes = {weight: index for index, weight in enumerate(distinct, start=1)}
    for name in weights:
        spec = _column(f"{where}.text", name, declared, relations)
        _not_hidden(f"{where}.text", spec, name)
        if spec.python_type is not str:
            raise ConfigurationError(f"{where}.text: {name!r} is not a text (str) field")
    return tuple((name, classes[weight]) for name, weight in weights.items())


def _not_a_parameter(where: str, name: str) -> None:
    if name in SEARCH_PARAMETERS:
        raise ConfigurationError(
            f"{where}: {name!r} shadows a parameter of Model.search ({', '.join(sorted(SEARCH_PARAMETERS))}); "
            "it cannot be a search filter or facet"
        )


def _filters(where: str, raw: Any, declared: dict[str, FieldSpec], relations: "dict[str, Relation]") -> tuple[str, ...]:
    out: list[str] = []
    for name in _names(f"{where}.filters", raw):
        _not_a_parameter(f"{where}.filters", name)
        spec = _column(f"{where}.filters", name, declared, relations)
        _not_hidden(f"{where}.filters", spec, name)
        if not is_filterable(spec):
            raise ConfigurationError(f"{where}.filters: {name!r} cannot be a list filter (it is a JSON object)")
        out.append(spec.name)
    return tuple(dict.fromkeys(out))


def _facets(where: str, raw: Any, declared: dict[str, FieldSpec], relations: "dict[str, Relation]") -> tuple[str, ...]:
    out: list[str] = []
    for name in _names(f"{where}.facets", raw):
        _not_a_parameter(f"{where}.facets", name)
        spec = _column(f"{where}.facets", name, declared, relations)
        _not_hidden(f"{where}.facets", spec, name)
        allowed = (
            spec.relation is not None
            or spec.python_type is bool
            or spec.python_type is int
            or literal_values(spec.python_type) is not None
        )
        if not allowed:
            raise ConfigurationError(f"{where}.facets: {name!r} cannot be a facet; a facet is a {FACET_KINDS}")
        out.append(spec.name)
    return tuple(dict.fromkeys(out))


def parse_search(where: str, raw: object, declared: dict[str, FieldSpec], relations: "dict[str, Relation]") -> SearchSpec:
    """Check a model's `Meta.search` against its fields and relations, or raise `ConfigurationError`."""
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} must be a dict such as {{'text': {{'title': 2, 'body': 1}}}}")
    options = cast(dict[Any, Any], raw)
    for key in options:
        if key in LATER_KEYS:
            raise ConfigurationError(f"{where}: {key!r} is not available yet")
        if key not in KEYS:
            raise ConfigurationError(f"{where}: unknown key {key!r}; known keys: {', '.join(KEYS)}")
    if "text" not in options:
        raise ConfigurationError(f"{where} needs a 'text' entry naming the fields to search")
    text = _text(where, options["text"], declared, relations)
    filters = _filters(where, options.get("filters", []), declared, relations)
    facets = _facets(where, options.get("facets", []), declared, relations)
    return SearchSpec(text, filters, facets, _fingerprint(text, filters, facets))
