"""`graphql_name(page=, offset_page=)` (17tnw2bwetg): a result class names the GraphQL types of its pages."""

import enum
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from bast import ConfigurationError, Model, graphql_name
from bast.models import registry

NAME = "__bast_graphql_name__"
PAGE = "__bast_graphql_page_name__"
OFFSET_PAGE = "__bast_graphql_offset_page_name__"


@pytest.fixture
def store() -> Iterator[type[Model]]:
    class NamedPageStore(Model):
        name: str

        class Meta:
            global_model = True

    try:
        yield NamedPageStore
    finally:
        registry.unregister("NamedPageStore")


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ({"name": "Row"}, {NAME: "Row"}),
        ({"page": "Rows"}, {PAGE: "Rows"}),
        ({"offset_page": "RowList"}, {OFFSET_PAGE: "RowList"}),
        ({"name": "Row", "page": "Rows", "offset_page": "RowList"}, {NAME: "Row", PAGE: "Rows", OFFSET_PAGE: "RowList"}),
    ],
)
def test_each_name_given_is_kept_and_no_other(given: dict[str, str], kept: dict[str, str]) -> None:
    @graphql_name(**given)
    class Row:
        pass

    assert {key: value for key, value in vars(Row).items() if key in (NAME, PAGE, OFFSET_PAGE)} == kept


def test_no_name_at_all_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="at least one name"):
        graphql_name()


@pytest.mark.parametrize("argument", ["page", "offset_page"])
@pytest.mark.parametrize("bad", [3, "", "bad-name", "1st", "__x"])
def test_a_page_name_that_is_not_a_graphql_name_is_refused(argument: str, bad: Any) -> None:
    with pytest.raises(ConfigurationError, match=rf"graphql_name.*{argument}="):
        graphql_name(**{argument: bad})


@pytest.mark.parametrize("argument", ["page", "offset_page"])
def test_a_page_name_on_an_enum_is_refused(argument: str) -> None:
    class Role(enum.StrEnum):
        ADMIN = "admin"

    with pytest.raises(ConfigurationError, match="result class.*Role"):
        graphql_name(**{argument: "Roles"})(Role)


@pytest.mark.parametrize("argument", ["page", "offset_page"])
def test_a_page_name_on_a_model_is_refused(store: Any, argument: str) -> None:
    with pytest.raises(ConfigurationError, match="result class"):
        graphql_name(**{argument: "Stores"})(store)


def test_the_name_alone_is_still_taken_by_an_enum() -> None:
    @graphql_name("MemberRole")
    class Role(enum.StrEnum):
        ADMIN = "admin"

    assert vars(Role)[NAME] == "MemberRole"


def test_the_decorator_stands_above_or_below_dataclass() -> None:
    @graphql_name(page="Rows")
    @dataclass
    class Above:
        id: int

    @dataclass(slots=True)
    @graphql_name(page="Rows")
    class Below:
        id: int

    assert vars(Above)[PAGE] == vars(Below)[PAGE] == "Rows"
