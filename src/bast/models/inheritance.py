"""Collecting a model's declaration along its class hierarchy.

An abstract model (`class Base(Model, abstract=True)`) records its own fields and
`Meta` options when it is declared. A model that inherits from one gets those
fields first, then its own. This module does the walk and the merge; it knows
nothing about columns. The caller hands in what it knows about models (which
classes are models, which are abstract, how to evaluate an annotation) so this
module never imports `bast.models.base`.

Three rules:

- A plain class that declares fields, or a `Meta`, is refused. Its annotations would silently
  not become columns, so the error says to declare it as an abstract model.
- A field name that two owners declare must be declared identically by both,
  otherwise it is an error. Overriding an inherited field is not supported.
- `Meta` options are inherited option by option, the nearest class that sets an
  option winning, and the class's own `Meta` being the nearest.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, get_origin

from bast._annotations import own_annotations, shown
from bast.errors import ConfigurationError
from bast.models.fields import MISSING


@dataclass(frozen=True)
class Entry:
    """One declared attribute: its name, annotation as written, value and owner.

    The owner is the class that wrote it, because a string annotation has to be
    evaluated in the owner's module and errors name the owner.
    """

    attr: str
    raw: Any
    value: Any
    owner: type


@dataclass(frozen=True)
class AbstractDeclaration:
    """What an abstract model records about itself: its own entries and Meta options."""

    entries: tuple[Entry, ...]
    meta: dict[str, Any]


def own_entries(cls: type) -> list[Entry]:
    """The annotated attributes written on `cls` itself, in declaration order.

    Names that start with an underscore and `Meta` are not fields and are skipped. Python 3.14 runs the annotations only
    here, so one that raises is reported with the class it is on.
    """
    try:
        annotations = own_annotations(cls)
    except Exception as exc:
        raise ConfigurationError(f"{cls.__name__}: cannot read its annotations ({exc})") from exc
    return [
        Entry(attr, raw, cls.__dict__.get(attr, MISSING), cls)
        for attr, raw in annotations.items()
        if not attr.startswith("_") and attr != "Meta"
    ]


def is_classvar(evaluated: Any) -> bool:
    """True for `ClassVar` and `ClassVar[...]`: neither is a field."""
    return evaluated is ClassVar or get_origin(evaluated) is ClassVar


def _mixin_fields(mixin: type, evaluate: Callable[[type, Any], Any]) -> list[str]:
    """The public annotations on a plain class that are not `ClassVar`.

    An annotation that cannot be evaluated counts as a field.
    """
    fields: list[str] = []
    for entry in own_entries(mixin):
        try:
            evaluated = evaluate(mixin, entry.raw)
        except Exception:
            fields.append(entry.attr)
            continue
        if not is_classvar(evaluated):
            fields.append(entry.attr)
    return fields


def _evaluated(
    cls: type, entry: Entry, evaluate: Callable[[type, Any], Any]
) -> Any:
    try:
        return evaluate(entry.owner, entry.raw)
    except Exception as exc:
        raise ConfigurationError(
            f"{cls.__name__}.{entry.attr}: cannot evaluate annotation {shown(entry.raw)} ({exc})"
        ) from exc


def _same_declaration(
    cls: type, first: Entry, second: Entry, evaluate: Callable[[type, Any], Any]
) -> bool:
    if first.value != second.value:
        return False
    return bool(_evaluated(cls, first, evaluate) == _evaluated(cls, second, evaluate))


def collect(
    cls: type,
    *,
    is_abstract_model: Callable[[type], bool],
    is_model: Callable[[type], bool],
    evaluate: Callable[[type, Any], Any],
) -> list[Entry]:
    """Every entry `cls` declares or inherits, base first, each name once.

    Raises `ConfigurationError` for a plain class that declares fields or a `Meta`, and for a
    name declared differently by two owners, or whose annotation cannot be
    evaluated when two owners declare it. Concrete model ancestors are not
    refused here; the caller does that before asking, and they contribute
    nothing. An abstract model's `ClassVar` annotations are passed through as
    entries like any other (the caller's parse loop decides what to do with
    them); its private annotations never appear. A plain mixin's `Meta` would not be
    read, so it is refused like a mixin's fields.
    """
    collected: dict[str, Entry] = {}
    seen: set[type] = set()

    def take(entries: list[Entry] | tuple[Entry, ...]) -> None:
        for entry in entries:
            existing = collected.get(entry.attr)
            if existing is None:
                collected[entry.attr] = entry
            elif existing.owner is entry.owner:
                continue
            elif not _same_declaration(cls, existing, entry, evaluate):
                raise ConfigurationError(
                    f"{cls.__name__}.{entry.attr}: declared differently by "
                    f"{existing.owner.__name__} and {entry.owner.__name__}; "
                    "a field is declared once"
                )

    for klass in reversed(cls.__mro__):
        if klass is object or klass in seen:
            continue
        seen.add(klass)
        if klass is cls:
            take(own_entries(klass))
        elif is_model(klass):
            if is_abstract_model(klass):
                take(vars(klass)["__bast_abstract__"].entries)
        else:
            if "Meta" in vars(klass):
                raise ConfigurationError(
                    f"{cls.__name__}: mixin {klass.__name__} declares a Meta, which would not "
                    f"be read: declare it as class {klass.__name__}(Model, abstract=True)"
                )
            fields = _mixin_fields(klass, evaluate)
            if fields:
                raise ConfigurationError(
                    f"{cls.__name__}: mixin {klass.__name__} declares field(s) "
                    f"{', '.join(fields)}, which would not become columns: declare it "
                    f"as class {klass.__name__}(Model, abstract=True)"
                )
    return list(collected.values())


def merged_meta(cls: type, own: dict[str, Any]) -> dict[str, Any]:
    """`Meta` options for `cls`: for each option, the nearest class that sets it.

    `own` (the class's own `Meta`) is nearest. After it come the abstract
    ancestors in method resolution order. Only abstract records and `own`
    count: a plain mixin's `Meta` is never read (`collect` refuses one before this runs).
    """
    merged = dict(own)
    for klass in cls.__mro__[1:]:
        record = vars(klass).get("__bast_abstract__")
        if record is None:
            continue
        for option, value in record.meta.items():
            merged.setdefault(option, value)
    return merged


def accumulated(cls: type, own: dict[str, Any], option: str) -> Any:
    """A list option that adds up along the hierarchy instead of being replaced.

    Each abstract ancestor's own list, base first in the same order as the
    fields (reversed method resolution order, each ancestor once), then the
    class's own list (from `own`). Used for table-level schema such as
    `Meta.indexes` and `Meta.checks`, which a child may add to but never drop.
    A value that is not a list or tuple is passed through unchanged, so the
    caller's own validation reports it: the result is a list, except for that
    pass-through (hence `Any`).
    """
    items: list[Any] = []
    for klass in reversed(cls.__mro__[1:]):
        record = vars(klass).get("__bast_abstract__")
        if record is not None and option in record.meta:
            items.extend(record.meta[option])
    if option in own:
        value = own[option]
        if not isinstance(value, list | tuple):
            return value
        items.extend(value)  # pyright: ignore[reportUnknownArgumentType]
    return items
