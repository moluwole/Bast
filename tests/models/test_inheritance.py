"""Collecting a model declaration along the MRO, with stand-in predicates."""

from typing import Any, ClassVar

import pytest

from bast.errors import ConfigurationError
from bast.models.fields import MISSING
from bast.models.inheritance import (
    AbstractDeclaration,
    Entry,
    collect,
    merged_meta,
    own_entries,
)


class Model:
    """Stand-in for the real Model root."""


def _is_model(klass: type) -> bool:
    return issubclass(klass, Model)


def _is_abstract(klass: type) -> bool:
    return "__bast_abstract__" in vars(klass)


def _evaluate(owner: type, raw: Any) -> Any:
    if isinstance(raw, str):
        return eval(raw, vars(__import__(owner.__module__, fromlist=["x"])))  # noqa: S307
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
