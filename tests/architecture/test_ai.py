"""The AI package stays a leaf: provider SDKs stay in their drivers, and `bast.ai` reaches neither the
data layer nor a door, and loads only when an app asks for it.

A provider SDK is imported only by its own driver (every import counts, inside functions too). `bast.ai`
never imports SQLAlchemy, the database layer or model persistence, and no door, the app or the CLI at
run time. Nothing imports `bast.ai` at module level from outside it, so `import bast` stays cheap and an
app without the AI extra still starts. A driver reaches only the driver interface and the errors.
See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.architecture._imports import ImportEdge, Kind
from tests.architecture._bast import bast_imports, describe, is_under
from tests.architecture._rules import engine_imports_outside
from tests.architecture.test_layers import DOOR_SIDE

# Module names are relative to `bast`. No Bast module may import a provider SDK yet: each driver's delivery
# adds its own module, such as "ai.drivers.anthropic", when it creates the file (a name that matches no file
# raises, so the entry cannot be written ahead of the file).
AI_PROVIDER_SDKS: dict[str, tuple[str, ...]] = {"anthropic": (), "openai": ()}

DATA_LAYER = ("sqlalchemy", "bast.database", "bast.models.persistence")

# Modules outside `bast.ai` that may import it at module level. None: a feature's module definition
# (`bast.modules.ai`) imports `bast.ai` inside functions only.
MODULE_LEVEL_IMPORTERS: tuple[str, ...] = ()

# What a driver may import from Bast: the interface it implements, the errors it raises, and its siblings.
DRIVER_REACH = ("bast.ai.driver", "bast.errors", "bast.ai.drivers")

AI_SAMPLE_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.mark.parametrize("sdk", sorted(AI_PROVIDER_SDKS))
def test_provider_sdk_only_in_its_driver(sdk: str) -> None:
    assert engine_imports_outside(sdk, allowed=AI_PROVIDER_SDKS[sdk]) == []


def data_layer_violations(edges: Iterable[ImportEdge]) -> list[str]:
    # Every import kind: the package must not reach the data layer at all.
    return [describe(e) for e in edges if is_under(e.source, "bast.ai") and is_under(e.target, *DATA_LAYER)]


def door_violations(edges: Iterable[ImportEdge]) -> list[str]:
    return [
        describe(e)
        for e in edges
        if is_under(e.source, "bast.ai") and e.kind != "type_checking" and is_under(e.target, *DOOR_SIDE)
    ]


def module_level_violations(edges: Iterable[ImportEdge]) -> list[str]:
    return [
        describe(e)
        for e in edges
        if e.kind == "module"
        and is_under(e.target, "bast.ai")
        and not is_under(e.source, "bast.ai", *MODULE_LEVEL_IMPORTERS)
    ]


def driver_violations(edges: Iterable[ImportEdge]) -> list[str]:
    """Edges from a driver to Bast beyond the driver interface, the errors and its siblings.

    `type_checking` edges count too. `from bast.ai import driver` records an edge to `bast.ai` itself
    (names `("driver",)`) before the one to `bast.ai.driver`: the first is allowed when every name it takes
    is a submodule within the reach, and no other edge to `bast.ai` is.
    """

    def reaches(e: ImportEdge) -> bool:
        if e.target == "bast.ai" and e.names:
            return all(is_under(f"bast.ai.{n}", *DRIVER_REACH) for n in e.names)
        return is_under(e.target, *DRIVER_REACH)

    return [
        describe(e)
        for e in edges
        if is_under(e.source, "bast.ai.drivers") and is_under(e.target, "bast") and not reaches(e)
    ]


def test_ai_imports_no_data_layer() -> None:
    assert data_layer_violations(bast_imports()) == []


def test_ai_imports_no_door_app_or_cli() -> None:
    assert door_violations(bast_imports()) == []


def test_nothing_imports_ai_at_module_level() -> None:
    assert module_level_violations(bast_imports()) == []


def test_drivers_import_only_the_driver_interface() -> None:
    assert driver_violations(bast_imports()) == []


def _edge(source: str, target: str, kind: Kind = "module", names: tuple[str, ...] = ()) -> ImportEdge:
    return ImportEdge(source=source, target=target, names=names, kind=kind, line=1)


def test_data_layer_rule_reports_planted_edges_of_every_kind() -> None:
    planted = [
        _edge("bast.ai.core", "sqlalchemy.orm", "function"),
        _edge("bast.ai.core", "bast.database", "type_checking"),
        _edge("bast.ai.core", "bast.models.persistence"),
    ]
    assert len(data_layer_violations(planted)) == 3
    assert data_layer_violations([_edge("bast.ai.core", "bast.errors"), _edge("bast.models", "sqlalchemy")]) == []


def test_door_rule_reports_a_planted_running_edge_and_allows_type_only() -> None:
    assert len(door_violations([_edge("bast.ai.core", "bast.rest", "function")])) == 1
    assert len(door_violations([_edge("bast.ai.core", "bast.app")])) == 1
    assert door_violations([_edge("bast.ai.core", "bast.rest", "type_checking")]) == []
    assert door_violations([_edge("bast.ai.core", "bast.errors"), _edge("bast.app", "bast.rest")]) == []


def test_module_level_rule_reports_a_planted_import_into_ai() -> None:
    assert len(module_level_violations([_edge("bast.app", "bast.ai.core")])) == 1
    assert len(module_level_violations([_edge("bast.modules.ai", "bast.ai")])) == 1
    inside_functions = [_edge("bast.modules.ai", "bast.ai.core", "function")]
    assert module_level_violations(inside_functions + [_edge("bast.ai.core", "bast.ai.driver")]) == []
    assert module_level_violations([_edge("bast.app", "bast.ai.core", "type_checking")]) == []


def test_driver_rule_reports_a_planted_reach_beyond_the_interface() -> None:
    source = "bast.ai.drivers.anthropic"
    assert len(driver_violations([_edge(source, "bast.ai.config")])) == 1
    assert len(driver_violations([_edge(source, "bast.settings", "type_checking")])) == 1
    assert driver_violations([_edge(source, "anthropic"), _edge(source, "json")]) == []
    allowed = [_edge(source, "bast.ai.driver"), _edge(source, "bast.errors"), _edge(source, "bast.ai.drivers.base")]
    assert driver_violations(allowed) == []


def test_driver_rule_allows_the_interface_imported_from_its_package() -> None:
    source = "bast.ai.drivers.anthropic"
    # `from bast.ai import driver` and `from .. import driver`: an edge to the package, then to the submodule.
    allowed = [_edge(source, "bast.ai", names=("driver",)), _edge(source, "bast.ai.driver")]
    assert driver_violations(allowed) == []
    assert len(driver_violations([_edge(source, "bast.ai", names=("config",)), _edge(source, "bast.ai.config")])) == 2
    assert len(driver_violations([_edge(source, "bast.ai", names=("driver", "config"))])) == 1
    assert len(driver_violations([_edge(source, "bast.ai")])) == 1


def test_sdk_rule_reports_a_planted_import() -> None:
    found = engine_imports_outside(
        "anthropic", allowed=["drivers.anthropic"], root=AI_SAMPLE_DIR, package="ai_sample"
    )
    assert [Path(v.source).name for v in found] == ["core.py"]


def test_sdk_rule_allows_its_driver() -> None:
    found = engine_imports_outside(
        "anthropic", allowed=["drivers.anthropic", "core"], root=AI_SAMPLE_DIR, package="ai_sample"
    )
    assert found == []
