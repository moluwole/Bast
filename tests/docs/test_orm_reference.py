"""The ORM reference pages list every public field type, option, lookup and method, each with a tested example.

A new option or method fails here until it has an entry in docs/orm/reference-fields.md or reference-queries.md.
"""

import inspect
import re
from pathlib import Path
from typing import Any

import pytest

import bast
from bast.models import aggregate
from bast.models.base import META_OPTIONS, Model
from bast.models.query import LOOKUPS, OffsetPage, Page, Query
from bast.models.soft_delete import SoftDelete

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "orm"
CLASSES = (Model, Query, aggregate.Aggregate, Page, OffsetPage, SoftDelete)
MEASURES = sorted(set(aggregate.__all__) - {"Aggregate", "build_aggregate", "Bucket", "Measure"})
FIELD_TYPES = (
    "str", "Id", "int", "BigInt", "Annotated[int, Int32]", "bool", "float", "Decimal", "Annotated[Decimal, AsString]",
    "datetime", "date", "UUID", "Literal[...]", "dict[str, Any]", "SomeModel", "HasMany[\"SomeModel\"]",
)


def _entries(name: str) -> dict[str, str]:
    """Each `###` heading of the page, without its backticks, and the text under it."""
    parts = re.split(r"^### (.+)$", (GUIDE / name).read_text(encoding="utf-8"), flags=re.MULTILINE)
    return {head.replace("`", ""): re.split(r"^## ", body, flags=re.MULTILINE)[0] for head, body in zip(parts[1::2], parts[2::2], strict=True)}


def _methods() -> list[tuple[str, str, Any]]:
    found: list[tuple[str, str, Any]] = []
    for cls in CLASSES:
        for name, member in vars(cls).items():
            function: Any = getattr(member, "__func__", member)  # a classmethod's own function
            if name.startswith("_") or not inspect.isfunction(function):
                continue
            if (inspect.getdoc(function) or "").startswith("For framework use"):
                continue
            found.append((cls.__name__, name, function))
    return found


@pytest.mark.parametrize(("cls", "name", "function"), _methods(), ids=lambda value: value if isinstance(value, str) else "")
def test_every_method_has_an_entry(cls: str, name: str, function: Any) -> None:
    entry = _entries("reference-queries.md").get(f"{cls}.{name}()")
    assert entry is not None, f"reference-queries.md has no entry `{cls}.{name}()`"
    signature = re.search(r'```python title="Signature"\n(.*?)```', entry, re.DOTALL)
    assert signature is not None, f"{cls}.{name}() has no signature"
    for parameter in list(inspect.signature(function).parameters)[1:]:
        assert re.search(rf"\b{parameter}\b", signature[1]), f"{cls}.{name}() does not show {parameter}"
    queries = re.findall(r'```python title="Query"\n(.*?)```', entry, re.DOTALL)
    assert any(f".{name}(" in query for query in queries), f"{cls}.{name}() has no example"


@pytest.mark.parametrize("name", MEASURES)
def test_every_measure_and_bucket_has_an_entry(name: str) -> None:
    entry = _entries("reference-queries.md").get(name)
    assert entry is not None and f"{name}(" in entry


@pytest.mark.parametrize("name", sorted(LOOKUPS))
def test_every_lookup_has_an_entry(name: str) -> None:
    entry = _entries("reference-queries.md").get(name)
    assert entry is not None and f"__{name}=" in entry


@pytest.mark.parametrize("name", list(inspect.signature(bast.field).parameters))
def test_every_field_option_has_an_entry(name: str) -> None:
    entry = _entries("reference-fields.md").get(name)
    assert entry is not None and f"{name}=" in entry and 'title="Model"' in entry


@pytest.mark.parametrize("name", sorted(META_OPTIONS))
def test_every_meta_option_has_an_entry(name: str) -> None:
    entry = _entries("reference-fields.md").get(f"Meta.{name}")
    assert entry is not None and f"{name} = " in entry and 'title="Model"' in entry


@pytest.mark.parametrize("name", FIELD_TYPES)
def test_every_field_type_has_an_entry(name: str) -> None:
    entry = _entries("reference-fields.md").get(name)
    assert entry is not None and 'title="Model"' in entry
