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

import ast
import inspect
import re
import sys
import types
import typing
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, is_dataclass, replace
from decimal import Decimal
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
from pydantic.errors import PydanticUndefinedAnnotation
from pydantic.fields import FieldInfo

from bast._lazy import is_model_class
from bast._naming import snake_case
from bast.errors import AUDITED_NAME_LENGTH, ConfigurationError
from bast.uploads.upload import DEFAULT_MAX_FILES, Accept, Upload, UploadParam, UploadValue

if TYPE_CHECKING:
    from bast.cache.declare import Cached
    from bast.models.base import Model
    from bast.rate_limits import RateLimit

type CrudOp = Literal["list", "get", "create", "update", "delete"]

registry: dict[str, ActionSpec] = {}
"""Every declared action's spec, by action name."""
displaced: dict[str, ActionSpec] = {}
"""Bast's built-in switchable actions whose name an app action took, by action name (see `candidates`)."""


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
    invalidates: tuple[str, ...] = ()
    """Cache tags the action invalidates in its organization once it commits (see `bast.cache`)."""
    cached: Cached | None = None
    """How the action's result is cached (see `bast.cache.Cached`), its tags resolved; None: not cached."""
    organization_argument: str | None = None
    """The input field that names the organization the action runs in (see `Action.organization_argument`);
    None: the organization header does."""
    across_organizations: tuple[str, ...] = ()
    """The record parameters loaded from any organization (see `Action.across_organizations`)."""
    needs_organization: bool | None = None
    """Whether the action needs an organization (see `Action.needs_organization`); None: worked out per call."""
    switch: str | None = None
    """The switch name (`auth_actions` or `organization_actions`) that turns this built-in off (Bast's own actions
    only); None: not switchable."""
    takes_decimal: bool = False
    """The input holds a `Decimal` somewhere (a parameter, a nested model, a list): REST, MCP and the realtime
    WebSocket's `call` read its JSON with each number's text kept (`bast._json.loads(..., exact_fractions=True)`), so
    a decimal sent as a number is exact."""
    overrides: ActionSpec | None = None
    """For an app's override of a built-in (`class X(InviteMember, override=True)`): the built-in's spec, whose
    `handle` the pipeline runs on the override; None for every other action."""
    extra_model: type[ExtraInput] | None = None
    """An override's `Extra` (an `ExtraInput`): its fields are in `input_model` too; the pipeline takes them off the
    values and hands them to the hooks as one `Extra` instance. None: no `Extra`."""


class Action:
    """Base class for actions. Subclass it, give it a docstring and a `policy`, and define
    `async def handle(self, ctx: Context, ...) -> T`.

    Record parameters (typed as a Model, or `Model | None`) are loaded within the current
    organization before anything else; another organization's id is NotFound, unless the parameter
    is named in `across_organizations`. The `policy` is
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
    cached: ClassVar[Cached | None] = None
    """Cache the result (`bast.cache.Cached`; needs the `cache` feature to do anything): only for an action that
    does not mutate and takes no Upload. The policy still runs on every call."""
    invalidates: ClassVar[tuple[Any, ...]] = ()
    """Cache tags (strings, or Models for their plural) to invalidate in the action's organization once it commits
    (needs the `cache` feature to do anything). Writes through the models invalidate their own tags anyway: this
    is for what they cannot see (raw SQL, data kept elsewhere)."""
    graphql_name: ClassVar[str | None] = None
    """The GraphQL field name, when it must differ from the camel-cased action name: two actions that
    are never served together (by `requires` / `excluded_by`) may share one field name and REST `path`."""
    organization_argument: ClassVar[str | None] = None
    """The input field naming the organization the action runs in, instead of the organization header (e.g.
    `"organization_id"`, a required `int` parameter of `handle`; needs the `organizations` feature, and a policy
    other than "public"). The doors resolve it as they resolve the header, membership and role included,
    before the policy runs; a header naming another organization is refused, and an organization the caller
    is not a member of, or that does not exist, is the same `NotFound`. With public ids (`public_ids`) a client
    names the organization by its public id (an integer is refused), and `handle` still gets its primary key.
    Inherited: set it on an abstract base class to make every tenant action of an app take it."""
    across_organizations: ClassVar[tuple[str, ...]] = ()
    """The record parameters that may be any organization's, by name (e.g. `("invitation",)`), for a global model
    whose rows belong to an organization (`Membership`, `Invitation`, one of yours with an `organization_id` or a
    belongs-to `Organization`). Such a record is otherwise loaded in the caller's organization only, as a tenant
    model's is. The action then says itself who may reach the record: the policy sees the first one only. Needed by
    a public action, which runs in no organization. Not inherited."""
    needs_organization: ClassVar[bool | None] = None
    """What a call that names no organization gets, with the `organizations` feature on. None, the default: Bast works it
    out, and refuses (`organization_required`) a call that reaches an organization's records. True: always refuse, for
    an action Bast cannot see into (raw SQL, code that only reads `ctx.organization_id`); not with a "public" policy.
    False: never refuse, for an action meant to run without one too: an organization's records are then empty, and a
    policy's refusal is the policy's own (a "staff only" action). Inherited."""
    name: ClassVar[str | None] = None
    crud_op: ClassVar[CrudOp | None] = None
    resource: ClassVar[type[Model] | None] = None
    """The model an action is about when it takes no record parameter (generated list/create)."""

    def __init_subclass__(cls, *, abstract: bool = False, override: bool = False, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if override:
            if abstract:
                raise ConfigurationError(f"Action {cls.__name__}: an override cannot be abstract (drop one of the two)")
            _register_override(cls)
            return
        served = next((base for base in cls.__mro__[1:] if "__bast_override_of__" in base.__dict__), None)
        if served is not None:
            # Bast's handle runs the hooks only for the served override: a subclass of it would be an action of its
            # own whose inherited hooks never run.
            raise ConfigurationError(
                f"Action {cls.__name__}: a subclass of the override {served.__qualname__} is refused (its hooks would "
                f"never run); subclass the built-in, or change {served.__qualname__} itself"
            )
        if abstract:
            return
        spec = _build_spec(cls)
        if len(spec.name) > AUDITED_NAME_LENGTH:
            raise ConfigurationError(
                f"Action {cls.__name__}: its name is {len(spec.name)} characters; at most {AUDITED_NAME_LENGTH} "
                "(the audit log's): set a shorter `name`"
            )
        existing = registry.get(spec.name)
        if existing is None:
            if spec.name in displaced and spec.switch is not None:
                raise ConfigurationError(f"Action {spec.name!r} is already registered")
            registry[spec.name] = spec
        elif existing.switch is not None and spec.switch is None:
            displaced[spec.name] = existing  # an app action takes a built-in's name
            registry[spec.name] = spec
        elif existing.switch is None and spec.switch is not None and spec.name not in displaced:
            displaced[spec.name] = spec  # the built-in arrives after the app's action
        else:
            raise ConfigurationError(f"Action {spec.name!r} is already registered")


class ExtraInput(BaseModel):
    """The extra input an override of a built-in declares (`class Extra(ExtraInput)` inside it): its fields join the
    built-in's input, documented and validated on every door, and every hook receives them as `extra`.

    Plain fields only: no alias, validator, serializer, `model_config` or data-taking `default_factory` of its own, no
    record or `Upload` type, and no name the built-in's input already has. `Login` takes none. The fields validate
    before Bast's, so a validator in a field's type sees none of Bast's input. These refusals catch mistakes; app
    code is trusted, and code set on reaching Bast's values through pydantic's internals is the app's to answer for."""

    model_config = ConfigDict(extra="forbid", frozen=True)


_SEALED: Final = (
    "handle", "__init__", "__new__", "__getattribute__", "__getattr__", "__setattr__", "__delattr__",
    "policy", "mutates", "audit_reads", "path", "internal", "requires", "excluded_by", "tool", "tool_description",
    "rate_limits", "cached", "invalidates", "graphql_name", "organization_argument", "across_organizations",
    "needs_organization", "name", "crud_op", "resource",
)  # fmt: skip
"""What an override can never replace (besides every `__bast_*__` name): `handle`, the instance machinery the
pipeline relies on, and every attribute the spec is read from. Checked across the whole MRO (`inspect.getattr_static`),
so a mixin placed before the built-in cannot replace one either."""

_OVERRIDABLE: Final = (
    "InviteMember, LookupInvitation, AcceptInvitation, CancelInvitation, EditInvitation, Login, Register or "
    "RegisterWithoutOrganizations"
)
_ABSENT: Final = object()


def _register_override(cls: type[Action]) -> None:
    """Register `cls` (`override=True`) in place of the built-in it subclasses: its spec is the built-in's, with the
    override as the class the pipeline instantiates; the built-in moves to `displaced`."""
    label = cls.__name__
    if "name" in cls.__dict__:
        raise ConfigurationError(f"Action {label}: an override cannot set `name`: it serves under the built-in's")
    builtin_cls = _overridden(cls, label)
    _check_sealed(cls, builtin_cls, label)
    builtin = spec_for(builtin_cls)
    current = registry.get(builtin.name)
    if current is not None and current.overrides is not None:
        theirs = current.action_cls
        raise ConfigurationError(
            f"Action {label}: Bast's {builtin.name!r} is already overridden by {theirs.__module__}.{theirs.__qualname__}"
        )
    if current is not None and current is not builtin:
        raise ConfigurationError(f"Action {builtin.name!r} is already registered")
    extra, input_model = _extra_input(cls, builtin, label)
    spec = replace(
        builtin,
        action_cls=cls,
        overrides=builtin,
        extra_model=extra,
        input_model=input_model,
        takes_decimal=_holds_decimal(input_model.__pydantic_core_schema__),  # an `Extra` may add a `Decimal`
    )
    displaced[builtin.name] = builtin
    registry[builtin.name] = spec
    type.__setattr__(cls, "__bast_override_of__", builtin_cls)


def _overridden(cls: type[Action], label: str) -> type[Action]:
    """The built-in `cls` overrides: the first of Bast's switchable actions in its MRO that declares hooks. Refused when
    there is none, or a registered action stands between (only abstract bases and mixins may)."""
    for base in cls.__mro__[1:]:
        if base is Action:
            break
        if not issubclass(base, Action):
            continue  # a mixin
        if base.__dict__.get("__bast_switch__") is not None and is_bast_action(base):
            if "__bast_hooks__" not in base.__dict__:
                raise ConfigurationError(
                    f"Action {label}: override=True applies only to {_OVERRIDABLE}; Bast's {base.__name__} has no hooks"
                )
            return base
        if any(spec.action_cls is base for spec in candidates()):
            raise ConfigurationError(
                f"Action {label}: override=True needs a direct subclass of {_OVERRIDABLE} (abstract bases between are "
                f"fine), but {base.__name__} is a registered action of its own"
            )
    raise ConfigurationError(f"Action {label}: override=True applies only to a subclass of {_OVERRIDABLE}")


def _check_sealed(cls: type[Action], builtin: type[Action], label: str) -> None:
    """ConfigurationError when anything in `cls`'s MRO replaces a sealed name (`_SEALED`, any `__bast_*__`) or a
    hook in the wrong shape, or `cls` has a metaclass of its own."""
    if type(cls) is not type(builtin):
        raise ConfigurationError(f"Action {label}: an override cannot have a metaclass of its own")
    names: set[str] = set(_SEALED)
    for base in cls.__mro__:
        names.update(name for name in vars(base) if name.startswith("__bast_") and name.endswith("__"))
    for name in sorted(names):
        if inspect.getattr_static(cls, name, _ABSENT) is not inspect.getattr_static(builtin, name, _ABSENT):
            raise ConfigurationError(f"Action {label}: `{name}` is Bast's and sealed: an override cannot replace it")
    hooks: tuple[str, ...] = builtin.__dict__["__bast_hooks__"]
    for hook in hooks:
        original = builtin.__dict__[hook]
        found = inspect.getattr_static(cls, hook)
        if found is original:
            continue
        expected = list(inspect.signature(original).parameters)[1:]
        if not (inspect.isfunction(found) and inspect.iscoroutinefunction(found)):
            raise ConfigurationError(
                f"Action {label}: the hook `{hook}` must be a plain `async def` method (not a property, static or "
                f"class method), taking ({', '.join(expected)})"
            )
        given = list(inspect.signature(found).parameters)[1:]
        if given != expected:
            raise ConfigurationError(
                f"Action {label}: the hook `{hook}` must take the built-in's parameters ({', '.join(expected)}), "
                f"got ({', '.join(given)})"
            )


def _extra_input(cls: type[Action], builtin: ActionSpec, label: str) -> tuple[type[ExtraInput] | None, type[BaseModel]]:
    """The override's `Extra` and the input model with its fields; (None, the built-in's) without one."""
    declared: object = inspect.getattr_static(cls, "Extra", None)
    if declared is None:
        return None, builtin.input_model
    where = f"Action {label}: Extra"
    if not (isinstance(declared, type) and issubclass(declared, ExtraInput)) or declared is ExtraInput:
        raise ConfigurationError(f"{where} must be a subclass of bast.ExtraInput, got {declared!r}")
    if builtin.name == "login":
        raise ConfigurationError(f"{where}: Login takes no Extra: sign-in input stays email and password")
    extra = declared
    if extra.model_config != ExtraInput.model_config:
        raise ConfigurationError(f"{where} cannot set model_config: its fields are validated as ExtraInput's")
    decorators = extra.__pydantic_decorators__
    if any((decorators.validators, decorators.field_validators, decorators.root_validators,
            decorators.field_serializers, decorators.model_serializers, decorators.model_validators,
            decorators.computed_fields)):  # fmt: skip
        raise ConfigurationError(
            f"{where} cannot have a validator, serializer or computed field: none may see or change Bast's fields"
        )
    # The Extra's fields come first: fields validate in order, and a validator inside an Extra field's type gets
    # the fields validated before it (`info.data`), so it sees none of Bast's input (a token, a password, the
    # role), and what it writes there is replaced when Bast's fields validate after it.
    fields: dict[str, Any] = {}
    for name, info in extra.model_fields.items():
        if name in builtin.input_model.model_fields:
            raise ConfigurationError(f"{where}: the field {name!r} is already the built-in's input")
        if any(getattr(info, alias) is not None for alias in _ALIASES):
            raise ConfigurationError(f"{where}: the field {name!r} cannot have an alias: its input key is its name")
        if info.default_factory_takes_validated_data:
            raise ConfigurationError(
                f"{where}: the field {name!r} cannot have a default_factory that takes the validated data: it would "
                "hold Bast's input once validation ends"
            )
        annotation = info.annotation
        if _mentions_model(annotation) or _mentions(annotation, lambda tp: tp is Upload or tp is UploadValue):
            raise ConfigurationError(f"{where}: the field {name!r} cannot hold a record or an Upload: take an id")
        _refuse_held_record(annotation, f"{where}: the field {name!r}")
        fields[name] = (annotation, info)
    for name, info in builtin.input_model.model_fields.items():
        fields[name] = (info.annotation, info)
    try:
        merged = create_model(f"{label}Input", __config__=_INPUT_CONFIG, **fields)
    except Exception as exc:
        raise ConfigurationError(f"{where} has a field that cannot be validated: {exc}") from exc
    return extra, merged


_EXTRA: Final = "__bast_extra__"


def extra_of(action: Action) -> ExtraInput:
    """The `Extra` the pipeline built for this run of an override (an empty `ExtraInput` when it declares none):
    what Bast's `handle` passes to every hook as `extra`."""
    found: object = vars(action).get(_EXTRA)
    return found if isinstance(found, ExtraInput) else ExtraInput()


def give_extra(action: Action, extra: ExtraInput) -> None:
    """Framework-internal (the pipeline): hand `action` the `Extra` of this run."""
    vars(action)[_EXTRA] = extra


def override_of(cls: type) -> type[Action] | None:
    """The built-in `cls` was registered to override (`override=True`), or None: a hook runs only for such a class."""
    found: object = cls.__dict__.get("__bast_override_of__")
    return cast("type[Action]", found) if isinstance(found, type) else None


def candidates() -> tuple[ActionSpec, ...]:
    """Every spec an app may choose from: the registered ones, then the displaced built-ins, except a built-in an
    override replaces (the override is served in its place, never both)."""
    overridden = {id(spec.overrides) for spec in registry.values() if spec.overrides is not None}
    if not overridden:
        return (*registry.values(), *displaced.values())
    return (*registry.values(), *(spec for spec in displaced.values() if id(spec) not in overridden))


def is_bast_action(cls: type) -> bool:
    """Whether `cls` is one of Bast's own (its module is `bast` or under it), not the app's. A mistake guard, not a
    trust check: any code in the process may name its module `bast.<something>`."""
    module = cls.__module__
    return module == "bast" or module.startswith("bast.")


def is_bast_spec(spec: ActionSpec) -> bool:
    """Whether `spec` is Bast's own action: its class is Bast's, or it is an app's `override=True` of one, served
    under the built-in's name, limits and shared counters (an override is the built-in, extended)."""
    return is_bast_action(spec.overrides.action_cls if spec.overrides is not None else spec.action_cls)


def spec_for(action_cls: type[Action]) -> ActionSpec:
    """The registered ActionSpec of `action_cls`."""
    for spec in (*registry.values(), *displaced.values()):  # an overridden built-in too
        if spec.action_cls is action_cls:
            return spec
    raise ConfigurationError(f"{action_cls.__name__} is not a registered action")


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the action registry on exit (test isolation)."""
    saved = dict(registry)
    saved_displaced = dict(displaced)
    try:
        yield
    finally:
        registry.clear()
        registry.update(saved)
        displaced.clear()
        displaced.update(saved_displaced)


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
            from bast.models.ids import record_ref  # a Model exists, so the model layer is loaded

            ref = record_ref(model)  # the primary key, or the model's public id (`bast.models.ids`)
            fields[field_name] = (ref | None, None) if optional else (ref, ...)
        else:
            _refuse_held_record(annotation, where)
            _refuse_misplaced_as_string(annotation, where)
            field_name = param.name
            fields[field_name] = (annotation, ... if param.default is param.empty else param.default)
    _refuse_misplaced_as_string(hints["return"], f"{label}.handle return type")
    names = [f"{p}_id" if p in record_params else p for p in (param.name for param in params[2:])]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ConfigurationError(f"{label}.handle input fields clash: {', '.join(duplicates)}")

    try:
        input_model: type[BaseModel] = create_model(f"{label}Input", __config__=_INPUT_CONFIG, **fields)
    except Exception as exc:
        raise ConfigurationError(f"{label}.handle has a parameter that cannot be validated: {exc}") from exc

    tool, tool_description = _tool_marking(cls, label)
    organization_argument = _organization_argument(cls, label, policy, input_model, set(record_params), set(upload_params))
    if organization_argument is not None:
        from bast.models.ids import organization_ref  # an organization argument needs the model layer

        # The organization's primary key, or its public id with one; the action still gets the key (pipeline).
        fields[organization_argument] = (organization_ref(), ...)
        input_model = create_model(f"{label}Input", __config__=_INPUT_CONFIG, **fields)
    requires = _feature_names(cls, "requires")
    if organization_argument is not None and "organizations" not in requires:
        requires = (*requires, "organizations")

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
        requires=requires,
        excluded_by=_feature_names(cls, "excluded_by"),
        graphql_name=cls.__dict__.get("graphql_name"),
        tool=tool,
        tool_description=tool_description,
        rate_limits=_rate_limits(cls, label),
        upload_params=upload_params,
        invalidates=_invalidates(cls, label),
        cached=_cached(cls, label, policy, resource, record_params, bool(cls.mutates), upload_params),
        organization_argument=organization_argument,
        across_organizations=_across_organizations(cls, label, record_params),
        needs_organization=_needs_organization(cls, label, policy),
        switch=_switch(cls, label),
        takes_decimal=_holds_decimal(input_model.__pydantic_core_schema__),
    )


def _holds_decimal(schema: Any) -> bool:
    """Whether a Pydantic core schema validates a `Decimal` anywhere in it (nested models, lists, unions and
    definitions included): computed once, when the action is read."""
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("type") == "decimal":  # pyright: ignore[reportUnknownMemberType]
                return True
            stack.extend(node.values())  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        elif isinstance(node, list | tuple):
            stack.extend(node)  # pyright: ignore[reportUnknownArgumentType]
    return False


def _switch(cls: type[Action], label: str) -> str | None:
    """The `__bast_switch__` Bast's own action declares; an app's is ignored."""
    declared: object = cls.__dict__.get("__bast_switch__")
    if declared is None or not is_bast_action(cls):
        return None
    if not isinstance(declared, str):
        raise ConfigurationError(f"Action {label}: __bast_switch__ must be a string, got {declared!r}")
    return declared


def _organization_argument(
    cls: type[Action], label: str, policy: str, input_model: type[BaseModel], records: set[str], uploads: set[str]
) -> str | None:
    """`organization_argument` checked: a required `int` input field of the action's own (not a record or
    upload parameter), on an action that is not public."""
    declared: object = getattr(cls, "organization_argument", None)
    if declared is None:
        return None
    where = f"Action {label}: organization_argument"
    if not isinstance(declared, str):
        raise ConfigurationError(f"{where} must be the name of an input field (or None), got {declared!r}")
    info = input_model.model_fields.get(declared)
    if info is None or declared in uploads or declared.removesuffix("_id") in records:
        raise ConfigurationError(f"{where}: {label}.handle has no input field {declared!r} of its own")
    if info.annotation is not int:
        raise ConfigurationError(f"{where}: the input field {declared!r} must be typed int")
    if not info.is_required():
        raise ConfigurationError(f"{where}: the input field {declared!r} must be required (no default)")
    if policy == "public":
        raise ConfigurationError(f"{where}: a public action runs in no organization, so it cannot take one")
    return declared


def _across_organizations(cls: type[Action], label: str, records: dict[str, type[Model]]) -> tuple[str, ...]:
    """`across_organizations` as the class itself sets it (like `tool`): not inherited, so a subclass reaches other
    organizations' records only when it says so too."""
    declared: object = cls.__dict__.get("across_organizations", ())
    where = f"Action {label}: across_organizations"
    if not isinstance(declared, tuple) or not all(isinstance(each, str) for each in cast(tuple[object, ...], declared)):
        raise ConfigurationError(f"{where} must be a tuple of record parameter names, got {declared!r}")
    names = cast(tuple[str, ...], declared)
    for each in names:
        if each not in records:
            raise ConfigurationError(f"{where}: {label}.handle has no record parameter {each!r}")
    return names


def _needs_organization(cls: type[Action], label: str, policy: str) -> bool | None:
    declared: object = getattr(cls, "needs_organization", None)
    where = f"Action {label}: needs_organization"
    if declared is not None and not isinstance(declared, bool):
        raise ConfigurationError(f"{where} must be True, False or None, got {declared!r}")
    if declared and policy == "public":
        raise ConfigurationError(f"{where}: a public action runs in no organization, so it cannot need one")
    return declared


def _cached(
    cls: type[Action],
    label: str,
    policy: str,
    resource: type[Model] | None,
    record_params: dict[str, type[Model]],
    mutates: bool,
    upload_params: dict[str, UploadParam],
) -> Cached | None:
    declared: object = getattr(cls, "cached", None)
    if declared is None:
        return None
    from bast.cache.declare import Cached

    if not isinstance(declared, Cached):
        raise ConfigurationError(f"Action {label}: `cached` must be a bast.cache.Cached (or None), got {declared!r}")
    if mutates:
        raise ConfigurationError(
            f"Action {label}: only an action that does not write may be cached: set `mutates = False`, or drop `cached`"
        )
    if upload_params:
        raise ConfigurationError(f"Action {label} takes an Upload, so its result cannot be cached")
    if declared.public and policy != "public":
        raise ConfigurationError(
            f"Action {label}: Cached(public=True) lets proxies share the answer between callers, so the policy must "
            "be \"public\""
        )
    if declared.tags is not None:
        return declared
    models = [*([resource] if resource is not None else []), *record_params.values()]
    return declared.with_tags(tuple(dict.fromkeys(model.__bast__.plural for model in models)))


def _invalidates(cls: type[Action], label: str) -> tuple[str, ...]:
    from bast.cache.runtime import tag_names

    tags: object = getattr(cls, "invalidates", ())
    if not isinstance(tags, tuple):
        raise ConfigurationError(f"Action {label}: `invalidates` must be a tuple of cache tags, got {tags!r}")
    try:
        return tuple(tag_names(cast(tuple[Any, ...], tags)))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"Action {label}: `invalidates`: {exc}") from None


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


def runs_with(spec: ActionSpec, features: frozenset[str], *, register_user_only: bool = False) -> bool:
    """Whether an app with `features` serves `spec`: its `requires` are on and its `excluded_by` are off. With
    `register_user_only` (the app's `REGISTER_ORGANIZATION=off`, decided when it is built: `Hooks.register_user_only`)
    the two `register` built-ins and their overrides are matched as if `organizations` were off, so sign-up serves
    the user-only one."""
    if register_user_only and spec.switch == "register":
        features = features - {"organizations"}
    return set(spec.requires) <= features and not set(spec.excluded_by) & features


def ensure_input_complete(spec: ActionSpec) -> None:
    """ConfigurationError unless Pydantic can validate `spec`'s input model.

    Pydantic defers a model whose string forward reference names a class that does not exist yet
    and fails only when it first validates one, so the action would fail on every call. The model
    is rebuilt here as the GraphQL door resolves it (`graphql._model_fields`): against its module
    and the namespace it was defined in, never this one's. The error names the class that holds
    the reference: the deepest incomplete model, TypedDict or dataclass that fails the same way on
    its own."""
    model = spec.input_model
    if model.__pydantic_complete__:
        return
    try:
        # Private, as in `graphql._model_fields`: should a release drop `_types_namespace`, this
        # raises and the app refuses to start; never retried without it (Bast's frame would leak in).
        model.model_rebuild(raise_errors=True, _types_namespace={})
    except Exception as exc:
        culprit = _incomplete_culprit(model, exc, set()) or model
        where = f"Action {spec.action_cls.__name__}: " + (
            f"its input model {model.__qualname__}" if culprit is model else culprit.__qualname__
        )
        if isinstance(exc, PydanticUndefinedAnnotation):
            # A module is named only when it is certainly where the name is looked up: the culprit's
            # annotations (a model's inherited ones too) name it. Through a type alias or a holder the
            # search does not walk (a NamedTuple: the fallback to the input model), it is elsewhere.
            try:
                exact = culprit is not model and exc.name is not None and _annotations_name(culprit, exc.name)
            except Exception:  # noqa: BLE001  (reading annotations runs code on 3.14: never hide the error)
                exact = False
            if exact:
                hint = f"which cannot be resolved in module {culprit.__module__}: define or import it there, at module level"
            else:
                hint = "which cannot be resolved: define or import it at module level where the annotation is written"
            raise ConfigurationError(
                f"{where} refers to {exc.name!r}, {hint} (a class defined later inside a function cannot be found)"
            ) from exc
        reason = (str(exc).splitlines() or [type(exc).__name__])[0]
        raise ConfigurationError(f"{where} cannot be validated: {reason}") from exc


def _incomplete_culprit(tp: Any, error: Exception, seen: set[type]) -> type | None:
    """The deepest model, TypedDict or dataclass reachable from `tp` (through its fields and type
    arguments) whose own resolution fails like `error` (for a missing name: on the same name); None
    if none. A TypedDict's or dataclass's names are resolved with `typing.get_type_hints`, against
    its own module (never this one's); only a missing name is pinned on one of them."""
    for arg in get_args(tp):
        found = _incomplete_culprit(arg, error, seen)
        if found is not None:
            return found
    if not isinstance(tp, type):
        return None
    cls = cast(type[object], tp)
    if cls in seen:
        return None
    seen.add(cls)
    if issubclass(cls, BaseModel):
        # Tried first: a rebuild that fails still swaps the names it did resolve into the fields,
        # so the classes they name can be walked.
        fails = _model_fails_like(cls, error)
        children: list[Any] = [info.annotation for info in cls.model_fields.values()]
    elif _is_typeddict(cls) or is_dataclass(cls):  # standard and Pydantic dataclasses too
        try:
            children = list(typing.get_type_hints(cls, include_extras=True).values())
            fails = False
        except NameError as exc:  # what Pydantic reports as an undefined annotation
            children = []
            fails = isinstance(error, PydanticUndefinedAnnotation) and exc.name == error.name
        except Exception:  # noqa: BLE001
            children, fails = [], False
    else:
        return None
    for child in children:
        found = _incomplete_culprit(child, error, seen)
        if found is not None:
            return found
    return cls if fails else None


def _annotations_name(cls: type, name: str) -> bool:
    """Whether `cls`'s annotations name `name` in a string or `ForwardRef` resolved in `cls`'s
    module (not inside a type alias). A model's inherited fields count: Pydantic resolves them all
    in the subclass's module. A TypedDict's or dataclass's own annotations only."""
    owners: list[type] = [cls]
    if issubclass(cls, BaseModel):
        owners = [base for base in cls.__mro__ if issubclass(base, BaseModel) and base is not BaseModel]
    return any(
        _names(annotation, name, cls.__module__) for owner in owners for annotation in _own_annotations(owner).values()
    )


def _own_annotations(cls: type) -> dict[str, Any]:
    """`cls`'s own annotations, unevaluated: strings and `ForwardRef`s left as written (Python 3.14
    no longer stores them in the class `__dict__`, PEP 649).

    On 3.14 this calls the class's `__annotate__`, running its annotation expressions again: keep it
    on the startup-error path (the hint) only, never on a path every app or request takes."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
    return cls.__dict__.get("__annotations__", {})


def _names(annotation: Any, name: str, module: str) -> bool:
    """Whether `annotation` refers to `name` as a class (not inside a type alias, a `Literal`'s
    values or `Annotated` metadata)."""
    if isinstance(annotation, str):
        return name in _referenced_names(annotation)
    if isinstance(annotation, typing.ForwardRef):
        # A TypedDict lists inherited keys too, their references marked with the parent's module.
        elsewhere = annotation.__forward_module__ not in (None, module)
        return not elsewhere and _names(annotation.__forward_arg__, name, module)
    origin = get_origin(annotation)
    if origin is Literal:
        return False
    args = get_args(annotation)
    if origin is typing.Annotated:
        args = args[:1]
    return any(_names(arg, name, module) for arg in args)


def _referenced_names(text: str) -> set[str]:
    """The names a string annotation refers to: its `Name`s (an attribute chain's leading one), and
    those of the string annotations nested in it; not a `Literal`'s values, call arguments (such as
    `Field(description=...)`) or any other string. Nothing when it does not parse."""
    try:
        tree = ast.parse(text, mode="eval")
    except Exception:  # noqa: BLE001  (SyntaxError, ValueError for a NUL, RecursionError)
        return set()
    found: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            visit(node.value)
        elif isinstance(node, ast.Subscript):
            visit(node.value)
            literal = (isinstance(node.value, ast.Name) and node.value.id == "Literal") or (
                isinstance(node.value, ast.Attribute) and node.value.attr == "Literal"
            )
            if not literal:
                visit(node.slice)
        elif isinstance(node, ast.Call):
            visit(node.func)
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                found.update(_referenced_names(node.value))
        else:
            for child in ast.iter_child_nodes(node):
                visit(child)

    visit(tree)
    return found


def _is_typeddict(cls: type) -> bool:
    """`bast.output_types.is_typeddict`, imported on use: the kernel takes no feature module at import."""
    from bast.output_types import is_typeddict

    return is_typeddict(cls)


def _model_fails_like(model: type[BaseModel], error: Exception) -> bool:
    """Whether rebuilding `model` on its own raises an error like `error` (a missing name: the same name)."""
    if model.__pydantic_complete__:
        return False
    try:
        model.model_rebuild(raise_errors=True, _types_namespace={})
    except PydanticUndefinedAnnotation as exc:
        return isinstance(error, PydanticUndefinedAnnotation) and exc.name == error.name
    except Exception as exc:  # noqa: BLE001
        return type(exc) is type(error)
    return False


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
        raise ConfigurationError(
            f"{where}: a record parameter is `Model` or `Model | None`; for a record in any other shape, take its id instead"
        )
    return None, False


def _refuse_held_record(annotation: Any, where: str) -> None:
    """ConfigurationError when an input field's type holds a Bast model inside an object class (a Pydantic
    model, dataclass or TypedDict, at any depth): a client cannot send a record, only its id. A record held
    that way would declare (a `Model` is a Pydantic type, for results) but could never be filled."""
    found = _held_record(annotation, None, set())
    if found is not None:
        model, holder = found
        held = f"{holder.__qualname__} holds a {model.__name__}" if holder is not None else f"a {model.__name__} inside"
        raise ConfigurationError(
            f"{where}: {held} record, which no client can send: take its id instead "
            f"(a `{snake_case(model.__name__)}_id` field), and load the record in `handle`"
        )


def _held_record(annotation: Any, holder: type | None, seen: set[type]) -> tuple[type[Model], type | None] | None:
    """The first Bast model inside `annotation`, with the nearest object class holding it (None at the
    top), through unions, containers, `Annotated` and the fields of object classes (each class walked
    once, so a recursive class ends); None if there is none."""
    from bast import output_types  # on use: the kernel takes no feature module at import

    if _is_model(annotation):
        return annotation, holder
    origin = get_origin(annotation)
    if origin is Literal:
        return None
    args = get_args(annotation)
    if origin is Annotated:
        args = args[:1]
    for arg in args:
        found = _held_record(arg, holder, seen)
        if found is not None:
            return found
    if not output_types.is_object_output(annotation) or annotation in seen:
        return None
    cls = cast(type, annotation)
    seen.add(cls)
    # None for a class whose annotations cannot be resolved: nothing to walk (`ensure_input_complete` reports it)
    for child in output_types.object_field_types(cls) or ():
        found = _held_record(child, cls, seen)
        if found is not None:
            return found
    return None


def _refuse_misplaced_as_string(annotation: Any, where: str) -> None:
    """ConfigurationError when `AsString` marks anything but a `Decimal` in a parameter's or result's type (in a
    union, a container or a field of an object class, at any depth), as a model field refuses it: on an `int` it
    would make the GraphQL type `String` while every other door sends the number."""
    if _as_string_misplaced(annotation, set()):
        raise ConfigurationError(
            f"{where}: AsString marks a Decimal only (`Annotated[Decimal, AsString]`), not any other type"
        )


def _shown_as_string(metadata: Any) -> bool:
    from bast.types import ApiMarker  # on use: the kernel takes no feature module at import

    return any(isinstance(item, ApiMarker) and item.kind == "string" for item in metadata)


def _as_string_misplaced(annotation: Any, seen: set[Any]) -> bool:
    """Whether `AsString` marks a type other than `Decimal` anywhere inside `annotation`: through unions,
    containers, `Annotated`, type aliases and the fields of object classes (each class and alias walked once, so a
    recursive one ends; a Bast model's own fields are checked when it is declared)."""
    from bast import output_types  # on use: the kernel takes no feature module at import

    if isinstance(annotation, typing.TypeAliasType):
        if annotation in seen:
            return False
        seen.add(annotation)
        return _as_string_misplaced(annotation.__value__, seen)
    origin = get_origin(annotation)
    if origin is Literal:
        return False
    args = get_args(annotation)
    if origin is Annotated:
        if _shown_as_string(annotation.__metadata__) and args[0] is not Decimal:
            return True
        args = args[:1]
    if any(_as_string_misplaced(arg, seen) for arg in args):
        return True
    if _is_model(annotation) or not output_types.is_object_output(annotation) or annotation in seen:
        return False
    cls = cast(type, annotation)
    seen.add(cls)
    for item in output_types.object_fields(cls) or ():  # None: unresolvable, reported elsewhere
        if _shown_as_string(getattr(item.info, "metadata", None) or ()) and item.annotation is not Decimal:
            return True  # a Pydantic field's own `Annotated` items are in its `FieldInfo`
        if _as_string_misplaced(item.annotation, seen):
            return True
    return False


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
