"""Marking actions as tools: `tool`, `tool_description` and `Meta.tools` land on the spec."""

from collections.abc import Iterator

import pytest

from bast import Action, Context, Model
from bast.actions import ActionSpec, spec_for
from bast.crud import generate_crud
from bast.errors import ConfigurationError
from bast.models import registry as models_registry


@pytest.fixture(autouse=True)
def model_snapshot() -> Iterator[None]:
    with models_registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def test_unmarked_action_is_not_a_tool() -> None:
    class PlainThing(Action):
        """Do a plain thing."""

        policy = "things.plain"

        async def handle(self, ctx: Context) -> int:
            return 1

    spec = spec_for(PlainThing)
    assert spec.tool is False
    assert spec.tool_description is None


def test_marked_action_carries_tool_and_description() -> None:
    class FindOrders(Action):
        """Find orders (docstring)."""

        policy = "orders.find"
        tool = True
        tool_description = "  Find orders.\n  "

        async def handle(self, ctx: Context) -> int:
            return 1

    spec = spec_for(FindOrders)
    assert spec.tool is True
    assert spec.tool_description == "Find orders."


def test_marking_is_not_inherited() -> None:
    """Like `name` and `graphql_name`, the mark is read from the class itself: a subclass of a tool is a
    tool only when it says so, and never inherits the parent's `tool_description`."""

    class ToolBase(Action, abstract=True):
        policy = "things.base"
        tool = True
        tool_description = "The base's description."

    class InheritingSubclass(ToolBase):
        """Inherit no mark."""

        async def handle(self, ctx: Context) -> int:
            return 1

    class MarkedSubclass(ToolBase):
        """Say so."""

        tool = True

        async def handle(self, ctx: Context) -> int:
            return 1

    inherited = spec_for(InheritingSubclass)
    assert (inherited.tool, inherited.tool_description) == (False, None)
    marked = spec_for(MarkedSubclass)
    assert (marked.tool, marked.tool_description) == (True, None)


def test_tool_description_without_tool_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="tool_description") as info:

        class Described(Action):
            """Described."""

            policy = "things.described"
            tool_description = "Hello"

            async def handle(self, ctx: Context) -> int:
                return 1
    assert "tool = True" in str(info.value)


def test_internal_action_cannot_be_a_tool() -> None:
    with pytest.raises(ConfigurationError, match="internal"):

        class Hidden(Action):
            """Hidden."""

            policy = "things.hidden"
            internal = True
            tool = True

            async def handle(self, ctx: Context) -> int:
                return 1


def test_tool_must_be_a_bool() -> None:
    with pytest.raises(ConfigurationError, match="tool"):

        class Stringy(Action):
            """Stringy."""

            policy = "things.stringy"
            tool = "yes"  # pyright: ignore[reportAssignmentType]

            async def handle(self, ctx: Context) -> int:
                return 1


def by_name(specs: list[ActionSpec]) -> dict[str, ActionSpec]:
    return {spec.name: spec for spec in specs}


def test_meta_tools_marks_generated_crud() -> None:
    class McpWidget(Model):
        name: str

        class Meta:
            expose = ["list", "get", "create"]
            tools = ["list", "get"]

    assert McpWidget.__bast__.tools == ("list", "get")
    specs = by_name(generate_crud(McpWidget))
    assert specs["list_mcp_widgets"].tool is True
    assert specs["get_mcp_widget"].tool is True
    assert specs["create_mcp_widget"].tool is False


def test_meta_tools_outside_expose_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="delete") as info:

        class McpGadget(Model):
            name: str

            class Meta:
                expose = ["list"]
                tools = ["list", "delete"]

    assert "Meta.expose" in str(info.value) and "Meta.tools" in str(info.value)


def test_meta_tools_must_be_operations() -> None:
    with pytest.raises(ConfigurationError, match="tools"):

        class McpSprocket(Model):
            name: str

            class Meta:
                expose = ["list"]
                tools = ["fetch"]
