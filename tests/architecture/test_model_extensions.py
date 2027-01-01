"""The model extensions module (`bast.models.extensions`) imports nothing from `bast.auth` or `bast.organizations`.

It merges an app's abstract models into whichever built-in models `registry.configure` is given; only `bast.app`
knows those are `User`, `Organization` and `Membership`. So the model layer stays loadable without the auth and
organizations packages. Every import counts: module level, inside functions and under `if TYPE_CHECKING:`.

See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from tests.architecture._bast import bast_imports, describe, is_under

MODULE = "bast.models.extensions"


def test_the_extensions_module_imports_neither_auth_nor_organizations() -> None:
    edges = [e for e in bast_imports() if e.source == MODULE]
    assert edges, f"the scan found no imports in {MODULE}"
    assert [describe(e) for e in edges if is_under(e.target, "bast.auth", "bast.organizations")] == []
