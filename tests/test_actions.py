"""Actions declare themselves; their ActionSpec is derived from the class and `handle`'s signature."""

import inspect
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Optional, TypedDict

import pytest
from pydantic import BaseModel, ValidationError

from bast import Action, Context
from bast.actions import ActionSpec, registry, spec_for
from bast.errors import ConfigurationError
from bast.types import AsString
from tests.support.shop_actions import ApproveOrder, Checkout, CountOrders, CreateOrderNote
from tests.support.shop_models import Customer, Order


class _IntShown(BaseModel):
    """A nested model holding `AsString` on an `int`."""

    count: Annotated[int, AsString]


class _IntShownDict(TypedDict):
    count: Annotated[int, AsString]


@dataclass
class _IntShownClass:
    count: Annotated[int, AsString]


class _DecimalShown(BaseModel):
    """A nested model holding `AsString` on a `Decimal`."""

    amount: Annotated[Decimal, AsString]


def test_spec_from_signature() -> None:
    spec = spec_for(ApproveOrder)
    assert isinstance(spec, ActionSpec)
    assert spec.name == "approve_order"
    assert spec.verb == "approve"
    assert spec.resource is Order
    assert set(spec.input_model.model_fields) == {"order_id", "note"}
    assert spec.record_params == {"order": Order}
    assert spec.output_type is Order
    assert spec.description == "Approve a pending order."
    assert spec.action_cls is ApproveOrder
    assert (spec.policy, spec.mutates, spec.audit_reads, spec.path) == ("orders.approve", True, False, None)
    assert registry["approve_order"] is spec


def test_input_model_types_and_defaults() -> None:
    model = spec_for(ApproveOrder).input_model
    assert model.model_validate({"order_id": 3}).model_dump() == {"order_id": 3, "note": None}
    with pytest.raises(ValidationError):
        model.model_validate({})
    with pytest.raises(ValidationError):
        model.model_validate({"order_id": 3, "organization_id": 9})  # extra fields are forbidden


def test_verb_and_resource_derivation() -> None:
    note = spec_for(CreateOrderNote)
    assert (note.name, note.verb, note.resource) == ("create_order_note", "create-note", Order)
    checkout = spec_for(Checkout)
    assert (checkout.verb, checkout.resource) == ("checkout", Customer)
    assert checkout.output_type is Order
    assert set(checkout.input_model.model_fields) == {"customer_id", "total"}
    standalone = spec_for(CountOrders)
    assert (standalone.verb, standalone.resource, standalone.record_params) == ("count-orders", None, {})
    assert set(standalone.input_model.model_fields) == set()
    assert standalone.output_type is int


def test_verb_matches_whole_words_only() -> None:
    class ReorderOrder(Action):
        """Reorder."""

        policy = "public"

        async def handle(self, ctx: Context, order: Order) -> None:
            return None

    assert spec_for(ReorderOrder).verb == "reorder"


def test_optional_record_param_and_explicit_name() -> None:
    class TagOrder(Action):
        """Tag an order, maybe."""

        policy = "public"
        name = "orders.tag"
        path = "/orders/tag"
        audit_reads = True
        mutates = False

        async def handle(self, ctx: Context, order: Order | None = None, tag: str = "x") -> None:
            return None

    spec = spec_for(TagOrder)
    assert spec.name == "orders.tag"
    assert spec.path == "/orders/tag"
    assert spec.audit_reads is True
    assert spec.record_params == {"order": Order}
    assert spec.input_model.model_validate({}).model_dump() == {"order_id": None, "tag": "x"}
    assert registry["orders.tag"] is spec


def test_action_without_policy_or_docstring_raises() -> None:
    with pytest.raises(ConfigurationError, match="policy"):

        class NoPolicy(Action):  # pyright: ignore[reportUnusedClass]
            """Has no policy."""

            async def handle(self, ctx: Context) -> None:
                return None

    with pytest.raises(ConfigurationError, match="docstring"):

        class NoDoc(Action):  # pyright: ignore[reportUnusedClass]
            policy = "public"

            async def handle(self, ctx: Context) -> None:
                return None

    assert "no_policy" not in registry and "no_doc" not in registry


def _declare(handle: Any, name: str = "Broken") -> None:
    type(name, (Action,), {"__doc__": "Broken.", "policy": "public", "handle": handle})


def test_bad_handle_signatures_raise() -> None:
    async def star_args(self: Any, ctx: Context, *args: int) -> None: ...
    async def star_kwargs(self: Any, ctx: Context, **kwargs: int) -> None: ...
    async def unannotated(self: Any, ctx: Context, note) -> None: ...  # type: ignore[no-untyped-def]  # noqa: ANN001
    async def no_return(self: Any, ctx: Context, note: str): ...  # type: ignore[no-untyped-def]  # noqa: ANN202
    async def no_ctx(self: Any) -> None: ...
    async def list_of_models(self: Any, ctx: Context, orders: list[Order]) -> None: ...
    async def model_with_default(self: Any, ctx: Context, order: Order = Order()) -> None: ...  # noqa: B008
    async def id_clash(self: Any, ctx: Context, order: Order, order_id: int) -> None: ...
    def not_async(self: Any, ctx: Context) -> None: ...

    handles: list[Any] = [star_args, star_kwargs, no_return, no_ctx, list_of_models, model_with_default, id_clash, not_async]
    handles.append(unannotated)  # pyright: ignore[reportUnknownArgumentType]  (the missing annotation under test)
    for handle in handles:
        with pytest.raises(ConfigurationError):
            _declare(handle)
    with pytest.raises(ConfigurationError, match="handle"):
        type("NoHandle", (Action,), {"__doc__": "None.", "policy": "public"})
    assert "broken" not in registry and "no_handle" not in registry


def test_duplicate_name_raises() -> None:
    with pytest.raises(ConfigurationError, match="approve_order"):

        class ApproveOrder(Action):  # pyright: ignore[reportUnusedClass]
            """Again."""

            policy = "public"

            async def handle(self, ctx: Context) -> None:
                return None

    assert registry["approve_order"].action_cls.__module__ == "tests.support.shop_actions"


def test_registrations_do_not_leak_between_tests() -> None:
    assert "orders.tag" not in registry


def test_string_annotations_resolve() -> None:
    class PriceOrder(Action):
        """Set a price."""

        policy = "public"

        async def handle(self, ctx: Context, order: "Order", total: "Decimal") -> "Order":
            return order

    spec = spec_for(PriceOrder)
    assert spec.output_type is Order
    assert spec.record_params == {"order": Order}
    assert spec.input_model.model_fields["total"].annotation is Decimal


@pytest.mark.parametrize(("length", "accepted"), [(200, True), (201, False)])
def test_an_action_name_longer_than_the_audit_column_is_refused_at_declaration(length: int, accepted: bool) -> None:
    """The audit log keeps an action's name in 200 characters: a longer one would fail its every audit write."""
    long_name = "a" * length

    def declare() -> None:
        class Long(Action):  # pyright: ignore[reportUnusedClass]
            """A long name."""

            policy = "public"
            name = long_name

            async def handle(self, ctx: Context) -> None:
                return None

    if accepted:
        declare()
        assert long_name in registry
    else:
        with pytest.raises(ConfigurationError, match="200"):
            declare()
        assert long_name not in registry


def test_a_follow_up_label_longer_than_the_audit_column_is_refused() -> None:
    from bast._context import system
    from bast.errors import Unauthenticated

    async def work(ctx: Context) -> None:
        return None

    Unauthenticated().after_rollback(work, actor=system("t"), label="x" * 200)
    with pytest.raises(ConfigurationError, match="200"):
        Unauthenticated().after_rollback(work, actor=system("t"), label="x" * 201)


type _ShownTree = list[_ShownTree | Annotated[int, AsString]]


_SHOWN_WRONG: list[Any] = [
    Annotated[int, AsString],
    Annotated[str, AsString],
    list[Annotated[int, AsString]],
    Optional[Annotated[int, AsString]],  # noqa: UP045  (`|` on an `Annotated` alias is no type to the checker)
    _IntShown,
    _IntShownDict,
    _IntShownClass,
    list[_IntShown],
    _ShownTree,
]


@pytest.mark.parametrize(
    "annotation",
    _SHOWN_WRONG,
    ids=["int", "str", "list", "optional", "model-field", "typeddict-key", "dataclass-field", "list-of-models",
         "recursive-alias"],
)
@pytest.mark.parametrize("position", ["parameter", "result"])
def test_as_string_on_anything_but_a_decimal_is_refused(annotation: Any, position: str) -> None:
    """`AsString` marks a `Decimal` only, as on a model field: on an `int` an action would be a GraphQL `String` while
    the other doors send the number."""

    async def handle(self: Any, ctx: Context, *rest: Any) -> Any: ...

    params = [inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD) for name in ("self", "ctx")]
    if position == "parameter":
        params.append(inspect.Parameter("value", inspect.Parameter.POSITIONAL_OR_KEYWORD))
    handle.__signature__ = inspect.Signature(params)  # pyright: ignore[reportFunctionMemberAccess]
    handle.__annotations__ = {"ctx": Context, "value": annotation, "return": None} if position == "parameter" else {
        "ctx": Context, "return": annotation
    }
    with pytest.raises(ConfigurationError, match="AsString marks a Decimal only"):
        _declare(handle, "ShownWrong")
    assert "shown_wrong" not in registry


def test_as_string_on_a_decimal_is_accepted() -> None:
    async def handle(
        self: Any, ctx: Context, value: Annotated[Decimal, AsString] | None, line: _DecimalShown
    ) -> list[Annotated[Decimal, AsString]]: ...

    _declare(handle, "ShownRight")
    assert "shown_right" in registry
    del registry["shown_right"]
