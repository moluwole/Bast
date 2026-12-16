"""Collecting a model declaration along the MRO, with stand-in predicates."""

from typing import Any, ClassVar

import pytest

from bast.errors import ConfigurationError
from bast.models.fields import MISSING
from bast.models.inheritance import (
    AbstractDeclaration,
    Entry,
    accumulated,
    collect,
    merged_meta,
    own_entries,
)


class Model:
    """Stand-in for the real Model root."""


CALLS: list[tuple[type, Any]] = []


def _is_model(klass: type) -> bool:
    return issubclass(klass, Model)


def _is_abstract(klass: type) -> bool:
    return "__bast_abstract__" in vars(klass)


def _evaluate(owner: type, raw: Any) -> Any:
    CALLS.append((owner, raw))
    if isinstance(raw, str):
        return eval(raw, globals())  # noqa: S307
    return raw


def _abstract(name: str, bases: tuple[type, ...], **body: Any) -> type:
    """Build an abstract stand-in whose record holds its own entries and Meta."""
    annotations = body.pop("annotations", {})
    meta = body.pop("meta", {})
    namespace: dict[str, Any] = {"__annotations__": annotations, **body}
    klass = type(name, bases, namespace)
    type.__setattr__(
        klass,
        "__bast_abstract__",
        AbstractDeclaration(entries=tuple(own_entries(klass)), meta=meta),
    )
    return klass


def _collect(klass: type) -> list[Entry]:
    return collect(klass, is_abstract_model=_is_abstract, is_model=_is_model, evaluate=_evaluate)


def _names(entries: list[Entry]) -> list[str]:
    return [e.attr for e in entries]


def test_own_entries_skip_private_and_meta() -> None:
    class Plain:
        __annotations__ = {"a": int, "_b": int, "Meta": type, "c": str}
        a = 1

    entries = own_entries(Plain)
    assert [(e.attr, e.raw, e.value, e.owner) for e in entries] == [
        ("a", int, 1, Plain),
        ("c", str, MISSING, Plain),
    ]


def test_base_fields_come_first_then_the_class_own() -> None:
    base = _abstract("Base", (Model,), annotations={"uid": int, "flag": bool})
    child = type("Child", (base,), {"__annotations__": {"name": str}})
    assert _names(_collect(child)) == ["uid", "flag", "name"]
    assert [e.owner for e in _collect(child)] == [base, base, child]


def test_deep_chain_orders_base_first() -> None:
    a = _abstract("A", (Model,), annotations={"x": int})
    b = _abstract("B", (a,), annotations={"y": int})
    c = type("C", (b,), {"__annotations__": {"z": int}})
    assert _names(_collect(c)) == ["x", "y", "z"]


def test_diamond_counts_the_shared_base_once() -> None:
    root = _abstract("Root", (Model,), annotations={"uid": int})
    left = _abstract("Left", (root,), annotations={"l": int})
    right = _abstract("Right", (root,), annotations={"r": int})
    child = type("Child", (left, right), {"__annotations__": {"own": int}})
    entries = _collect(child)
    assert _names(entries).count("uid") == 1
    assert sorted(_names(entries)) == ["l", "own", "r", "uid"]


def test_equal_redeclaration_keeps_one_copy() -> None:
    a = _abstract("A", (Model,), annotations={"uid": int}, uid=5)
    b = _abstract("B", (Model,), annotations={"uid": int}, uid=5)
    child = type("Child", (a, b), {})
    entries = _collect(child)
    assert _names(entries) == ["uid"]


def test_different_annotation_is_refused_naming_both_owners() -> None:
    a = _abstract("SoftDeleteBase", (Model,), annotations={"uid": int})
    child = type("Product", (a,), {"__annotations__": {"uid": str}})
    with pytest.raises(ConfigurationError) as caught:
        _collect(child)
    assert str(caught.value) == (
        "Product.uid: declared differently by SoftDeleteBase and Product; a field is declared once"
    )


def test_different_value_is_refused() -> None:
    a = _abstract("A", (Model,), annotations={"uid": int}, uid=1)
    b = _abstract("B", (Model,), annotations={"uid": int}, uid=2)
    child = type("Child", (a, b), {})
    with pytest.raises(ConfigurationError, match="declared differently"):
        _collect(child)


def test_mixin_with_fields_is_refused_naming_each_field() -> None:
    class Stamps:
        __annotations__ = {"created_by": int, "updated_by": int}

    child = type("Product", (Stamps, Model), {})
    with pytest.raises(ConfigurationError) as caught:
        _collect(child)
    assert str(caught.value) == (
        "Product: mixin Stamps declares field(s) created_by, updated_by, which would not "
        "become columns: declare it as class Stamps(Model, abstract=True)"
    )


def test_mixin_with_unevaluable_annotation_counts_as_a_field() -> None:
    class Odd:
        __annotations__ = {"thing": "NoSuchName"}

    child = type("Product", (Odd, Model), {})
    with pytest.raises(ConfigurationError, match="field\\(s\\) thing"):
        _collect(child)


def test_mixin_with_classvar_private_and_methods_is_allowed() -> None:
    class Helpful:
        __annotations__ = {"registry": ClassVar[int], "_cache": int, "bare": ClassVar}

        def helper(self) -> int:
            return 1

    child = type("Product", (Helpful, Model), {"__annotations__": {"name": str}})
    assert _names(_collect(child)) == ["name"]


def test_mixin_with_a_meta_is_refused() -> None:
    class Opts:
        class Meta:
            expose = ["list"]

    child = type("Product", (Opts, Model), {})
    with pytest.raises(ConfigurationError) as caught:
        _collect(child)
    assert str(caught.value) == (
        "Product: mixin Opts declares a Meta, which would not be read: "
        "declare it as class Opts(Model, abstract=True)"
    )


def test_mixin_without_a_meta_stays_allowed_beside_an_abstract_base() -> None:
    class Plain:
        def helper(self) -> int:
            return 1

    base = _abstract("Base", (Model,), annotations={"a": int})
    child = type("Child", (Plain, base), {})
    assert _names(_collect(child)) == ["a"]


def test_merged_meta_nearest_wins_option_by_option() -> None:
    a = _abstract("A", (Model,), meta={"expose": ["list"], "cached": True})
    b = _abstract("B", (a,), meta={"expose": ["get"]})
    child = type("Child", (b,), {})
    assert merged_meta(child, {"tools": False}) == {
        "expose": ["get"],
        "cached": True,
        "tools": False,
    }
    assert merged_meta(child, {"expose": ["x"]})["expose"] == ["x"]


def test_merged_meta_with_nothing_inherited_is_the_own_options() -> None:
    child = type("Child", (Model,), {})
    assert merged_meta(child, {"a": 1}) == {"a": 1}
    assert merged_meta(child, {}) == {}


def test_diamond_shared_base_is_never_compared_with_itself() -> None:
    root = _abstract("Root", (Model,), annotations={"uid": int})
    left = _abstract("Left", (root,), annotations={"l": int})
    right = _abstract("Right", (root,), annotations={"r": int})
    child = type("Child", (left, right), {})
    CALLS.clear()
    entries = _collect(child)
    assert [e for e in entries if e.attr == "uid"] == [Entry("uid", int, MISSING, root)]
    assert [c for c in CALLS if c[0] is root] == []


def test_unevaluable_annotation_on_redeclaration_is_a_configuration_error() -> None:
    a = _abstract("A", (Model,), annotations={"uid": "NoSuchName"})
    b = _abstract("B", (Model,), annotations={"uid": "NoSuchName"})
    child = type("Child", (a, b), {})
    with pytest.raises(ConfigurationError) as caught:
        _collect(child)
    assert str(caught.value).startswith("Child.uid: cannot evaluate annotation 'NoSuchName' (")
    assert isinstance(caught.value.__cause__, NameError)


def test_string_and_real_annotation_compare_equal_and_keep_one_copy() -> None:
    a = _abstract("A", (Model,), annotations={"uid": "int"})
    b = _abstract("B", (Model,), annotations={"uid": int})
    entries = _collect(type("Child", (a, b), {}))
    assert [(e.attr, e.owner) for e in entries] == [("uid", b)]


def test_mixin_with_string_classvar_annotation_is_allowed() -> None:
    class Helpful:
        __annotations__ = {"registry": "ClassVar[int]"}

    child = type("Product", (Helpful, Model), {"__annotations__": {"name": str}})
    assert _names(_collect(child)) == ["name"]


def test_abstract_record_passes_classvar_through_and_drops_private() -> None:
    base = _abstract(
        "Base", (Model,), annotations={"tag": ClassVar[int], "_hidden": int, "uid": int}
    )
    entries = _collect(type("Child", (base,), {}))
    assert _names(entries) == ["tag", "uid"]


def test_concrete_model_in_the_mro_is_skipped() -> None:
    concrete = type("Concrete", (Model,), {"__annotations__": {"secret": int}})
    abstract = _abstract("Base", (Model,), annotations={"uid": int})
    child = type("Child", (concrete, abstract), {})
    assert _names(_collect(child)) == ["uid"]


def test_child_redeclaring_an_abstract_field_identically_keeps_the_base_entry() -> None:
    base = _abstract("Base", (Model,), annotations={"uid": int}, uid=3)
    child = type("Child", (base,), {"__annotations__": {"uid": int}, "uid": 3})
    entries = _collect(child)
    assert [(e.attr, e.owner) for e in entries] == [("uid", base)]


def test_merged_meta_reads_only_abstract_records_and_own() -> None:
    class Mixin:
        class Meta:
            expose = ["list"]

    base = _abstract("Base", (Model,), meta={"cached": True})
    child = type("Child", (Mixin, base), {})
    assert merged_meta(child, {}) == {"cached": True}


def test_accumulated_adds_up_base_first_then_own() -> None:
    a = _abstract("A", (Model,), meta={"checks": ["a"]})
    b = _abstract("B", (Model,), meta={"checks": ["b1", "b2"], "expose": ["list"]})
    c = _abstract("C", (a,), meta={})
    child = type("Child", (c, b), {})
    # dataclass order: the reversed MRO (B before A, as later bases' fields come first)
    assert accumulated(child, {"checks": ["own"]}, "checks") == ["b1", "b2", "a", "own"]
    assert accumulated(child, {}, "checks") == ["b1", "b2", "a"]
    assert accumulated(child, {}, "indexes") == []


def test_accumulated_counts_a_diamond_base_once() -> None:
    root = _abstract("Root", (Model,), meta={"checks": ["root"]})
    left = _abstract("Left", (root,), meta={"checks": ["left"]})
    right = _abstract("Right", (root,), meta={})
    child = type("Child", (left, right), {})
    assert accumulated(child, {}, "checks") == ["root", "left"]


def test_accumulated_passes_a_non_list_through() -> None:
    a = _abstract("A", (Model,), meta={"checks": ["a"]})
    child = type("Child", (a,), {})
    assert accumulated(child, {"checks": "oops"}, "checks") == "oops"
