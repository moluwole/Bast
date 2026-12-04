"""Not collected by the suite (no `test_` file name): `tests/test_fresh_process.py` runs it in a pytest
subprocess, ahead of a CLI test, so that the shop is first imported inside `fresh_process`.

It must not import the shop (`tests.apps.minishop`, `tests.support.shop_*`) at the top."""

import sys

from bast.app import Bast
from bast.database import engine as bast_db
from bast.models import registry
from tests.conftest import ALL_FEATURES

SHOP_MODELS = "tests.support.shop_models"


def test_build_the_shop_app_in_a_fresh_process(fresh_process: None) -> None:
    assert SHOP_MODELS not in sys.modules, "the run must not import the shop models before `fresh_process` does"
    sys.modules.pop("tests.apps.minishop", None)
    try:
        Bast(modules=["tests.apps.minishop"], features=ALL_FEATURES)
        assert "Order" in registry.models
    finally:
        bast_db.reset()
