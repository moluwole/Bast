"""Secret redaction of audited inputs: the values of every `field(hidden=True)` of an action's
models, and of every input typed as a pydantic secret (`SecretStr`, `SecretBytes`, `Secret[...]`),
are replaced by `"[redacted]"`, whatever the field is called.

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

import weakref
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, cast

from pydantic import Secret, SecretBytes, SecretStr

from bast._lazy import is_model_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec

REDACTED: Final = "[redacted]"
"""The marker that replaces a redacted value (the same as `bast.audit.REDACTED`)."""

MODEL_TAG: Final = "__bast_model__"
"""The attribute a generated input model (`Model.input_model()`) carries: the Model it was built from."""

type _NameCache = dict[int, tuple["weakref.ref[ActionSpec]", frozenset[str]]]

_cache: _NameCache = {}
"""Hidden names by `id(spec)`, with a weak reference to the spec: an entry is used only while it
still names that spec, and is dropped when the spec goes (a registry restored in tests, a reload), so
the cache keeps neither old specs nor their models alive."""

_secret_cache: _NameCache = {}
"""Secret names by `id(spec)`, held the same way."""


def _cached(cache: _NameCache, spec: "ActionSpec") -> frozenset[str] | None:
    entry = cache.get(id(spec))
    return entry[1] if entry is not None and entry[0]() is spec else None


def _remember(cache: _NameCache, spec: "ActionSpec", names: frozenset[str]) -> frozenset[str]:
    key = id(spec)

    def forget(ref: "weakref.ref[ActionSpec]") -> None:
        if cache.get(key, (None,))[0] is ref:  # not an entry made since for a new spec at that id
            del cache[key]

    cache[key] = (weakref.ref(spec, forget), names)
    return names

_FIELD_CONTAINERS: Final = frozenset({"model-fields", "typed-dict", "dataclass-args"})
"""Core schema kinds that hold named fields; a field's own check stops at these, so a model nested
in a field is not itself called secret because one of its fields is."""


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
    cached = _cached(_cache, spec)
    if cached is not None:
        return cached
    models: set[Any] = set(spec.record_params.values())
    if spec.resource is not None:
        models.add(spec.resource)
    _models_in(spec.input_model.__pydantic_core_schema__, models, set())
    names: set[str] = set()
    for model in models:
        names |= _hidden_names_of(model)
    return _remember(_cache, spec, frozenset(names))


def _definitions(schema: Any, found: dict[str, Any], seen: set[int]) -> dict[str, Any]:
    """Every node of a core schema that carries a `ref`, by that ref: what a `definition-ref` node
    points at. Pydantic moves a type used more than once (a `type ApiKey = SecretStr` alias given
    to two fields, a recursive model) into the schema's `definitions` and leaves a reference in its
    place, so a field's own schema does not hold its type."""
    if id(schema) in seen:
        return found
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        ref = node.get("ref")
        if isinstance(ref, str):
            found.setdefault(ref, node)
        for value in node.values():
            _definitions(value, found, seen)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _definitions(item, found, seen)
    return found


def _is_secret_type(schema: Any, seen: set[int], definitions: Mapping[str, Any]) -> bool:
    """Whether a field's core schema is, or wraps (list, dict, optional, ...), a pydantic secret,
    following each `definition-ref` to the type it names (`definitions`, from `_definitions`).

    `SecretStr`, `SecretBytes` and `Secret` carry their class in an `is-instance` node. A bare
    `Secret[T]` carries none: its only marker is pydantic's own serialiser function, matched by
    name (a pydantic internal, pinned by `test_secret_inputs.py`: the bare `Secret[...]` parameter
    and the `dict[str, Secret[int]]` tests fail loudly if a pydantic upgrade renames it)."""
    if id(schema) in seen:
        return False
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        if kind in _FIELD_CONTAINERS:
            return False
        if kind == "definition-ref":
            target = definitions.get(cast(str, node.get("schema_ref")))
            if target is not None and _is_secret_type(target, seen, definitions):
                return True
        cls = node.get("cls")
        if isinstance(cls, type) and issubclass(cls, (Secret, SecretStr, SecretBytes)):
            return True
        if getattr(node.get("function"), "__name__", None) == "_serialize_secret":
            return True
        return any(_is_secret_type(value, seen, definitions) for value in node.values())
    if isinstance(schema, list | tuple):
        items = cast("list[Any] | tuple[Any, ...]", schema)
        return any(_is_secret_type(item, seen, definitions) for item in items)
    return False


def _alias_names(value: Any) -> set[str]:
    """Every string in an alias: a plain name, an `AliasPath` or the choices of an `AliasChoices`
    (pydantic stores them as a string, a list or a list of lists; path indexes are not strings)."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        names: set[str] = set()
        for item in cast("list[Any]", value):
            names |= _alias_names(item)
        return names
    return set()


def _add_secret_field(entry: Mapping[str, Any], name: str, found: set[str]) -> None:
    """Add a secret field's name, and every alias it is sent or dumped under: the audited inputs
    are keyed as the caller sent them, so an aliased secret would otherwise go out in clear."""
    found.add(name)
    found |= _alias_names(entry.get("validation_alias")) | _alias_names(entry.get("serialization_alias"))


def _secret_fields_in(schema: Any, found: set[str], seen: set[int], definitions: Mapping[str, Any]) -> None:
    """Add to `found` the name of every field in a core schema whose type is a pydantic secret,
    at any depth (the same walk as `_models_in`, over the same resolved schema; the definitions
    are walked where they sit, so each model is seen once)."""
    if id(schema) in seen:
        return
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        fields = node.get("fields")
        if kind in ("model-fields", "typed-dict") and isinstance(fields, Mapping):
            for name, entry in fields.items():  # pyright: ignore[reportUnknownVariableType]
                if isinstance(name, str) and _is_secret_type(entry, set(), definitions):
                    _add_secret_field(cast("Mapping[str, Any]", entry), name, found)
        elif kind == "dataclass-args" and isinstance(fields, list):
            for entry in fields:  # pyright: ignore[reportUnknownVariableType]
                name = cast("Mapping[str, Any]", entry).get("name") if isinstance(entry, Mapping) else None
                if isinstance(name, str) and _is_secret_type(entry, set(), definitions):
                    _add_secret_field(cast("Mapping[str, Any]", entry), name, found)
        for value in node.values():
            _secret_fields_in(value, found, seen, definitions)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _secret_fields_in(item, found, seen, definitions)


def secret_field_names(spec: "ActionSpec") -> frozenset[str]:
    """The names to redact from an action's inputs: every hidden field of its models plus every
    field typed as a pydantic secret anywhere in its input model (computed once per spec)."""
    cached = _cached(_secret_cache, spec)
    if cached is not None:
        return cached
    names = set(hidden_field_names(spec))
    schema = spec.input_model.__pydantic_core_schema__
    _secret_fields_in(schema, names, set(), _definitions(schema, {}, set()))
    return _remember(_secret_cache, spec, frozenset(names))


def _strip(value: Any, names: frozenset[str], seen: set[int]) -> Any:
    """`value` with every key in `names` redacted, through mappings, lists and tuples. `seen` holds
    the containers on the path down (one set, added to and taken from, not a copy per level)."""
    if not isinstance(value, Mapping | list | tuple):
        return value
    marker = id(value)  # pyright: ignore[reportUnknownArgumentType]
    if marker in seen:
        return "[circular]"
    seen.add(marker)
    try:
        if isinstance(value, Mapping):
            return {
                key: REDACTED if key in names else _strip(item, names, seen)
                for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
            }
        return [_strip(item, names, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]
    finally:
        seen.discard(marker)


def redact_secrets(spec: "ActionSpec", inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `inputs` with the value of every key named like a secret of the action (see
    `secret_field_names`), at any depth, replaced by `"[redacted]"`; the caller's inputs are left
    unchanged."""
    names = secret_field_names(spec)
    if not names:
        return dict(inputs)
    return _strip(inputs, names, set())


def redact_hidden(spec: "ActionSpec", inputs: Mapping[str, Any]) -> dict[str, Any]:
    """The hidden-field redaction of `inputs` (hidden names only, secret types excluded)."""
    names = hidden_field_names(spec)
    if not names:
        return dict(inputs)
    return _strip(inputs, names, set())
