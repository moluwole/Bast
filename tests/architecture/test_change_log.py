"""The change log stays in its layers (17tnw2bu95x, item 5).

`bast.change_log` is the audit feature's module: it builds entries, and imports no engine and no `bast.database`; the
statements that write them run in the models layer (`bast.models.changes`). The models layer never imports the audit
feature: `bast.change_log` hands it what it needs (`set_writer`). Both running and type-only imports count.
See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from tests.architecture._bast import ENGINES, bast_imports, bast_modules, describe, is_under

CHANGE_LOG = "bast.change_log"
CHANGES = "bast.models.changes"


def test_the_change_log_modules_exist() -> None:
    assert {CHANGE_LOG, CHANGES} <= set(bast_modules())


def test_change_log_imports_no_engine_and_no_database() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if e.source == CHANGE_LOG and (is_under(e.target, *ENGINES) or is_under(e.target, "bast.database"))
    ]
    assert importing == []


def test_the_models_layer_never_imports_the_audit_feature() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if is_under(e.source, "bast.models") and is_under(e.target, CHANGE_LOG, "bast.audit", "bast.modules.audit")
    ]
    assert importing == []
