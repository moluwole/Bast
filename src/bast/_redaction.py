"""Hidden-field redaction of audited inputs: the values of every `field(hidden=True)` of an
action's models are replaced by `"[redacted]"`, whatever the field is called.

Key-pattern redaction (`bast.audit.redact`) only knows names such as `password` or `token`; a
hidden field named anything else (`pin_code`) would otherwise reach the audit hook. "The action's
models" are its `resource`, its record parameters' models, and every model whose generated input
model (`Model.input_model()`, create or patch), or a subclass of it, is validated anywhere in the
action's input: found in the input model's resolved pydantic core schema, so a list, dict,
optional, type alias, NewType, TypedDict, dataclass or other pydantic model around it is seen. Values are redacted by
name at any depth of the inputs: a non-hidden key that shares a hidden field's name is redacted
too (over-redacting is safe; leaking is not).

The kernel imports this module, so it never imports `bast.models` (see `bast._lazy`).
"""

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from bast._lazy import is_model_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec

REDACTED: Final = "[redacted]"
"""The marker that replaces a redacted value (the same as `bast.audit.REDACTED`)."""

SENSITIVE_NAME: Final = re.compile(
    r"password|passwd|secret|token|authorization|api[_-]?key|credential|cookie|private[_-]?key|session",
    re.IGNORECASE,
)
"""Key names whose value is never audited (matched against `str(key)`), at any depth."""

MODEL_TAG: Final = "__bast_model__"
"""The attribute a generated input model (`Model.input_model()`) carries: the Model it was built from."""

_cache: dict[int, tuple["ActionSpec", frozenset[str]]] = {}
"""Hidden names by `id(spec)`, holding the spec so its id is never reused while cached."""


def _hidden_names_of(model: Any) -> set[str]:
    """The hidden fields of a Model: those it declares and those in its current features."""
    info = model.__bast__
    specs = {**info.declared_fields, **info.fields}
    return {name for name, spec in specs.items() if spec.hidden}


def _linked_model(cls: type) -> Any:
    """The Model `cls` stands for: itself if it is one, else the Model whose generated input
    model it is or inherits from (the tag is looked up through the MRO), else None."""
    if is_model_class(cls):
        return cls
    for base in cls.__mro__:
        model = base.__dict__.get(MODEL_TAG)
        if model is not None:
            return model
    return None


def _models_in(schema: Any, found: set[Any], seen: set[int]) -> None:
    """Add to `found` the Model linked to every class in a pydantic core schema.

    The core schema is what pydantic actually validates and dumps: type aliases, NewTypes and
    forward references are already resolved, and every model, dataclass and TypedDict node carries
    its concrete class under `cls`, so no annotation form needs a case of its own. Every key is
    walked, `metadata` included: field and parameter names share the mappings with schema keys."""
    if id(schema) in seen:
        return
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        for key, value in schema.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "cls" and isinstance(value, type):
                model = _linked_model(value)
                if model is not None:
                    found.add(model)
                continue
            _models_in(value, found, seen)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _models_in(item, found, seen)


def hidden_field_names(spec: "ActionSpec") -> frozenset[str]:
    """The names of every hidden field of the action's models (computed once per spec)."""
    cached = _cache.get(id(spec))
    if cached is not None and cached[0] is spec:
        return cached[1]
    models: set[Any] = set(spec.record_params.values())
    if spec.resource is not None:
        models.add(spec.resource)
    _models_in(spec.input_model.__pydantic_core_schema__, models, set())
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


def _strip_names(value: Any, seen: frozenset[int]) -> Any:
    """`value` with the value of every key matching `SENSITIVE_NAME` redacted, through mappings,
    lists and tuples (tuples become lists); other values are kept as they are."""
    if not isinstance(value, Mapping | list | tuple):
        return value
    if id(value) in seen:  # pyright: ignore[reportUnknownArgumentType]
        return "[circular]"
    seen = seen | {id(value)}  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(value, Mapping):
        return {  # pyright: ignore[reportUnknownVariableType]
            key: REDACTED if SENSITIVE_NAME.search(str(key)) else _strip_names(item, seen)  # pyright: ignore[reportUnknownArgumentType]
            for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    return [_strip_names(item, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]


def redact_names(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `inputs` with the value of every key whose name matches `SENSITIVE_NAME`, at any
    depth, replaced by `"[redacted]"`; the caller's inputs are left unchanged."""
    return _strip_names(inputs, frozenset())


def audit_inputs(inputs: Mapping[str, Any], spec: "ActionSpec | None" = None) -> dict[str, Any]:
    """The inputs as every audit sink may see them: hidden fields of the action's models (when
    `spec` is given) and sensitive key names redacted."""
    if spec is None:
        return redact_names(inputs)
    return redact_names(redact_hidden(spec, inputs))
