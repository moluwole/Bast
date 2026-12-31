"""Pydantic never runs a `field_serializer` on an extra value of a model or a `TypedDict`, so a class that takes extra values and has
one for `"*"` or for a name it does not declare is refused when the app starts (17tnw2bwkn5)."""

import dataclasses
from typing import Annotated, Any, Generic, NamedTuple, NewType, NotRequired, TypedDict, TypeVar

import pydantic
import pytest
import typing_extensions
from pydantic import BaseModel, ConfigDict, PlainSerializer, RootModel, TypeAdapter, computed_field, field_serializer, model_serializer, model_validator, with_config

from bast import Action, Bast, Context, Page, Settings
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.serialization import JsonRenderer, TemplateRenderer, dumps, renderer_for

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


class NamedHook(NamedTuple):
    held: ByStar


class HookList(RootModel[list[ByStar]]):
    pass


class Deferred(ByStar):
    model_config = ConfigDict(defer_build=True)


class DeferredOpenAround(OpenAround):
    model_config = ConfigDict(defer_build=True)


@with_config(ConfigDict(extra="allow", defer_build=True))
class DeferredRow(TypedDict):
    value: int

    @field_serializer("*")  # pyright: ignore[reportGeneralTypeIssues]
    def mask(self, value: Any) -> str:
        return "***"



NewHook = NewType("NewHook", ByStar)


class LateList(RootModel["list[Late]"]):
    """Names a class that is defined after it: Pydantic completes it on first use."""


class LateHolder(BaseModel):
    held: "Late | None" = None


class Late(ByStar):
    pass


class HoldsAsExtras(BaseModel):
    model_config = ALLOW
    __pydantic_extra__: dict[str, ByStar]  # pyright: ignore[reportIncompatibleVariableOverride]


class RowOfExtras(typing_extensions.TypedDict, extra_items=ByStar):  # pyright: ignore[reportGeneralTypeIssues, reportCallIssue]
    value: int


class WritesAHook(BaseModel):
    value: int = 1

    @field_serializer("value")
    def write(self, value: Any) -> ByStar:
        return ByStar.model_validate({"token": "LEAK"})


class Unknown:
    """A class that Pydantic cannot describe."""


@dataclasses.dataclass
class HoldsUnknown:
    held: Unknown


class HookBesideUnknown(NamedTuple):
    hook: ByStar
    unknown: HoldsUnknown


@dataclasses.dataclass
class Note:
    note: str = ""


class AlsoADataclass(Note, BaseModel):
    model_config = ALLOW

    @field_serializer("*")
    def mask(self, value: Any) -> str:
        return "***"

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
    "named_tuple": (NamedHook, "ByStar", "every field"),
    "list_of_named_tuples": (list[NamedHook], "ByStar", "every field"),
    "new_type": (NewHook, "ByStar", "every field"),
    "optional_new_type": (NewHook | None, "ByStar", "every field"),
    "page_of_a_new_type": (Page[NewHook], "ByStar", "every field"),
    "root_model": (RootModel[ByStar], "ByStar", "every field"),
    "root_model_class": (HookList, "ByStar", "every field"),
    "list_of_root_models": (list[RootModel[dict[str, ByStar]]], "ByStar", "every field"),
    "root_model_of_a_later_class": (LateList, "Late", "every field"),
    "new_type_around_a_later_class": (NewType("NewLate", LateHolder), "Late", "every field"),
    "root_model_around_typed_extras": (RootModel[HoldsAsExtras], "ByStar", "every field"),
    "root_model_around_extra_items": (RootModel[RowOfExtras], "ByStar", "every field"),
    "root_model_around_what_a_serializer_returns": (RootModel[WritesAHook], "ByStar", "every field"),
    "beside_a_class_that_pydantic_cannot_describe": (HookBesideUnknown, "ByStar", "every field"),
    "also_a_dataclass": (AlsoADataclass, "AlsoADataclass", "every field"),
    "deferred": (Deferred, "Deferred", "every field"),
    "deferred_around_a_typed_dict": (DeferredOpenAround, "PlainRow", "every field"),
    "deferred_typed_dict": (DeferredRow, "DeferredRow", "every field"),
}


@pytest.mark.parametrize("form", REFUSED)
def test_a_serializer_for_an_extra_value_is_refused_at_start(form: str) -> None:
    output, owner, named = REFUSED[form]
    with pytest.raises(ConfigurationError) as refused:
        renderer_for(output)
    message = str(refused.value)
    a_row = owner in ("RowByStar", "RowByName", "RowWithItems", "PlainRow", "DeferredRow")
    assert message.startswith(f"{owner} takes extra fields") and f" is for {named}" in message
    assert ("Declare the field" in message) is (named == "'token'")
    assert ("extra_items=..." if a_row else "__pydantic_extra__: dict[str, ...]") in message
    assert ("the class around it" in message) is a_row
    assert ("a field that a child class adds" in message) is (named == "every field")


def test_a_deferred_class_is_checked_as_any_other() -> None:
    """`defer_build=True` leaves its schema for the first use, so the start-up check had nothing to look at."""

    class Row(BaseModel):
        model_config = ConfigDict(defer_build=True)
        token: Annotated[str, PlainSerializer(lambda value: "***", when_used="json")] = "LEAK"

    with pytest.raises(ConfigurationError, match="when_used='json'"):
        renderer_for(Row)


def test_a_serializer_that_applies_behind_a_root_model_or_a_new_type_still_starts() -> None:
    class Row(BaseModel):
        model_config = ALLOW
        token: Annotated[str, PlainSerializer(lambda value: "***", when_used="json")] = "LEAK"

    class Raw(BaseModel):
        model_config = ConfigDict(ser_json_bytes="base64")
        data: bytes = b"a"

    assert renderer_for(RootModel[Raw])(RootModel[Raw](Raw())) == b'{"data":"YQ=="}'
    Named = NewType("Named", Row)
    assert renderer_for(RootModel[Row])(RootModel[Row](Row())) == b'{"token":"***"}'
    assert renderer_for(Named)(Row()) == b'{"token":"***"}'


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


def test_a_star_covers_a_childs_field_and_a_list_of_names_does_not() -> None:
    """What the upgrade note says to check after the change that the error asks for."""

    class ChildOfTyped(TypedExtras):
        ssn: str = "LEAK"

    class ChildWithItsOwn(TypedExtras):
        ssn: Masked = "LEAK"

    assert renderer_for(ChildOfTyped)(ChildOfTyped()) == b'{"value":"***","ssn":"LEAK"}'
    assert renderer_for(ChildWithItsOwn)(ChildWithItsOwn()) == b'{"value":"***","ssn":"***"}'


def test_a_child_of_a_parent_that_takes_extra_fields_is_not_seen_at_start() -> None:
    """The same known limit: the parent's type is what masks an extra value there."""

    class Parent(BaseModel):
        model_config = ALLOW

    class Child(Parent):
        @field_serializer("*")
        def mask(self, value: Any) -> str:
            return "***"

    class MaskingParent(BaseModel):
        model_config = ALLOW
        __pydantic_extra__: dict[str, Masked]  # pyright: ignore[reportIncompatibleVariableOverride]

    class ItsChild(MaskingParent):
        pass

    assert renderer_for(Parent)(Child.model_validate({"token": "LEAK"})) == b'{"token":"LEAK"}'
    assert renderer_for(MaskingParent)(ItsChild.model_validate({"token": "LEAK"})) == b'{"token":"***"}'


def test_a_type_that_pydantic_cannot_describe_still_starts_beside_a_closed_class() -> None:
    class Pair(NamedTuple):
        closed: ClosedByStar
        unknown: HoldsUnknown

    assert renderer_for(Pair) is dumps
