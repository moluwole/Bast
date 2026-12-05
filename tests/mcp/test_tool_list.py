"""`tool_definitions`: what `tools/list` tells an AI client about each marked action (no HTTP)."""

from collections.abc import Iterator

import pytest

import tests.apps.toolbox as toolbox
from bast import Action, Context, Model, actions
from bast.actions import ActionSpec, spec_for
from bast.crud import generate_crud
from bast.mcp.tools import tool_definitions
from bast.models import registry as models_registry


@pytest.fixture(autouse=True)
def model_snapshot() -> Iterator[None]:
    with models_registry._registry_snapshot(), actions._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def toolbox_specs() -> list[ActionSpec]:
    return [spec for spec in actions.registry.values() if spec.action_cls.__module__ == toolbox.__name__]


def test_only_marked_actions_become_tools() -> None:
    names = {tool.name for tool in tool_definitions(toolbox_specs())}
    assert names == {"echo", "note", "boom", "refused", "odd"}


def test_description_is_tool_description_or_docstring() -> None:
    tools = {tool.name: tool for tool in tool_definitions(toolbox_specs())}
    assert tools["note"].description == "Write a note."
    assert tools["echo"].description == "Echo the text back."


def test_input_schema_is_the_input_model() -> None:
    spec = spec_for(toolbox.Echo)
    (tool,) = tool_definitions([spec])
    assert tool.input_schema == spec.input_model.model_json_schema()
    assert tool.input_schema["type"] == "object"
    assert tool.input_schema["required"] == ["text"]


def test_record_parameters_are_ids_in_the_schema() -> None:
    class ToolListOrder(Model):
        reference: str

    class ShipToolListOrder(Action):
        """Ship an order."""

        policy = "public"
        tool = True

        async def handle(self, ctx: Context, order: ToolListOrder) -> int:
            return order.id

    (tool,) = tool_definitions([spec_for(ShipToolListOrder)])
    assert tool.input_schema["properties"]["order_id"]["type"] == "integer"
    assert "order_id" in tool.input_schema["required"]
    assert "order" not in tool.input_schema["properties"]


def test_hints_follow_what_bast_knows() -> None:
    class ToolListPart(Model):
        label: str

        class Meta:
            expose = ["list", "get", "create", "update", "delete"]
            tools = ["create", "update", "delete"]

    crud = {spec.crud_op: spec for spec in generate_crud(ToolListPart)}
    tools = {tool.name: tool for tool in tool_definitions([*toolbox_specs(), *crud.values()])}

    echo = tools["echo"].annotations
    assert echo is not None and echo.read_only_hint is True and echo.destructive_hint is None
    assert tools["note"].annotations is None  # mutating, and nothing more is known: no hint at all
    delete = tools[crud["delete"].name].annotations
    assert delete is not None and delete.destructive_hint is True and delete.read_only_hint is None
    create = tools[crud["create"].name].annotations
    assert create is not None and create.destructive_hint is False and create.read_only_hint is None
    assert tools[crud["update"].name].annotations is None
    assert crud["list"].name not in tools  # exposed but not in Meta.tools


def test_empty_tool_description_falls_back_to_the_docstring() -> None:
    class Blank(Action):
        """Do the blank thing."""

        policy = "public"
        tool = True
        tool_description = "   "

        async def handle(self, ctx: Context) -> int:
            return 1

    (tool,) = tool_definitions([spec_for(Blank)])
    assert tool.description == "Do the blank thing."
