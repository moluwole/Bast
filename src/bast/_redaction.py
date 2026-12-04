"""Hidden-field redaction of audited inputs: the values of every `field(hidden=True)` of an
action's models are replaced by `"[redacted]"`, whatever the field is called.

Key-pattern redaction (`bast.audit.redact`) only knows names such as `password` or `token`; a
hidden field named anything else (`pin_code`) would otherwise reach the audit hook. "The action's
models" are its `resource`, its record parameters' models, and every model whose generated input
model (`Model.input_model()`, create or patch) appears anywhere in its input annotations: as an
argument, in a list, dict or optional, or inside another pydantic model. Values are redacted by
name at any depth of the inputs: a non-hidden key that shares a hidden field's name is redacted
too (over-redacting is safe; leaking is not).

The kernel imports this module, so it never imports `bast.models` (see `bast._lazy`).
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, get_args

from pydantic import BaseModel

from bast._lazy import is_model_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec

REDACTED: Final = "[redacted]"
"""The marker that replaces a redacted value (the same as `bast.audit.REDACTED`)."""

MODEL_TAG: Final = "__bast_model__"
"""The attribute a generated input model (`Model.input_model()`) carries: the Model it was built from."""

_cache: dict[int, tuple["ActionSpec", frozenset[str]]] = {}
"""Hidden names by `id(spec)`, holding the spec so its id is never reused while cached."""


def _hidden_names_of(model: Any) -> set[str]:
    """The hidden fields of a Model: those it declares and those in its current features."""
    info = model.__bast__
    specs = {**info.declared_fields, **info.fields}
    return {name for name, spec in specs.items() if spec.hidden}


def _models_in(annotation: Any, found: set[Any], seen: set[int]) -> None:
    """Add to `found` every Model reachable from `annotation`: a Model, the Model a tagged input
    model was built from, through generic arguments and the fields of nested pydantic models."""
    if id(annotation) in seen:
        return
    seen.add(id(annotation))
    if is_model_class(annotation):
        found.add(annotation)
        return
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        model = annotation.__dict__.get(MODEL_TAG)
        if model is not None:
            found.add(model)
        for info in annotation.model_fields.values():
            _models_in(info.annotation, found, seen)
        return
    for arg in get_args(annotation):
        _models_in(arg, found, seen)


def hidden_field_names(spec: "ActionSpec") -> frozenset[str]:
    """The names of every hidden field of the action's models (computed once per spec)."""
    cached = _cache.get(id(spec))
    if cached is not None and cached[0] is spec:
        return cached[1]
    models: set[Any] = set(spec.record_params.values())
    if spec.resource is not None:
        models.add(spec.resource)
    _models_in(spec.input_model, models, set())
    names: set[str] = set()
    for model in models:
        names |= _hidden_names_of(model)
    result = frozenset(names)
    _cache[id(spec)] = (spec, result)
    return result


def _strip(value: Any, names: frozenset[str], seen: frozenset[int]) -> Any:
    """`value` with every key in `names` redacted, through mappings, lists and tuples."""
    if not isinstance(value, Mapping | list | tuple):
        return value
    if id(value) in seen:  # pyright: ignore[reportUnknownArgumentType]
        return "[circular]"
    seen = seen | {id(value)}  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(value, Mapping):
        return {
            key: REDACTED if key in names else _strip(item, names, seen)
            for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    return [_strip(item, names, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]


def redact_hidden(spec: "ActionSpec", inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `inputs` with the value of every key named like a hidden field of the action's
    models, at any depth, replaced by `"[redacted]"`; the caller's inputs are left unchanged."""
    names = hidden_field_names(spec)
    if not names:
        return dict(inputs)
    return _strip(inputs, names, frozenset())
