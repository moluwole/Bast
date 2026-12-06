"""Actions: the one way to do something in Bast, and the ActionSpec every door is generated from.

    class ApproveOrder(Action):
        \"\"\"Approve a pending order.\"\"\"

        policy = "orders.approve"

        async def handle(self, ctx: Context, order: Order, note: str | None = None) -> Order:
            ...

Declaring the class validates it and registers its `ActionSpec`. The spec comes from the class
(docstring, ClassVars) and from `handle`'s signature: the first parameter after `self` receives
the Context; a parameter typed as a Model (or `Model | None`) becomes the input field
`<param>_id: int` and is loaded, org-scoped, before the policy runs; a parameter typed `Upload`,
`Upload | None` or `list[Upload]` (optionally `Annotated` with `Accept(...)`) becomes an upload field
(see `bast.uploads`), recorded in `upload_params`; every other parameter becomes a validated input
field with its default. Input models forbid unknown fields.
"""

from __future__ import annotations

import inspect
import re
import sys
import types
import typing
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    TypeGuard,
    Union,
    cast,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic.fields import FieldInfo

from bast._lazy import is_model_class
from bast._naming import snake_case
from bast.errors import AUDITED_NAME_LENGTH, ConfigurationError
from bast.uploads.upload import DEFAULT_MAX_FILES, Accept, Upload, UploadParam, UploadValue

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.rate_limits import RateLimit

type CrudOp = Literal["list", "get", "create", "update", "delete"]

registry: dict[str, ActionSpec] = {}
"""Every declared action's spec, by action name."""


@dataclass(frozen=True)
class ActionSpec:
    """Everything a door (REST, GraphQL, tools) needs to expose and run an action."""

    name: str
    description: str
    action_cls: type[Action]
    input_model: type[BaseModel]
    output_type: Any
    record_params: dict[str, type[Model]]
    resource: type[Model] | None
    verb: str
    policy: str
    mutates: bool
    audit_reads: bool
    path: str | None
    crud_op: CrudOp | None = None
    """For generated CRUD actions: which operation this is (doors route and name by it)."""
    internal: bool = False
    """Never exposed by a door (REST, GraphQL); callable from code via `run_action`."""
    requires: tuple[str, ...] = ()
    """The features (see `bast.modules`) the action needs; an app without one of them does not serve it."""
    excluded_by: tuple[str, ...] = ()
    """Features that replace the action; an app with one of them does not serve it."""
    graphql_name: str | None = None
    """The GraphQL field name when it is not the camel-cased `name` (see `Action.graphql_name`)."""
    tool: bool = False
    """Marked as a tool: the MCP door offers it to AI clients."""
    tool_description: str | None = None
    """What the MCP door tells an AI client the tool does, when that should differ from the docstring."""
    rate_limits: tuple[RateLimit, ...] | None = None
    """The action's declared limits (see `bast.rate_limits`); None: none declared, so the app default applies."""
    upload_params: dict[str, UploadParam] = field(default_factory=lambda: {})
    """The `Upload` parameters, by name: their input fields take an upload reference (see `bast.uploads`)."""


class Action:
    """Base class for actions. Subclass it, give it a docstring and a `policy`, and define
    `async def handle(self, ctx: Context, ...) -> T`.

    Record parameters (typed as a Model, or `Model | None`) are loaded within the current
    organization before anything else; another organization's id is NotFound. The `policy` is
    checked against the **first** record parameter's record only (None when it is optional and
    absent). Additional record parameters are org-scoped but NOT policy-checked: authorise them
    inside `handle()` (for example `await policies.check("customers.edit", ctx.actor, customer)`).

    `handle` is deliberately not declared here: each action's signature is its own input schema.
    Pass `abstract=True` (`class Base(Action, abstract=True)`) for a shared base that is not an
    action itself.
    """

    policy: ClassVar[str]
    mutates: ClassVar[bool] = True
    audit_reads: ClassVar[bool] = False
    path: ClassVar[str | None] = None
    internal: ClassVar[bool] = False
    """True for actions only code may run: no door (REST, GraphQL) exposes them."""
    requires: ClassVar[tuple[str, ...]] = ()
    """The features the action needs (e.g. `("mail",)`): an app without one of them does not serve it."""
    excluded_by: ClassVar[tuple[str, ...]] = ()
    """Features that replace the action (e.g. `("organizations",)`): an app with one does not serve it."""
    tool: ClassVar[bool] = False
    """True to offer the action as a tool on the MCP door (never with `internal`). Not inherited: a subclass
    of a tool is a tool only when it says so too."""
    tool_description: ClassVar[str | None] = None
    """What an AI client is told the tool does, when that should differ from the docstring (needs `tool = True`;
    not inherited)."""
    rate_limits: ClassVar[tuple[RateLimit, ...] | None] = None
    """Limits on how often the action may run (needs the `rate_limits` feature to be enforced). None: none
    declared, so the app's `default` applies; `()`: explicitly unlimited."""
    graphql_name: ClassVar[str | None] = None
    """The GraphQL field name, when it must differ from the camel-cased action name: two actions that
    are never served together (by `requires` / `excluded_by`) may share one field name and REST `path`."""
    name: ClassVar[str | None] = None
    crud_op: ClassVar[CrudOp | None] = None
    resource: ClassVar[type[Model] | None] = None
    """The model an action is about when it takes no record parameter (generated list/create)."""

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if abstract:
            return
        spec = _build_spec(cls)
        if len(spec.name) > AUDITED_NAME_LENGTH:
            raise ConfigurationError(
                f"Action {cls.__name__}: its name is {len(spec.name)} characters; at most {AUDITED_NAME_LENGTH} "
                "(the audit log's): set a shorter `name`"
            )
        if spec.name in registry:
            raise ConfigurationError(f"Action {spec.name!r} is already registered")
        registry[spec.name] = spec


def spec_for(action_cls: type[Action]) -> ActionSpec:
    """The registered ActionSpec of `action_cls`."""
    for spec in registry.values():
        if spec.action_cls is action_cls:
            return spec
    raise ConfigurationError(f"{action_cls.__name__} is not a registered action")


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the action registry on exit (test isolation)."""
    saved = dict(registry)
    try:
        yield
    finally:
        registry.clear()
        registry.update(saved)


# --- building the spec ---------------------------------------------------------------------------

_INPUT_CONFIG = ConfigDict(extra="forbid")


def _build_spec(cls: type[Action]) -> ActionSpec:
    label = cls.__name__
    description = inspect.cleandoc(cls.__doc__ or "")
    if not description:
        raise ConfigurationError(f"Action {label} needs a docstring: it is the action's description")
    policy = getattr(cls, "policy", None)
    if not isinstance(policy, str) or not policy:
        raise ConfigurationError(f"Action {label} must set `policy` to a policy name")
    handle = getattr(cls, "handle", None)
    if handle is None:
        raise ConfigurationError(f"Action {label} must define `async def handle(self, ctx, ...)`")
    if not inspect.iscoroutinefunction(handle):
        raise ConfigurationError(f"{label}.handle must be an async function")

    hints = _type_hints(cls, handle)
    params = list(inspect.signature(handle).parameters.values())
    if len(params) < 2:
        raise ConfigurationError(f"{label}.handle must take `self` and `ctx: Context` first")
    if "return" not in hints:
        raise ConfigurationError(f"{label}.handle needs a return annotation (`-> None` if it returns nothing)")

    record_params: dict[str, type[Model]] = {}
    upload_params: dict[str, UploadParam] = {}
    fields: dict[str, Any] = {}
    for param in params[2:]:
        where = f"{label}.handle parameter {param.name!r}"
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD, param.POSITIONAL_ONLY):
            raise ConfigurationError(f"{where}: *args, **kwargs and positional-only parameters are not supported")
        if param.name not in hints:
            raise ConfigurationError(f"{where} needs a type annotation")
        annotation = hints[param.name]
        upload = _upload_param(param.name, annotation, where)
        if upload is not None:
            upload_param, field_type = upload
            if param.default is not param.empty and not (upload_param.optional and param.default is None):
                raise ConfigurationError(f"{where}: an Upload parameter may only default to None, as `Upload | None`")
            upload_params[param.name] = upload_param
            fields[param.name] = (field_type, None if upload_param.optional else ...)
            continue
        model, optional = _record_type(annotation, where)
        if model is not None:
            if param.default is not param.empty and not (optional and param.default is None):
                raise ConfigurationError(f"{where}: a record parameter may only default to None")
            record_params[param.name] = model
            field_name = f"{param.name}_id"
            fields[field_name] = (int | None, None) if optional else (int, ...)
        else:
            field_name = param.name
            fields[field_name] = (annotation, ... if param.default is param.empty else param.default)
    names = [f"{p}_id" if p in record_params else p for p in (param.name for param in params[2:])]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ConfigurationError(f"{label}.handle input fields clash: {', '.join(duplicates)}")

    try:
        input_model: type[BaseModel] = create_model(f"{label}Input", __config__=_INPUT_CONFIG, **fields)
    except Exception as exc:
        raise ConfigurationError(f"{label}.handle has a parameter that cannot be validated: {exc}") from exc

    tool, tool_description = _tool_marking(cls, label)

    resource = next(iter(record_params.values()), None) or cls.__dict__.get("resource")
    explicit_name = cls.__dict__.get("name")
    return ActionSpec(
        name=explicit_name if isinstance(explicit_name, str) and explicit_name else snake_case(label),
        description=description,
        action_cls=cls,
        input_model=input_model,
        output_type=hints["return"],
        record_params=record_params,
        resource=resource,
        verb=_verb(label, resource),
        policy=policy,
        mutates=bool(cls.mutates),
        audit_reads=bool(cls.audit_reads),
        path=cls.path,
        crud_op=cls.__dict__.get("crud_op"),
        internal=bool(cls.internal),
        requires=_feature_names(cls, "requires"),
        excluded_by=_feature_names(cls, "excluded_by"),
        graphql_name=cls.__dict__.get("graphql_name"),
        tool=tool,
        tool_description=tool_description,
        rate_limits=_rate_limits(cls, label),
        upload_params=upload_params,
    )


def _tool_marking(cls: type[Action], label: str) -> tuple[bool, str | None]:
    """`tool` and `tool_description` as the class itself sets them (like `name`): not inherited, so a
    subclass of a tool is a tool only when it says `tool = True`."""
    tool: object = cls.__dict__.get("tool", False)
    if not isinstance(tool, bool):
        raise ConfigurationError(f"Action {label}: `tool` must be True or False, got {tool!r}")
    description: object = cls.__dict__.get("tool_description", None)
    if description is not None and not isinstance(description, str):
        raise ConfigurationError(f"Action {label}: `tool_description` must be a string, got {description!r}")
    if description is not None and not tool:
        raise ConfigurationError(f"Action {label} sets `tool_description` but not `tool = True`: add it or drop the description")
    if tool and cls.internal:
        raise ConfigurationError(f"Action {label} is `internal`, so it cannot be a tool: no door exposes it")
    return tool, inspect.cleandoc(description).strip() if description is not None else None


def _rate_limits(cls: type[Action], label: str) -> tuple[RateLimit, ...] | None:
    from bast.rate_limits import RateLimit

    limits: object = getattr(cls, "rate_limits", None)
    if limits is None:
        return None
    if not isinstance(limits, tuple) or not all(isinstance(limit, RateLimit) for limit in cast(tuple[object, ...], limits)):
        raise ConfigurationError(f"Action {label}: `rate_limits` must be a tuple of RateLimit (or None), got {limits!r}")
    return cast(tuple[RateLimit, ...], limits)


def _feature_names(cls: type[Action], attribute: str) -> tuple[str, ...]:
    from bast.modules import FEATURES

    names: object = getattr(cls, attribute, ())
    if not isinstance(names, tuple) or not all(name in FEATURES for name in cast(tuple[object, ...], names)):
        raise ConfigurationError(
            f"{cls.__name__}.{attribute} must be a tuple of feature names ({', '.join(FEATURES)}), got {names!r}"
        )
    return cast(tuple[str, ...], names)


def runs_with(spec: ActionSpec, features: frozenset[str]) -> bool:
    """Whether an app with `features` serves `spec`: its `requires` are on and its `excluded_by` are off."""
    return set(spec.requires) <= features and not set(spec.excluded_by) & features


def _type_hints(cls: type, handle: Any) -> dict[str, Any]:
    module = sys.modules.get(cls.__module__)
    module_globals: dict[str, Any] = dict(vars(module)) if module is not None else {}
    try:
        return typing.get_type_hints(handle, globalns=module_globals, include_extras=True)
    except Exception as exc:
        raise ConfigurationError(f"{cls.__name__}.handle has annotations that cannot be resolved: {exc}") from exc


def _is_model(tp: Any) -> TypeGuard[type[Model]]:
    return is_model_class(tp)


def _mentions_model(annotation: Any) -> bool:
    return _is_model(annotation) or any(_mentions_model(arg) for arg in get_args(annotation))


def _mentions(annotation: Any, wanted: Callable[[Any], bool]) -> bool:
    """Whether `annotation`, or any type argument or `Annotated` metadata inside it, is `wanted`."""
    return wanted(annotation) or any(_mentions(arg, wanted) for arg in get_args(annotation))


def _upload_param(name: str, annotation: Any, where: str) -> tuple[UploadParam, Any] | None:
    """The UploadParam and the input-field type of an `Upload` parameter; None for any other
    parameter. ConfigurationError for `Upload` in any other form, and for `Accept` on a non-upload."""
    base, metadata = annotation, ()
    if get_origin(annotation) is Annotated:
        base, *rest = get_args(annotation)
        metadata = tuple(rest)
    accepts = [item for item in metadata if isinstance(item, Accept)]
    others = [item for item in metadata if not isinstance(item, Accept)]
    many = optional = False
    if base is Upload:
        pass
    elif get_origin(base) is list and get_args(base) == (Upload,):
        many = True
    elif get_origin(base) in (Union, types.UnionType) and set(get_args(base)) == {Upload, type(None)}:
        optional = True
    elif _mentions(annotation, lambda tp: tp is Upload):
        raise ConfigurationError(
            f"{where}: an Upload parameter is `Upload`, `Upload | None` or `list[Upload]`, optionally "
            "`Annotated` with Accept(...); Upload cannot sit inside other types"
        )
    elif _mentions(annotation, lambda tp: isinstance(tp, Accept)):
        raise ConfigurationError(f"{where}: Accept(...) applies only to an Upload parameter")
    else:
        return None
    if len(accepts) > 1:
        raise ConfigurationError(f"{where}: give at most one Accept(...)")
    for item in others:
        _check_upload_metadata(item, where)
    accept = accepts[0] if accepts else None
    if accept is not None and accept.max_files is not None and not many:
        raise ConfigurationError(f"{where}: Accept(max_files=...) applies only to list[Upload]")
    value: Any = UploadValue  # a runtime type expression, built from parts below
    field_type: Any = list[value] if many else value | None if optional else value
    max_files = None
    if many:
        # Refused as invalid input before any file is looked at: each one may cost a disk round trip.
        max_files = DEFAULT_MAX_FILES if accept is None or accept.max_files is None else accept.max_files
        field_type = Annotated[field_type, Field(max_length=max_files)]
    if others:
        field_type = Annotated[field_type, *others]
    return UploadParam(name=name, many=many, optional=optional, accept=accept, max_files=max_files), field_type


_ALIASES: Final = ("alias", "validation_alias", "serialization_alias")
_UPLOAD_FIELD_ARGS: Final = ("description", "title", "examples")
"""The `Field(...)` arguments an Upload parameter may set: they only document it."""
_UPLOAD_FIELD_DOCS: Final = frozenset({*_UPLOAD_FIELD_ARGS, "annotation"})
"""The public `FieldInfo` slots not compared with a blank `Field()`: the documenting ones, and
`annotation` (pydantic's own, not an argument a `Field` in `Annotated` sets). Every other public slot
must keep the value a blank `Field()` has (refused by default)."""


def _check_upload_metadata(item: Any, where: str) -> None:
    """Refuse `Annotated` metadata on an Upload parameter other than Accept and a `Field` that only
    documents it (description, title, examples): anything else (a validator, a default, a constraint,
    an alias, or any public `FieldInfo` slot, present or future) could replace the upload validator,
    rename the input key, or change how it is dumped or shown."""
    if isinstance(item, FieldInfo):
        if any(getattr(item, name) is not None for name in _ALIASES):
            raise ConfigurationError(f"{where}: an Upload parameter cannot have an alias: its input key is its name")
        blank = Field()
        slots: tuple[str, ...] = FieldInfo.__slots__
        if all(
            _same(getattr(item, name, None), getattr(blank, name, None))
            for name in slots
            if not name.startswith("_") and name not in _UPLOAD_FIELD_DOCS
        ):
            return
    raise ConfigurationError(
        f"{where}: an Upload parameter takes only Accept(...) and a Field(...) that sets nothing but "
        f"{', '.join(_UPLOAD_FIELD_ARGS[:-1])} or {_UPLOAD_FIELD_ARGS[-1]} as Annotated metadata: anything else "
        "could change how the upload is validated"
    )


def _same(value: Any, blank: Any) -> bool:
    """Whether a `FieldInfo` slot holds its blank value (an odd `__eq__` counts as different)."""
    if value is blank:
        return True
    try:
        return bool(value == blank)
    except Exception:
        return False


def _record_type(annotation: Any, where: str) -> tuple[type[Model] | None, bool]:
    """(model, optional) when `annotation` is `Model` or `Model | None`; (None, False) for plain values."""
    if _is_model(annotation):
        return annotation, False
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = get_args(annotation)
        rest = [arg for arg in args if arg is not type(None)]
        if len(rest) == 1 and len(rest) < len(args) and _is_model(rest[0]):
            return rest[0], True
    if _mentions_model(annotation):
        raise ConfigurationError(f"{where}: only `Model` or `Model | None` record parameters are supported")
    return None, False


def _words(name: str) -> list[str]:
    return snake_case(name).split("_")


def _verb(class_name: str, resource: type[Model] | None) -> str:
    """The class name without the resource's name (whole words), kebab-cased."""
    words = _words(class_name)
    if resource is not None:
        target = _words(resource.__name__)
        for i in range(len(words) - len(target) + 1):
            if words[i : i + len(target)] == target and len(words) > len(target):
                words = words[:i] + words[i + len(target) :]
                break
    return re.sub(r"_+", "-", "_".join(words))
