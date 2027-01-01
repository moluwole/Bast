"""`Meta.search`: parsed and checked when the model is declared, whatever features the app has."""

from typing import Any, Literal, cast

import pytest

from bast import Model, field
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.fields import FieldSpec, is_filterable
from bast.search.declaration import SearchSpec


def declare(search: Any, name: str = "Probe") -> type[Model]:
    """Declare a throwaway model whose `Meta.search` is `search`; undeclare it afterwards."""

    class Meta:
        pass

    Meta.search = search  # type: ignore[attr-defined]
    namespace: dict[str, Any] = {
        "__annotations__": {
            "title": str,
            "body": str | None,
            "secret": str,
            "count": int,
            "status": Literal["open", "done"],
            "flag": bool,
            "name": str,
            "payload": dict[str, Any],
            "customer": "Customer",
            "tier": Literal["gold", "silver"],
        },
        "secret": field(hidden=True),
        "tier": field(default="silver", hidden=True),
        "Meta": Meta,
        "__module__": __name__,
    }
    return cast(Any, type(Model))(name, (Model,), namespace)


@pytest.fixture(autouse=True)
def forget_probe() -> Any:
    yield
    registry.models.pop("Probe", None)


def spec_of(search: Any) -> SearchSpec:
    spec = declare(search).__bast__.search
    assert spec is not None
    return spec


def test_text_weights_to_classes() -> None:
    assert spec_of({"text": {"title": 3, "body": 1}}).text == (("title", 1), ("body", 2))


def test_bare_list_means_weight_one() -> None:
    assert spec_of({"text": ["title", "body"]}).text == (("title", 1), ("body", 1))


def test_more_than_four_weights_refused() -> None:
    with pytest.raises(ConfigurationError, match="at most 4"):
        declare({"text": {"title": 5, "body": 4, "name": 3, "secret": 2, "x": 1}})


def test_five_fields_over_four_weights_is_fine_when_weights_repeat() -> None:
    spec = spec_of({"text": {"title": 4, "body": 3, "name": 2}})
    assert [cls for _, cls in spec.text] == [1, 2, 3]


def test_hidden_field_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"secret.*hidden"):
        declare({"text": ["secret"]})


def test_non_str_text_field_refused() -> None:
    with pytest.raises(ConfigurationError, match="count"):
        declare({"text": ["count"]})


def test_unknown_field_refused() -> None:
    with pytest.raises(ConfigurationError, match="nope"):
        declare({"text": ["nope"]})


def test_non_positive_weight_refused() -> None:
    with pytest.raises(ConfigurationError, match="positive"):
        declare({"text": {"title": 0}})


def test_facet_type_refused() -> None:
    with pytest.raises(ConfigurationError, match="Literal, bool, int"):
        declare({"text": ["title"], "facets": ["name"]})


def test_facets_accept_literal_bool_int() -> None:
    assert spec_of({"text": ["title"], "facets": ["status", "flag", "count"]}).facets == ("status", "flag", "count")


def test_filter_must_be_list_filter() -> None:
    with pytest.raises(ConfigurationError, match="payload"):
        declare({"text": ["title"], "filters": ["payload"]})


def test_hidden_filter_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"filters.*'secret' is a hidden field"):
        declare({"text": ["title"], "filters": ["secret"]})


def test_hidden_facet_refused() -> None:
    """`tier` would be a facet (a Literal) but for being hidden: refused for that, as a filter too."""
    with pytest.raises(ConfigurationError, match=r"facets.*'tier' is a hidden field"):
        declare({"text": ["title"], "facets": ["tier"]})
    with pytest.raises(ConfigurationError, match=r"filters.*'tier' is a hidden field"):
        declare({"text": ["title"], "filters": ["tier"]})


def test_belongs_to_filter_and_facet_by_relation_name() -> None:
    spec = spec_of({"text": ["title"], "filters": ["customer"], "facets": ["customer"]})
    assert spec.filters == ("customer_id",)
    assert spec.facets == ("customer_id",)


def test_empty_text_refused() -> None:
    with pytest.raises(ConfigurationError, match="text"):
        declare({"text": []})


def test_missing_text_refused() -> None:
    with pytest.raises(ConfigurationError, match="text"):
        declare({"filters": ["status"]})


def test_fingerprint_changes_with_weights() -> None:
    a = spec_of({"text": {"title": 3, "body": 1}})
    registry.models.pop("Probe")
    b = spec_of({"text": {"title": 1, "body": 3}})
    registry.models.pop("Probe")
    c = spec_of({"text": {"title": 3, "body": 1}})
    assert a.fingerprint != b.fingerprint
    assert a.fingerprint == c.fingerprint
    assert len(a.fingerprint) == 16


def test_unknown_key_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"facet.*facets"):
        declare({"text": ["title"], "facet": ["status"]})


@pytest.mark.parametrize("key", ["meaning", "files"])
def test_later_keys_are_not_available_yet(key: str) -> None:
    with pytest.raises(ConfigurationError, match="not available yet"):
        declare({"text": ["title"], key: True})


def test_search_must_be_a_dict() -> None:
    with pytest.raises(ConfigurationError, match="Meta.search"):
        declare(["title"])


def test_no_search_means_none() -> None:
    assert declare(None).__bast__.search is None


def test_is_filterable() -> None:
    plain = FieldSpec(name="a", python_type=str, nullable=False)
    assert is_filterable(plain)
    assert not is_filterable(FieldSpec(name="a", python_type=str, nullable=False, hidden=True))
    assert not is_filterable(FieldSpec(name="a", python_type=dict[str, Any], nullable=False))


@pytest.mark.parametrize("name", ["q", "first", "after", "facets", "across_organizations"])
@pytest.mark.parametrize("key", ["filters", "facets"])
def test_filter_or_facet_shadowing_a_search_parameter_refused(key: str, name: str) -> None:
    class Meta:
        search = {"text": ["title"], key: [name]}

    namespace: dict[str, Any] = {
        "__annotations__": {"title": str, name: Literal["x", "y"]},
        "Meta": Meta,
        "__module__": __name__,
    }
    with pytest.raises(ConfigurationError, match=rf"{name!r} shadows a parameter of Model\.search"):
        cast(Any, type(Model))("Probe", (Model,), namespace)
