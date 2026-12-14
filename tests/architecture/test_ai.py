"""The AI package stays a leaf: provider SDKs stay in their drivers, and `bast.ai` reaches neither the
data layer nor a door, and loads only when an app asks for it.

A provider SDK is imported only by its own driver (every import counts, inside functions too). `bast.ai`
never imports SQLAlchemy, the database layer or model persistence, and no door, the app or the CLI at
run time. Nothing imports `bast.ai` at module level from outside it, so `import bast` stays cheap and an
app without the AI extra still starts. A driver reaches only the driver interface and the errors.
See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from pathlib import Path

import pytest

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


def test_ai_imports_no_data_layer() -> None:
    importing = [
        describe(e) for e in bast_imports() if is_under(e.source, "bast.ai") and is_under(e.target, *DATA_LAYER)
    ]  # every import kind: the package must not reach the data layer at all
    assert importing == []


def test_ai_imports_no_door_app_or_cli() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if is_under(e.source, "bast.ai") and e.kind != "type_checking" and is_under(e.target, *DOOR_SIDE)
    ]
    assert importing == []


def test_nothing_imports_ai_at_module_level() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if e.kind == "module"
        and is_under(e.target, "bast.ai")
        and not is_under(e.source, "bast.ai", *MODULE_LEVEL_IMPORTERS)
    ]
    assert importing == []


def test_drivers_import_only_the_driver_interface() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if is_under(e.source, "bast.ai.drivers") and is_under(e.target, "bast") and not is_under(e.target, *DRIVER_REACH)
    ]
    assert importing == []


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
