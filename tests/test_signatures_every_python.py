"""Bast reads the parameter names of an app's functions without needing their types to exist (17tnw2bwxrd).

From Python 3.14 `inspect.signature` evaluates a function's annotations, so a name imported only for type checking, or of a
class that comes later, was a NameError at start-up, for a function of which Bast needs only the parameters. Each function
here is written both ways an app can write it without quotes: `future` (`from __future__ import annotations`) and `bare`,
which Python allows from 3.14.
"""

import itertools
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

from bast import actions, events
from bast.errors import ConfigurationError
from bast.views import pages

_modules = itertools.count()

SPELLINGS = [
    "future",
    pytest.param(
        "bare", marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="a NameError before Python 3.14")
    ),
]

HEADER = """
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from decimal import Decimal as Unknown
"""

FUNCTIONS = {
    "page": """
from bast.views import page
@page("/aep/{number}")
async def show(page: Unknown, number: Unknown) -> Unknown: ...
""",
    "queued event handler": """
from bast import on
@on("aep.happened", queued=True)
async def handler(ctx: Unknown, payload: Unknown) -> None: ...
""",
    "after action": """
from bast._after_actions import AfterAction, after_actions
async def work(ctx: Unknown, finished: Unknown) -> None: ...
after_actions([AfterAction(work)], frozenset({"database"}))
""",
    "action middleware": """
from bast._action_chain import action_middleware
async def middleware(call: Unknown, call_next: Unknown) -> Unknown: ...
action_middleware([middleware])
""",
    "override hook": """
from bast.auth.actions import Login
class AepLogin(Login, override=True):
    async def admit(self, ctx: Unknown, user: Unknown, credential: Unknown) -> None: ...
""",
}


@pytest.fixture(autouse=True)
def _registries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(pages, "registry", dict(pages.registry))
    with (
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        yield


def run(monkeypatch: pytest.MonkeyPatch, spelling: str, source: str) -> Any:
    """`source` run as a module of its own in `spelling`."""
    text = HEADER + source
    if spelling == "future":
        text = "from __future__ import annotations\n" + text
    name = f"tests._signatures_{next(_modules)}"
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    exec(compile(text, name, "exec", dont_inherit=True), module.__dict__)  # noqa: S102
    return module


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("source", FUNCTIONS.values(), ids=FUNCTIONS.keys())
def test_a_type_that_does_not_exist_at_run_time_is_no_error(
    monkeypatch: pytest.MonkeyPatch, source: str, spelling: str
) -> None:
    run(monkeypatch, spelling, source)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_page_that_misses_a_path_parameter_is_still_refused(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    with pytest.raises(ConfigurationError, match=r"must take the path parameter\(s\) number"):
        run(
            monkeypatch,
            spelling,
            """
from bast.views import page
@page("/aep/{number}")
async def show(page: Unknown) -> None: ...
""",
        )


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_report_whose_types_do_not_exist_is_refused_by_name(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    """A report's types are its input, so they must exist: the error names the report."""
    with pytest.raises(ConfigurationError, match=r"Report AepReport\.query has annotations that cannot be resolved"):
        run(
            monkeypatch,
            spelling,
            """
from bast.reports import Column, Report
class AepReport(Report):
    \"\"\"Doc.\"\"\"
    policy = "public"
    columns = (Column("day", "date"),)
    async def query(self, ctx, since: Unknown): ...
""",
        )


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_job_whose_types_do_not_exist_is_refused_by_name(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    with pytest.raises(ConfigurationError, match=r"AepJob\.handle has annotations that cannot be resolved"):
        run(
            monkeypatch,
            spelling,
            """
from bast import Context, Job
class AepJob(Job):
    \"\"\"Doc.\"\"\"
    policy = "public"
    async def handle(self, ctx: Context, number: Unknown) -> None: ...
""",
        )
