"""`Meta.pagination = "offset"` (17tnw2btzez): the generated list takes `page` and `page_size` and returns an
`OffsetPage`, through the pipeline (policy, organization, scopes) like every generated action."""

from collections.abc import Iterator
from typing import Any

import pytest

from bast import Model, field, run_action
from bast._context import Actor, context, system
from bast.actions import ActionSpec
from bast.crud import generate_crud
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.models import registry
from bast.models.query import OffsetPage, Page
from bast.organizations import Organization
from bast.policies import policy
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Customer

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
USER = Actor(type="user", id="1", roles=frozenset())


@pytest.fixture
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class OfShelf(Model):
            name: str = field(max_length=50)

            class Meta:
                expose = ["list"]
                plural = "of_shelves"

        class OfBook(Model):
            title: str = field(max_length=50)
            shelf: OfShelf

            class Meta:
                expose = ["list"]
                pagination = "offset"

        registry.configure(features=frozenset(ALL_FEATURES))
        for name in ("of_shelves", "of_books"):

            @policy(f"{name}.list")
            def allow(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
                return actor.type == "user"

        yield {"shelf": OfShelf, "book": OfBook}


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def shelve(models: dict[str, Any], org: int, count: int) -> tuple[int, list[int]]:
    async with context(actor=SYSTEM, org=org):
        shelf = models["shelf"](name="A")
        await shelf.save()
        books = [models["book"](title=f"b{n}", shelf_id=shelf.id) for n in range(count)]
        for book in books:
            await book.save()
        return shelf.id, [book.id for book in books]


def list_of(model: type[Model]) -> ActionSpec:
    (spec,) = [spec for spec in generate_crud(model) if spec.crud_op == "list"]
    return spec


async def call(spec: ActionSpec, org: int | None, **raw: Any) -> Any:
    return await run_action(spec, raw, actor=USER, organization_id=org, via="internal")


def test_pagination_defaults_to_cursor(models: dict[str, Any]) -> None:
    assert models["shelf"].__bast__.pagination == "cursor"
    assert models["book"].__bast__.pagination == "offset"
    assert Customer.__bast__.pagination == "cursor"


@pytest.mark.parametrize("bad", ["numbered", "", 1, None])
def test_an_unknown_pagination_is_a_configuration_error(bad: object) -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match="Meta.pagination"):

            class OfBad(Model):  # pyright: ignore[reportUnusedClass]
                name: str

                class Meta:
                    expose = ["list"]
                    pagination = bad


def test_an_offset_list_takes_page_and_page_size_not_first_and_after(models: dict[str, Any]) -> None:
    offset = list_of(models["book"]).input_model.model_json_schema()["properties"]
    cursor = list_of(models["shelf"]).input_model.model_json_schema()["properties"]
    assert {"page", "page_size", "shelf_id", "title"} <= set(offset) and not {"first", "after"} & set(offset)
    assert {"first", "after"} <= set(cursor) and not {"page", "page_size"} & set(cursor)
    assert list_of(models["book"]).output_type == OffsetPage[models["book"]]


async def test_the_offset_list_answers_a_numbered_page_of_its_organization(
    models: dict[str, Any], database: Database
) -> None:
    one, two = await make_org("one"), await make_org("two")
    _, mine = await shelve(models, one, 30)
    await shelve(models, two, 5)
    spec = list_of(models["book"])
    page = await call(spec, one, page=2, page_size=25)
    assert isinstance(page, OffsetPage)
    assert [book.id for book in page.items] == mine[25:]
    assert (page.total_count, page.page, page.page_size, page.has_next_page) == (30, 2, 25, False)
    first = await call(spec, one)
    assert (len(first.items), first.page, first.page_size, first.has_next_page) == (25, 1, 25, True)
    assert isinstance(await call(list_of(models["shelf"]), one), Page)


async def test_the_offset_list_filters_count_only_the_matching_rows(models: dict[str, Any], database: Database) -> None:
    org = await make_org("one")
    shelf, _ = await shelve(models, org, 4)
    await shelve(models, org, 3)
    page = await call(list_of(models["book"]), org, shelf_id=shelf, page_size=2)
    assert (len(page.items), page.total_count, page.has_next_page) == (2, 4, True)


async def test_a_filter_naming_no_visible_record_answers_an_empty_page_still_bounds_checked(
    models: dict[str, Any], database: Database
) -> None:
    one, two = await make_org("one"), await make_org("two")
    theirs, _ = await shelve(models, two, 3)
    spec = list_of(models["book"])
    page = await call(spec, one, shelf_id=theirs, page=3, page_size=10)
    assert (page.items, page.total_count, page.page, page.page_size, page.has_next_page) == ([], 0, 3, 10, False)
    with pytest.raises(InvalidInput) as raised:
        await call(spec, one, shelf_id=theirs, page_size=101)
    assert raised.value.details == {"page_size": [{"code": "above_maximum", "message": "At most 100 (max_page_size)"}]}


@pytest.mark.parametrize(
    ("raw", "key", "code"),
    [({"page": 0}, "page", "must_be_positive"), ({"page": -1}, "page", "must_be_positive"),
     ({"page_size": 0}, "page_size", "must_be_positive"), ({"page_size": 101}, "page_size", "above_maximum")],
)
async def test_a_bad_page_or_page_size_is_invalid_input(
    models: dict[str, Any], database: Database, raw: dict[str, int], key: str, code: str
) -> None:
    org = await make_org("one")
    with pytest.raises(InvalidInput) as raised:
        await call(list_of(models["book"]), org, **raw)
    assert [item["code"] for item in raised.value.details[key]] == [code]


@pytest.mark.parametrize("name", ["page", "page_size"])
def test_a_field_named_page_or_page_size_clashes_on_an_offset_list(name: str) -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        namespace: dict[str, Any] = {
            "__annotations__": {name: int},
            "__module__": __name__,
            "Meta": type("Meta", (), {"expose": ["list"], "pagination": "offset"}),
        }
        model = type("OfClash", (Model,), namespace)
        registry.configure(features=frozenset(ALL_FEATURES))
        with pytest.raises(ConfigurationError, match=name):
            generate_crud(model)


def test_pagination_is_inherited_from_an_abstract_model() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class OfNumbered(Model, abstract=True):
            class Meta:
                pagination = "offset"

        class OfLedger(OfNumbered):
            name: str = field(max_length=20)

            class Meta:
                expose = ["list"]

        registry.configure(features=frozenset(ALL_FEATURES))
        assert OfLedger.__bast__.pagination == "offset"
        assert list_of(OfLedger).output_type == OffsetPage[OfLedger]
