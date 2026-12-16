"""ON DELETE on a belongs-to (17tnw2bu798, gap G33): `field(on_delete="set_null" | "cascade" | "restrict")`.

The declaration is checked when the class is created: `set_null` needs an optional belongs-to, only the three
values are accepted, and only a belongs-to takes the option.
"""

from collections.abc import Iterator

import pytest

from bast import HasMany, Model, field
from bast.errors import ConfigurationError
from bast.models import registry

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")


@pytest.fixture(autouse=True)
def snapshot() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def test_set_null_on_an_optional_belongs_to_is_recorded() -> None:
    class OdNotebook(Model):
        title: str

    class OdNote(Model):
        notebook: OdNotebook | None = field(on_delete="set_null")

    assert OdNote.__bast__.declared_relations["notebook"].on_delete == "set_null"


@pytest.mark.parametrize("action", ["set_null", "cascade", "restrict"])
def test_each_value_is_recorded(action: str) -> None:
    class OdShelf(Model):
        title: str

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

    assert OdBook.__bast__.declared_relations["shelf"].on_delete == action


def test_the_default_records_none() -> None:
    class OdShelf(Model):
        title: str

    class OdBook(Model):
        shelf: OdShelf

    assert OdBook.__bast__.declared_relations["shelf"].on_delete is None


def test_set_null_on_a_required_belongs_to_is_refused() -> None:
    class Notebook(Model):
        title: str

    with pytest.raises(ConfigurationError, match=r"Note\.notebook: on_delete='set_null' needs an optional belongs-to") as caught:

        class Note(Model):  # pyright: ignore[reportUnusedClass]
            notebook: Notebook = field(on_delete="set_null")

    assert "| None" in str(caught.value)


def test_an_unknown_value_is_refused() -> None:
    class OdShelf(Model):
        title: str

    with pytest.raises(ConfigurationError, match="OdBook.shelf") as caught:

        class OdBook(Model):  # pyright: ignore[reportUnusedClass]
            shelf: OdShelf | None = field(on_delete="nullify")  # pyright: ignore[reportArgumentType]

    for value in ("set_null", "cascade", "restrict"):
        assert value in str(caught.value)


def test_on_delete_on_a_plain_field_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"OdThing\.name: .*only for a belongs-to"):

        class OdThing(Model):  # pyright: ignore[reportUnusedClass]
            name: str = field(on_delete="cascade")


def test_on_delete_on_an_annotated_id_column_is_refused() -> None:
    class OdShelf(Model):
        title: str

    with pytest.raises(ConfigurationError, match="only for a belongs-to"):

        class OdBook(Model):  # pyright: ignore[reportUnusedClass]
            shelf: OdShelf | None
            shelf_id: int | None = field(on_delete="set_null")


def test_on_delete_on_has_many_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="a HasMany relation takes no default or options"):

        class OdShelf(Model):  # pyright: ignore[reportUnusedClass]
            books: HasMany["OdBook"] = field(on_delete="cascade")


def test_an_abstract_base_passes_it_to_each_child() -> None:
    class OdUser(Model):
        name: str

    class OdStamped(Model, abstract=True):
        created_by: OdUser | None = field(on_delete="set_null")

    class OdProduct(OdStamped):
        name: str

    class OdOrder(OdStamped):
        total: int

    for child in (OdProduct, OdOrder):
        assert child.__bast__.declared_relations["created_by"].on_delete == "set_null"
