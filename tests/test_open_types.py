"""What Bast sends today of a value that a class hides or masks, where the declared type does not name the class (`Any`, `dict`) or
where there is no declared type: an event, the details of an error, a cached value, the key of a cached report.

These tests record a gap, they do not say how it should be: docs/limitations.md, "Where no type names the class". The app is
tests/apps/open_types.py. When Bast covers more, change `SENT_IN_TYPED`, `SENT_ELSEWHERE` or `SENT_WHERE_DECLARED`."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from bast import Settings, system
from bast.cache.api import encode_value
from bast.doors import error_details
from bast.errors import BastError
from bast.reports.cache import cache_key
from bast.serialization import dumps, to_jsonable, to_python
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])

SENT_ELSEWHERE = {
    "any_holds_a_dataclass", "dict_holds_a_dataclass", "extra_holds_a_dataclass", "field_names_the_parent", "iterator_of_children",
    "computed_child", "row_masks", "row_hides", "tuple_masks",
}  # fmt: skip
"""What a result typed `Any`, `dict` or `list`, an event, error details, a cached value and a report key let through."""
FOR_JSON = {"model_masks_for_json", "model_masks_by_mode"}
SENT_IN_TYPED = {*SENT_ELSEWHERE, "dataclass_masks", "dataclass_hides", *FOR_JSON}
"""What a result class with a field typed `Any` sends."""
SENT_WHERE_DECLARED = {
    "parent_of_one_that_hides", "parent_of_one_that_masks", "parent_in_a_field", "computed_child", "masks_by_mode",
    "row_after_one_that_shows",
}  # fmt: skip
"""What is sent although the return type names a class."""


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.open_types", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _sent(client: TestClient, via: Via, prefix: str, names: Any) -> set[str]:
    answers = {name: repr((await client.call(f"{prefix}_{name}", {}, via=via)).ok()) for name in names}
    return {name for name, answer in answers.items() if "LEAK" in answer}


@EVERY_DOOR
async def test_what_a_result_with_an_open_type_sends_today(client: TestClient, via: Via) -> None:
    from tests.apps.open_types import OBJECTS

    read_twice = {"iterator_of_children"} if via == "graphql" else set[str]()  # an iterator is empty the second time
    assert await _sent(client, via, "typed", OBJECTS) == SENT_IN_TYPED - read_twice
    for prefix in ("plain", "listed", "whole"):
        assert await _sent(client, via, prefix, OBJECTS) == SENT_ELSEWHERE, prefix


@EVERY_DOOR
async def test_what_a_result_whose_type_names_a_class_sends_today(client: TestClient, via: Via) -> None:
    from tests.apps.open_types import DECLARED

    assert await _sent(client, via, "declared", DECLARED) == SENT_WHERE_DECLARED


def _details(value: object) -> Any:
    error = BastError("no")
    cast(Any, error).details = value
    return error_details(error)


def _key(value: object) -> str:
    return cache_key("r", cast(Any, SimpleNamespace(organization_id=1, actor=system("test"))), {"held": value})


def _in_key(make: Callable[[], object]) -> object:
    """A key is a hash, so this gives the plain data that has the same key."""
    data = to_jsonable(make())
    assert _key(make()) == _key(data)
    return data


WITHOUT_A_TYPE: dict[str, Callable[[Callable[[], object]], object]] = {
    "event": lambda make: dumps(make()),
    "event_with_a_dict": lambda make: dumps({"held": make()}),
    "error_details": lambda make: _details({"held": make()}),
    "cached": lambda make: encode_value(make()),
    "cached_list": lambda make: encode_value([make()]),
    "report_key": _in_key,
}


@pytest.mark.parametrize("path", WITHOUT_A_TYPE)
def test_what_goes_out_today_where_there_is_no_declared_type(path: str, fresh_process: None) -> None:
    from tests.apps.open_types import OBJECTS

    assert {name for name, make in OBJECTS.items() if "LEAK" in str(WITHOUT_A_TYPE[path](make))} == SENT_ELSEWHERE


def test_what_a_page_template_gets_today_from_an_open_type(fresh_process: None) -> None:
    from tests.apps.open_types import OBJECTS

    for write in (to_python, lambda value: to_python({"held": value})):
        shown = {name: json.dumps(write(make()), default=list) for name, make in OBJECTS.items()}  # a template loops over an iterator
        assert {name for name, text in shown.items() if "LEAK" in text} == SENT_ELSEWHERE | FOR_JSON
