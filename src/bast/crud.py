"""Generated CRUD actions: `Meta.expose` turns a model into ordinary actions.

    class Order(Model):
        ...
        class Meta:
            expose = ["list", "get"]

`generate_crud(Order)` declares `list_orders` and `get_order` as real `Action` subclasses, so
they are registered, validated and run exactly like hand-written actions: through the pipeline,
with policy (`orders.list`, `orders.get`, ... which must be registered: there is no default),
tenancy and audit. Each spec carries `crud_op` for doors that route or name by operation.

Each action's `handle` is a closure whose `__signature__` and `__annotations__` are set from the
model's fields, so `spec_for` derives the input model like it does for a hand-written action.
`update` marks every field with a sentinel default (excluded from serialisation, so the audit
log records only what the client sent): only sent fields are applied, and an explicit null on a
non-nullable field is rejected by validation.
"""

import inspect
from dataclasses import replace
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from pydantic import Field

from bast.actions import Action, ActionSpec, CrudOp, registry, spec_for
from bast._context import Context
from bast._missing_organization import refuse
from bast.errors import ConfigurationError, PolicyDenied
from bast.types import AsString
from bast._naming import snake_case
from bast.models.base import Model
from bast.models.fields import FieldSpec, is_filterable
from bast.models.schema import input_type, is_input, marked_type
from bast.models.ids import in_organization, resolve_filters, resolve_references
from bast.models.query import OffsetPage, Page, page_bounds

_ORDER: tuple[CrudOp, ...] = ("list", "get", "create", "update", "delete")


class _Unset:
    """Default of an `update` field the client did not send."""

    def __repr__(self) -> str:
        return "UNSET"


_UNSET = _Unset()


def generate_crud(model: type[Model]) -> list[ActionSpec]:
    """Declare (once) and return the CRUD actions the model exposes via `Meta.expose`."""
    exposed = model.__bast__.expose
    if "create" in exposed:
        unset = [
            spec.name
            for spec in model.__bast__.fields.values()
            if spec.read_only and not spec.has_default and not spec.nullable and spec.name != model.__bast__.owned_by
        ]
        if unset:
            raise ConfigurationError(
                f"{model.__name__}: read_only field(s) {', '.join(unset)} need a default (or `| None`) "
                "when `create` is exposed: clients cannot send them "
                "(a hidden field is read-only unless declared `read_only=False`)"
            )
    specs: list[ActionSpec] = []
    for op in _ORDER:
        if op not in exposed:
            continue
        name = _action_name(model, op)
        existing = registry.get(name)
        if existing is not None and getattr(existing.action_cls, "__bast_crud_model__", None) is model:
            specs.append(existing)
            continue
        specs.append(spec_for(_declare(model, op)))
    return specs


def _action_name(model: type[Model], op: CrudOp) -> str:
    return f"{op}_{model.__bast__.plural}" if op == "list" else f"{op}_{snake_case(model.__name__)}"


def _words(model: type[Model]) -> tuple[str, str]:
    """(singular, plural) in readable words: `order item`, `order items`."""
    return snake_case(model.__name__).replace("_", " "), model.__bast__.plural.replace("_", " ")


def _description(model: type[Model], op: CrudOp) -> str:
    singular, plural = _words(model)
    article = "an" if singular[0] in "aeiou" else "a"
    return {
        "list": f"List {plural}.",
        "get": f"Get {article} {singular} by id.",
        "create": f"Create {article} {singular}.",
        "update": f"Update {article} {singular}.",
        "delete": f"Delete {article} {singular}.",
    }[op]


def _declare(model: type[Model], op: CrudOp) -> type[Action]:
    singular = snake_case(model.__name__)
    handle = _make_handle(model, op, singular)
    class_name = "".join(part.title() for part in _action_name(model, op).split("_"))
    namespace: dict[str, Any] = {
        "__doc__": _description(model, op),
        "__module__": __name__,
        "__bast_crud_model__": model,
        "policy": f"{model.__bast__.plural}.{op}",
        "mutates": op in ("create", "update", "delete"),
        "tool": op in model.__bast__.tools,
        "cached": model.__bast__.cached.get(op),
        "name": _action_name(model, op),
        "crud_op": op,
        "resource": model,
        "handle": handle,
    }
    return type(class_name, (Action,), namespace)


def _param(name: str, annotation: Any, default: Any = inspect.Parameter.empty) -> inspect.Parameter:
    return inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=annotation)


def _filter_type(model: type[Model], spec: FieldSpec) -> Any:
    """A list filter's annotation: the field's type, or for a belongs-to's `<name>_id` the target's id type. A field
    declared `AsString` or `Id` keeps its marker, so the GraphQL door types its filter as its input and output;
    the action still gets the field's Python type."""
    if spec.relation is not None:
        return input_type(replace(spec, nullable=True), model)
    tp: Any = marked_type(spec)
    if spec.api_type == "string":
        tp = Annotated[tp, AsString]
    return tp | None


def _filter_fields(model: type[Model]) -> list[FieldSpec]:
    return [
        spec
        for spec in model.__bast__.fields.values()
        if is_filterable(spec)
    ]


def _make_handle(model: type[Model], op: CrudOp, singular: str) -> Callable[..., Awaitable[Any]]:
    fields = list(model.__bast__.fields.values())
    # Ruling R16: read-only is never input; nor is a stamp (`ModelInfo.stamps`), which the flush sets from the actor.
    writable = [spec for spec in fields if is_input(model, spec)]
    base = [inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
            inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context)]
    params: list[inspect.Parameter] = []
    returns: Any = None
    handle: Callable[..., Awaitable[Any]]

    if op == "list" and model.__bast__.pagination == "offset":
        params = [_param("page", int | None, None), _param("page_size", int | None, None)]
        params += [_param(spec.name, _filter_type(model, spec), None) for spec in _filter_fields(model)]
        returns = OffsetPage[model]

        async def offset_list_handle(self: Action, ctx: Context, **kwargs: Any) -> Any:
            number = kwargs.pop("page")
            size = kwargs.pop("page_size")
            number = 1 if number is None else number
            held = in_organization(model.query(), model)  # first: a refusal must not depend on what a filter names
            exact = await resolve_filters(model, {key: value for key, value in kwargs.items() if value is not None})
            if exact is None:  # a belongs-to filter names no record this caller can see: no rows, same checks
                number, size = page_bounds(number, size)
                return OffsetPage[Any](items=[], total_count=0, page=number, page_size=size, has_next_page=False)
            return await held.where(**exact).page(number=number, size=size)

        handle = offset_list_handle
    elif op == "list":
        filters = _filter_fields(model)
        params = [_param("first", int | None, None), _param("after", str | None, None)]
        params += [_param(spec.name, _filter_type(model, spec), None) for spec in filters]
        returns = Page[model]

        async def list_handle(self: Action, ctx: Context, **kwargs: Any) -> Any:
            page_args = {key: kwargs.pop(key) for key in ("first", "after")}
            held = in_organization(model.query(), model)  # first: a refusal must not depend on what a filter names
            exact = await resolve_filters(model, {key: value for key, value in kwargs.items() if value is not None})
            if exact is None:  # a belongs-to filter names no record this caller can see
                return Page[Any](items=[], next_cursor=None)
            return await held.where(**exact).paginate(**page_args)

        handle = list_handle
    elif op == "get":
        params = [_param(singular, model)]
        returns = model

        async def get_handle(self: Action, ctx: Context, **kwargs: Any) -> Any:
            return kwargs[singular]

        handle = get_handle
    elif op == "create":
        for spec in writable:
            default: Any = inspect.Parameter.empty
            if spec.default_is_factory:  # `default=uuid4`: called for each call, never one shared value
                default = Field(default_factory=spec.default)
            elif spec.has_default:
                default = spec.make_default()
            elif spec.nullable:
                default = None
            params.append(_param(spec.name, input_type(spec, model), default))
        returns = model
        owned_by = model.__bast__.owned_by

        async def create_handle(self: Action, ctx: Context, **kwargs: Any) -> Any:
            # A tenant model's row gets its organization at the flush. Another row's is found before its links are, so that
            # a call with none is refused for the row.
            owner = {} if owned_by is None else {owned_by: _organization_of(ctx, model)}
            record = model(**{**await resolve_references(model, kwargs), **owner})
            await record.save()
            return record

        handle = create_handle
    elif op == "update":
        params = [_param(singular, model)]
        for spec in writable:
            annotation: Any = input_type(spec, model)
            # A FieldInfo as the default: pydantic uses it as the field (factory default, so no
            # non-serialisable default reaches the JSON schema).
            params.append(_param(spec.name, annotation, Field(default_factory=_new_unset, exclude_if=_is_unset)))
        returns = model

        async def update_handle(self: Action, ctx: Context, **kwargs: Any) -> Any:
            record = kwargs.pop(singular)
            sent = {key: value for key, value in kwargs.items() if value is not _UNSET}
            for key, value in (await resolve_references(model, sent)).items():
                if value is not _UNSET:
                    setattr(record, key, value)
            await record.save()
            return record

        handle = update_handle
    else:
        params = [_param(singular, model)]
        returns = None

        async def delete_handle(self: Action, ctx: Context, **kwargs: Any) -> None:
            await kwargs[singular].delete()

        handle = delete_handle

    clash = {p.name for p in params} & {"self", "ctx"}
    if op == "list":
        reserved = {"page", "page_size"} if model.__bast__.pagination == "offset" else {"first", "after"}
        clash |= {spec.name for spec in fields} & reserved
    if clash:
        raise ConfigurationError(f"{model.__name__}: field(s) {', '.join(sorted(clash))} clash with reserved CRUD parameter names")
    handle.__signature__ = inspect.Signature(base + params, return_annotation=returns)  # pyright: ignore[reportFunctionMemberAccess]
    handle.__annotations__ = {p.name: p.annotation for p in base[1:] + params} | {"return": returns}
    handle.__qualname__ = handle.__name__ = f"{op}_{singular}"
    return handle


def _organization_of(ctx: Context, model: type[Model]) -> int:
    """The call's organization, which a new row of the global `model` belongs to; refused as a tenant model's is when
    the call has none."""
    if ctx.organization_id is None:
        refuse(ctx)
        raise PolicyDenied(f"A {model.__name__} belongs to an organization, and this context has none")
    return ctx.organization_id


def _new_unset() -> Any:
    return _UNSET


def _is_unset(value: Any) -> bool:
    return value is _UNSET
