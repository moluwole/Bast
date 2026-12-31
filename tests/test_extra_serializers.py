"""Pydantic never runs a `field_serializer` on an extra value of a model or a `TypedDict`, so a class that takes extra values and has
one for `"*"` or for a name it does not declare is refused when the app starts (17tnw2bwkn5)."""

import dataclasses
from typing import Annotated, Any, Generic, NotRequired, TypedDict, TypeVar

import pydantic
import pytest
import typing_extensions
from pydantic import BaseModel, ConfigDict, PlainSerializer, TypeAdapter, computed_field, field_serializer, model_serializer, model_validator, with_config

from bast import Action, Bast, Context, Page, Settings
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.serialization import JsonRenderer, TemplateRenderer

T = TypeVar("T")
ALLOW = ConfigDict(extra="allow")
Masked = Annotated[str, PlainSerializer(lambda value: "***")]


class ByStar(BaseModel):
    model_config = ALLOW
    value: int = 1

    @field_serializer("*")
    def mask(self, value: Any) -> str:
        return "***"


class ByStarWrap(BaseModel):
    model_config = ALLOW
    value: int = 1

    @field_serializer("*", mode="wrap")
    def mask(self, value: Any, handler: Any) -> str:
        return "***"


class ByName(BaseModel):
    model_config = ALLOW
    value: int = 1

    @field_serializer("token", check_fields=False)
    def mask(self, value: Any) -> str:
        return "***"


class ByTwoNames(BaseModel):
    model_config = ALLOW
    value: int = 1

    @field_serializer("value", "token", check_fields=False)
    def mask(self, value: Any) -> str:
        return "***"


class ClosedByStar(BaseModel):
    value: int = 1

    @field_serializer("*")
    def mask(self, value: Any) -> str:
        return "***"


class OpenChild(ClosedByStar):
    model_config = ALLOW


class Generic1(BaseModel, Generic[T]):
    model_config = ALLOW
    value: T

    @field_serializer("*")
    def mask(self, value: Any) -> str:
        return "***"


class WrapsItself(ByStar):
    @model_serializer(mode="wrap")
    def write(self, handler: Any) -> Any:
        return handler(self)


class Validated(ByStar):
    @model_validator(mode="wrap")
    @classmethod
    def check(cls, value: Any, handler: Any) -> Any:
        return handler(value)


@with_config(ALLOW)
class RowByStar(TypedDict):
    value: int

    @field_serializer("*")  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"


@with_config(ALLOW)
class RowByName(TypedDict):
    value: int

    @field_serializer("token", check_fields=False)  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"


class RowWithItems(typing_extensions.TypedDict, extra_items=str):  # pyright: ignore[reportGeneralTypeIssues, reportCallIssue]
    value: int

    @field_serializer("*")  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"


class PlainRow(TypedDict):
    value: int

    @field_serializer("*")  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"


class OpenAround(BaseModel):
    """Pydantic gives a `TypedDict` without a config the config of the model around it."""

    model_config = ALLOW
    row: PlainRow


REFUSED: dict[str, tuple[Any, str, str]] = {
    "star": (ByStar, "ByStar", "every field"),
    "star_that_wraps": (ByStarWrap, "ByStarWrap", "every field"),
    "undeclared_name": (ByName, "ByName", "'token'"),
    "one_declared_and_one_not": (ByTwoNames, "ByTwoNames", "'token'"),
    "inherited": (OpenChild, "OpenChild", "every field"),
    "generic": (Generic1[int], "Generic1[int]", "every field"),
    "wraps_itself": (WrapsItself, "WrapsItself", "every field"),
    "with_a_validator": (Validated, "Validated", "every field"),
    "typed_dict": (RowByStar, "RowByStar", "every field"),
    "typed_dict_undeclared_name": (RowByName, "RowByName", "'token'"),
    "typed_dict_with_extra_items": (RowWithItems, "RowWithItems", "every field"),
    "typed_dict_in_an_open_model": (OpenAround, "PlainRow", "every field"),
    "in_a_list": (list[ByStar], "ByStar", "every field"),
    "in_a_page": (Page[ByStar], "ByStar", "every field"),
    "in_a_dict": (dict[str, ByStar], "ByStar", "every field"),
    "optional": (ByStar | None, "ByStar", "every field"),
    "in_a_field": (pydantic.create_model("Holds", held=(ByStar, ...)), "ByStar", "every field"),
}


@pytest.mark.parametrize("form", REFUSED)
def test_a_serializer_for_an_extra_value_is_refused_at_start(form: str) -> None:
    output, owner, named = REFUSED[form]
    with pytest.raises(ConfigurationError) as refused:
        JsonRenderer(output)
    message = str(refused.value)
    assert message.startswith(f"{owner} takes extra fields, and its serializer ") and f" is for {named}" in message
    assert "Declare the field" in message


def test_the_app_does_not_start_and_the_error_names_the_action(settings: Settings, fresh_process: None) -> None:
    class ShowHook(Action):
        """Shows it."""

        policy = "public"

        async def handle(self, ctx: Context) -> ByStar:
            return ByStar()

    with pytest.raises(ConfigurationError, match=r"Action ShowHook .*ByStar takes extra fields"):
        Bast(modules=[], features=(), settings=settings)
    assert registry["show_hook"].action_cls is ShowHook


# --- what the error says to do, and what is not refused ------------------------------------------------------------------


class TypedExtras(BaseModel):
    model_config = ALLOW
    __pydantic_extra__: dict[str, Masked]  # pyright: ignore[reportIncompatibleVariableOverride]  (as Pydantic's docs write it)
    value: int = 1

    @field_serializer("value")
    def mask(self, value: Any) -> str:
        return "***"


class DeclaredName(BaseModel):
    model_config = ALLOW
    token: str = "LEAK"

    @field_serializer("token")
    def mask(self, value: Any) -> str:
        return "***"


class ComputedName(BaseModel):
    model_config = ALLOW

    @computed_field
    @property
    def token(self) -> str:
        return "LEAK"

    @field_serializer("token")
    def mask(self, value: Any) -> str:
        return "***"


class UndeclaredButClosed(BaseModel):
    value: int = 1

    @field_serializer("token", check_fields=False)
    def mask(self, value: Any) -> str:
        return "***"


class WritesItself(ByStar):
    @model_serializer
    def write(self) -> dict[str, Any]:
        return {"value": self.value}


class MaskedItems(typing_extensions.TypedDict, extra_items=Masked):  # pyright: ignore[reportGeneralTypeIssues, reportCallIssue]
    value: int


class ClosedRowAround(BaseModel):
    row: PlainRow


@with_config(ALLOW)
class RowDeclaresIt(TypedDict):
    token: NotRequired[str]

    @field_serializer("token")  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"


STARTS: dict[str, tuple[Any, Any, bytes]] = {
    "typed_extras": (TypedExtras, TypedExtras.model_validate({"token": "LEAK"}), b'{"value":"***","token":"***"}'),
    "declared_name": (DeclaredName, DeclaredName(), b'{"token":"***"}'),
    "computed_name": (ComputedName, ComputedName(), b'{"token":"***"}'),
    "undeclared_but_closed": (UndeclaredButClosed, UndeclaredButClosed(), b'{"value":1}'),
    "star_but_closed": (ClosedByStar, ClosedByStar(), b'{"value":"***"}'),
    "writes_itself": (WritesItself, WritesItself.model_validate({"token": "LEAK"}), b'{"value":1}'),
    "masked_items": (MaskedItems, {"value": 1, "token": "LEAK"}, b'{"value":1,"token":"***"}'),
    "typed_dict_in_a_closed_model": (ClosedRowAround, ClosedRowAround(row={"value": 1}), b'{"row":{"value":"***"}}'),  # pyright: ignore[reportArgumentType]
    "typed_dict_declares_it": (RowDeclaresIt, {"token": "LEAK"}, b'{"token":"***"}'),
}


@pytest.mark.parametrize("form", STARTS)
def test_a_class_that_masks_what_it_sends_starts(form: str) -> None:
    output, value, sent = STARTS[form]
    render = JsonRenderer(output)
    assert render(value) == sent
    assert "LEAK" not in repr(TemplateRenderer(render)(value))


@pytest.mark.parametrize("decorate", [dataclasses.dataclass, pydantic.dataclasses.dataclass(config=ALLOW)], ids=["standard", "pydantic"])
@pytest.mark.parametrize("names", [("*",), ("token",)], ids=["star", "undeclared_name"])
def test_an_extra_value_of_a_dataclass_is_never_sent(decorate: Any, names: tuple[str, ...]) -> None:
    class Card:
        __pydantic_config__ = ALLOW
        value: int

        @field_serializer(*names, check_fields=False)
        def mask(self, value: Any) -> str:
            return "***"

    card = decorate(Card)
    read = TypeAdapter(card).validate_python({"value": 1, "token": "LEAK"})
    given = card(1)
    given.token = "LEAK"
    render = JsonRenderer(card)
    for value in (read, given):
        assert "LEAK" not in render(value).decode() and "token" not in render(value).decode()
        assert "LEAK" not in repr(TemplateRenderer(render)(value))


def test_a_child_that_the_type_does_not_name_is_not_seen_at_start() -> None:
    """A known limit: docs/limitations.md."""

    class Parent(BaseModel):
        model_config = ConfigDict(polymorphic_serialization=True)

    class Child(Parent):
        model_config = ALLOW

        @field_serializer("*")
        def mask(self, value: Any) -> str:
            return "***"

    assert JsonRenderer(Parent)(Child.model_validate({"token": "LEAK"})) == b'{"token":"LEAK"}'
