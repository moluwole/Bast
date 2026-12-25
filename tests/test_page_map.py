"""`Page.map` and `OffsetPage.map` (17tnw2bwetg): a page of the same place in the list, each item made into another."""

from typing import Any, assert_type

import pytest

from bast import OffsetPage, Page


def test_map_keeps_the_cursor() -> None:
    assert Page([1, 2], "c").map(str) == Page(["1", "2"], "c")


def test_map_keeps_the_total_and_page_fields() -> None:
    assert OffsetPage([3, 4], 41, 2, 20, True).map(str) == OffsetPage(["3", "4"], 41, 2, 20, True)


@pytest.mark.parametrize("page", [Page[Any]([], None), OffsetPage[Any]([], 41, 9, 20, False)])
def test_map_of_an_empty_page_never_calls_the_function(page: Page[Any] | OffsetPage[Any]) -> None:
    def refuse(item: Any) -> Any:
        raise AssertionError("called")

    assert page.map(refuse) == page


@pytest.mark.parametrize("page", [Page([3, 1, 2], None), OffsetPage([3, 1, 2], 3, 1, 20, False)])
def test_map_calls_once_per_item_in_order_and_leaves_the_page_alone(page: Page[int] | OffsetPage[int]) -> None:
    seen: list[int] = []

    def double(item: int) -> int:
        seen.append(item)
        return item * 2

    assert page.map(double).items == [6, 2, 4]
    assert seen == [3, 1, 2]
    assert page.items == [3, 1, 2]


class _AsyncCallable:
    async def __call__(self, item: int) -> int:
        raise AssertionError("called")


async def _async_function(item: int) -> int:
    raise AssertionError("called")


@pytest.mark.parametrize("fn", [_async_function, _AsyncCallable()])
@pytest.mark.parametrize("page", [Page([1], None), OffsetPage([1], 1, 1, 20, False), Page[int]([], None)])
def test_map_refuses_an_async_function(page: Page[int] | OffsetPage[int], fn: Any) -> None:
    with pytest.raises(TypeError, match="load what the rows need first"):
        page.map(fn)


def test_an_error_in_the_function_is_raised_as_it_is() -> None:
    with pytest.raises(ZeroDivisionError):
        Page([0], None).map(lambda item: 1 // item)


def test_a_type_checker_infers_the_mapped_page() -> None:
    assert_type(Page([1], None).map(str), Page[str])  # pyright reads these; at run time they do nothing
    assert_type(OffsetPage([1], 1, 1, 20, False).map(str), OffsetPage[str])
