"""An action whose input names a class that cannot be resolved stops the app at startup.

Pydantic defers a model whose string forward reference names a class that does not exist yet, and
raises (`class-not-fully-defined`) only when it first validates one: so the app started, and every
call to the action was a 500. `Bast(...)` now completes every input model of an action it runs and
refuses to start, naming the action, the model and the missing name, when one cannot be completed.

Each test runs its classes in a fresh module (as `tests/test_graphql_inputs.py` does), so no other
test can have rebuilt the models first, in a fresh process's registries (`fresh_process`), and the
actions leave the registry when the test ends.
"""

import sys
import types
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from bast import Action, Bast, Context, Settings
from bast import graphql as graphql_door
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.errors import ConfigurationError

_modules = iter(range(1_000_000))


@pytest.fixture(autouse=True)
def isolated(fresh_process: None) -> Iterator[None]:
    """Only Bast's own models and actions registered (no other test's broken or model-needing ones),
    and this test's actions forgotten afterwards."""
    with _registry_snapshot():
        yield


def run_module(monkeypatch: pytest.MonkeyPatch, source: str) -> Any:
    """`source` run as a new module, registered in `sys.modules` (Pydantic resolves names there)."""
    name = f"tests._input_completeness_{next(_modules)}"
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    exec(source, module.__dict__)  # noqa: S102
    return module


def build(features: list[str] | None = None) -> Bast:
    return Bast(modules=[], features=features or [], settings=Settings())


HEADER = """
from typing import TypedDict

from pydantic import BaseModel, Field

from bast import Action, Context
"""


def test_an_unresolvable_forward_reference_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    module = run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Ghost"


class PlaceOrder(Action):
    """Place an order."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> None:
        return None
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "PlaceOrder" in message and "Order refers to 'Ghost'" in message
    assert f"cannot be resolved in module {module.__name__}: define or import it there" in message


async def test_a_reference_resolved_later_in_the_module_starts_and_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    module = run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Customer"


class PlaceOrder(Action):
    """Place an order."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> str:
        return order.customer.name


class Customer(BaseModel):
    name: str = Field(min_length=1)
''',
    )
    assert not spec_for(module.PlaceOrder).input_model.__pydantic_complete__
    app = build()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ok = await client.post("/api/place-order", json={"order": {"customer": {"name": "Ada"}}})
        assert ok.status_code == 200 and ok.json() == "Ada"
        bad = await client.post("/api/place-order", json={"order": {"customer": {"name": ""}}})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_error"


def test_the_missing_name_is_reported_on_the_nested_model_that_holds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Customer"


class PlaceOrder(Action):
    """Place an order."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> None:
        return None


class Customer(BaseModel):
    address: "Ghost"
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "PlaceOrder" in message and "Customer refers to 'Ghost'" in message
    assert "Order refers" not in message and "PlaceOrderInput" not in message


def test_a_typeddict_key_naming_a_missing_class_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    run_module(
        monkeypatch,
        HEADER
        + '''
class Basket(TypedDict):
    item: "Ghost"


class Fill(Action):
    """Fill a basket."""

    policy = "public"

    async def handle(self, ctx: Context, basket: Basket | None = None) -> None:
        return None
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Fill" in message and "Basket refers to 'Ghost'" in message


def test_a_local_class_named_before_it_exists_stops_startup() -> None:
    """Pydantic keeps the namespace of the function a model is defined in as it was then: a local
    class defined after the model is never found (the GraphQL door's rule too)."""

    class Early(BaseModel):
        late: "Late"

    class Hold(Action):
        """Hold."""

        policy = "public"

        async def handle(self, ctx: Context, early: Early) -> None:
            return None

    class Late(BaseModel):
        value: int

    assert Late.model_fields and spec_for(Hold)
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Hold" in message and "Early refers to 'Late'" in message
    assert f"in module {__name__}: define or import it there" in message
    assert "a class defined later inside a function cannot be found" in message


def test_a_forward_reference_to_an_unvalidatable_class_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Opaque` exists by startup, but Pydantic has no schema for a plain class: the deferred model
    was not refused when the action was defined, so startup refuses it (not a raw Pydantic error)."""
    run_module(
        monkeypatch,
        HEADER
        + '''
class Odd(BaseModel):
    opaque: "Opaque"


class Keep(Action):
    """Keep."""

    policy = "public"

    async def handle(self, ctx: Context, odd: Odd) -> None:
        return None


class Opaque:
    """A plain class."""
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Keep" in message and "Odd" in message and "Opaque" in message


def test_an_action_the_app_does_not_run_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Ghost"


class Audited(Action):
    """Only with the audit feature."""

    policy = "public"
    requires = ("audit",)

    async def handle(self, ctx: Context, order: Order) -> None:
        return None


class Bare(Action):
    """Only without the mail feature."""

    policy = "public"
    excluded_by = ("mail",)

    async def handle(self, ctx: Context, order: Order) -> None:
        return None
''',
    )
    build(["mail"])  # starts: neither action runs


def test_a_valid_app_builds_the_same_graphql_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    module = run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Customer"


class PlaceOrder(Action):
    """Place an order."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> None:
        return None


class Customer(BaseModel):
    name: str
''',
    )
    app = build()
    sdl = str(app.graphql_schema)
    assert "placeOrder(order: OrderInput!)" in sdl
    assert "  customer: CustomerInput!\n" in sdl and "JSON" not in sdl.split("input OrderInput", 1)[1].split("}", 1)[0]
    assert sdl == str(graphql_door.build_schema(app.specs))
    assert isinstance(module.Customer, type) and issubclass(module.Customer, BaseModel)


DATACLASS_HEADER = """
import dataclasses

import pydantic
from pydantic import BaseModel

from bast import Action, Context
"""


@pytest.mark.parametrize("decorator", ["dataclasses.dataclass", "pydantic.dataclasses.dataclass"])
def test_the_missing_name_is_reported_on_the_dataclass_that_holds_it(monkeypatch: pytest.MonkeyPatch, decorator: str) -> None:
    run_module(
        monkeypatch,
        DATACLASS_HEADER
        + f'''
@{decorator}
class Item:
    x: "Ghost"


class Stock(Action):
    """Stock an item."""

    policy = "public"

    async def handle(self, ctx: Context, item: Item) -> None:
        return None
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Action Stock: Item refers to 'Ghost'" in message and "StockInput" not in message


def test_a_model_inside_a_dataclass_is_searched_for_the_missing_name(monkeypatch: pytest.MonkeyPatch) -> None:
    run_module(
        monkeypatch,
        DATACLASS_HEADER
        + '''
@dataclasses.dataclass
class Crate:
    item: "Item"


class Stock(Action):
    """Stock a crate."""

    policy = "public"

    async def handle(self, ctx: Context, crate: Crate) -> None:
        return None


class Item(BaseModel):
    x: "Ghost"
''',
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Action Stock: Item refers to 'Ghost'" in message


def test_a_rebuild_refusing_the_namespace_argument_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Should a Pydantic release drop the private `_types_namespace` argument, startup refuses the
    action (naming it), and the rebuild is never retried without it (that would resolve names in
    Bast's frame)."""
    module = run_module(
        monkeypatch,
        HEADER
        + '''
class Order(BaseModel):
    customer: "Customer"


class PlaceOrder(Action):
    """Place an order."""

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> None:
        return None


class Customer(BaseModel):
    name: str
''',
    )
    calls: list[dict[str, Any]] = []

    def refuse(**kwargs: Any) -> None:
        calls.append(kwargs)
        raise TypeError("model_rebuild() got an unexpected keyword argument '_types_namespace'")

    monkeypatch.setattr(spec_for(module.PlaceOrder).input_model, "model_rebuild", refuse)
    monkeypatch.setattr(module.Order, "model_rebuild", refuse)
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert "Action PlaceOrder" in message and "_types_namespace" in message
    assert calls and all(call.get("_types_namespace") == {} for call in calls)  # never without it


def test_the_hint_names_the_module_the_missing_name_is_looked_up_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Customer` exists, but only in the action's module: Pydantic looks it up in `Order`'s."""
    models = run_module(
        monkeypatch,
        HEADER
        + """
class Order(BaseModel):
    customer: "Customer"
""",
    )
    run_module(
        monkeypatch,
        HEADER
        + f"""
from {models.__name__} import Order


class Customer(BaseModel):
    name: str


class PlaceOrder(Action):
    \"\"\"Place an order.\"\"\"

    policy = "public"

    async def handle(self, ctx: Context, order: Order) -> None:
        return None
""",
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert (
        f"Action PlaceOrder: Order refers to 'Customer', which cannot be resolved in module {models.__name__}: "
        "define or import it there"
    ) in message


NEUTRAL_HINT = (
    "which cannot be resolved: define or import it at module level where the annotation is written "
    "(a class defined later inside a function cannot be found)"
)

ACTION_SOURCE = '''
class Act(Action):
    """Act."""

    policy = "public"

    async def handle(self, ctx: Context, {parameter}) -> None:
        return None


class Ghost(BaseModel):
    """Defined in the action's module: not where any of these annotations looks it up."""

    n: int = 0
'''


def test_a_name_inside_a_type_alias_names_no_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Ghost` is looked up in the alias's module, not in that of `Order`, which holds the alias."""
    aliases = run_module(monkeypatch, HEADER + 'type Items = list["Ghost"]\n')
    run_module(
        monkeypatch,
        HEADER
        + f"from {aliases.__name__} import Items\n\n\nclass Order(BaseModel):\n    items: Items\n"
        + ACTION_SOURCE.format(parameter="order: Order"),
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert f"Action Act: Order refers to 'Ghost', {NEUTRAL_HINT}" in message and "in module" not in message


def test_a_holder_the_search_does_not_cover_falls_back_to_the_input_model_naming_no_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NamedTuple is not walked: the error falls back to the generated input model."""
    pairs = run_module(monkeypatch, "from typing import NamedTuple\n\n\nclass Pair(NamedTuple):\n    a: \"Ghost\"\n")
    run_module(monkeypatch, HEADER + f"from {pairs.__name__} import Pair\n" + ACTION_SOURCE.format(parameter="pair: Pair"))
    with pytest.raises(ConfigurationError) as raised:
        build()
    assert str(raised.value) == f"Action Act: its input model ActInput refers to 'Ghost', {NEUTRAL_HINT}"


def test_an_inherited_field_names_the_subclass_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pydantic resolves an inherited field's names in the subclass's module: `Ghost`, defined
    after `Base` in the base's module, must be defined or imported in the subclass's."""
    bases = run_module(
        monkeypatch, HEADER + 'class Base(BaseModel):\n    x: "Ghost"\n\n\nclass Ghost(BaseModel):\n    n: int = 0\n'
    )
    orders = run_module(
        monkeypatch,
        HEADER
        + f"from {bases.__name__} import Base\n\n\nclass Order(Base):\n    y: int = 0\n"
        + ACTION_SOURCE.format(parameter="order: Order").split("\n\nclass Ghost", 1)[0],
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert (
        f"Action Act: Order refers to 'Ghost', which cannot be resolved in module {orders.__name__}: "
        "define or import it there"
    ) in message


def test_a_literal_value_is_not_a_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """`"Literal['Ghost']"` names no class: the reference is the alias's, in another module."""
    aliases = run_module(monkeypatch, HEADER + 'type Items = list["Ghost"]\n')
    run_module(
        monkeypatch,
        HEADER
        + "from typing import Literal\n"
        + f"from {aliases.__name__} import Items\n\n\n"
        + "class Order(BaseModel):\n    kind: \"Literal['Ghost']\" = \"Ghost\"\n    items: Items\n"
        + ACTION_SOURCE.format(parameter="order: Order"),
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert f"Action Act: Order refers to 'Ghost', {NEUTRAL_HINT}" in message and "in module" not in message


def test_a_call_argument_in_a_string_annotation_is_not_a_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under `from __future__ import annotations` every annotation is a string: the description's
    words are not references, and the alias's `Ghost` is looked up in the alias's module."""
    aliases = run_module(monkeypatch, HEADER + 'type Items = list["Ghost"]\n')
    run_module(
        monkeypatch,
        "from __future__ import annotations\n\nfrom typing import Annotated\n"
        + HEADER
        + f"from {aliases.__name__} import Items\n\n\n"
        + 'class Order(BaseModel):\n    items: Annotated[Items, Field(description="Ghost entries")]\n'
        + ACTION_SOURCE.format(parameter="order: Order").split("\n\nclass Ghost", 1)[0],
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    message = str(raised.value)
    assert f"Action Act: Order refers to 'Ghost', {NEUTRAL_HINT}" in message and "in module" not in message


def test_a_nested_string_reference_is_still_found(monkeypatch: pytest.MonkeyPatch) -> None:
    module = run_module(
        monkeypatch,
        "from __future__ import annotations\n\n"
        + HEADER
        + "\nclass Order(BaseModel):\n    items: list['Ghost'] | None = None\n"
        + ACTION_SOURCE.format(parameter="order: Order").split("\n\nclass Ghost", 1)[0],
    )
    with pytest.raises(ConfigurationError) as raised:
        build()
    assert f"Order refers to 'Ghost', which cannot be resolved in module {module.__name__}" in str(raised.value)


def test_a_failure_reading_annotations_falls_back_to_the_neutral_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Python 3.14 reading annotations runs their expressions, which can raise anything: the
    startup error stays, with the hint that names no module."""
    from bast import actions as bast_actions

    def explode(cls: type) -> dict[str, Any]:
        raise RuntimeError("annotate failed")

    run_module(monkeypatch, HEADER + 'class Order(BaseModel):\n    customer: "Ghost"\n' + ACTION_SOURCE.format(parameter="order: Order").split("\n\nclass Ghost", 1)[0])
    monkeypatch.setattr(bast_actions, "_own_annotations", explode)
    with pytest.raises(ConfigurationError) as raised:
        build()
    assert str(raised.value) == f"Action Act: Order refers to 'Ghost', {NEUTRAL_HINT}"
