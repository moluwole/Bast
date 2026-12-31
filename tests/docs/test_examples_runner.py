"""The docs example runner (docs/examples_runner.py), which `pytest docs` uses.

`classify` decides whether a block is complete; `PageRunner` runs a page's complete blocks in one
fresh interpreter, so Bast's process-wide registries never leak between pages.
"""

import importlib.util
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO / "docs" / "examples_runner.py"


def _load() -> ModuleType:
    name = "bast_docs_examples_runner"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner_module = _load()
classify = runner_module.classify
PageRunner = runner_module.PageRunner


# --- classify --------------------------------------------------------------------------------


def test_a_self_contained_block_is_complete() -> None:
    assert classify("print(1)", set()) == []


def test_an_undefined_name_makes_a_block_partial() -> None:
    assert classify("x = Note()", set()) == ["uses Note"]


def test_a_name_defined_earlier_on_the_page_counts() -> None:
    assert classify("x = Note()", {"Note"}) == []


def test_a_module_that_is_not_installed_makes_a_block_partial() -> None:
    assert classify("from models import Note", set()) == ["imports models"]


def test_a_missing_name_from_an_installed_module_is_left_to_fail() -> None:
    assert classify("from bast import Nope", set()) == []


def test_a_missing_name_that_is_an_installed_module_is_a_forgotten_import() -> None:
    # not partial: the block runs and fails with NameError, so a lost `import` line is caught
    assert classify("x = bast.Model", set()) == []
    assert classify("print(datetime.date.today())", set()) == []
    assert classify("app = bast.Bast", set()) == []
    assert classify("time.sleep(0)", set()) == []


@pytest.mark.parametrize(
    ("source", "defined", "reasons"),
    [
        ("await send(email, 'a', 'b')", {"send"}, ["uses email"]),  # not an attribute base
        ("print(token)", set[str](), ["uses token"]),
        ("x = code.upper()", set[str](), ["uses code"]),  # the module `code` has no `upper`
        ("assert email.verified", set[str](), ["uses email"]),
        ("redis.get('k')", set[str](), ["uses redis"]),  # not bast and not the standard library
        ("this.s", set[str](), ["uses this"]),  # never antigravity or this
        ("bast.Model\nprint(bast)", set[str](), ["uses bast"]),  # one use that is not `bast.attr`
    ],
)
def test_a_module_name_used_as_a_variable_is_a_fragment(source: str, defined: set[str], reasons: list[str]) -> None:
    assert classify(source, defined) == reasons


def test_a_fragment_still_names_a_forgotten_import() -> None:
    assert classify("Note(bast.Model)", set()) == ["uses Note", "forgot import bast?"]


def test_a_walrus_in_a_comprehension_binds_at_module_scope() -> None:
    assert classify("[y := i for i in range(3)]\nprint(y)", set()) == []


@pytest.mark.parametrize("handler", ["ImportError", "ModuleNotFoundError", "(OSError, ImportError)"])
def test_an_import_guarded_by_try_except_import_error_is_complete(handler: str) -> None:
    source = f"try:\n    import not_installed_xyz\nexcept {handler}:\n    not_installed_xyz = None\n"
    assert classify(source, set()) == []


@pytest.mark.parametrize("handler", ["ValueError", "Exception", "BaseException", ""])
def test_an_import_guarded_by_a_broader_or_unrelated_handler_is_partial(handler: str) -> None:
    source = f"try:\n    import not_installed_xyz\nexcept {handler}:\n    not_installed_xyz = None\n"
    assert classify(source.replace("except :", "except:"), set()) == ["imports not_installed_xyz"]


def test_a_relative_import_makes_a_block_partial() -> None:
    assert classify("from . import x", set()) == ["relative import"]


def test_a_snippet_include_is_partial() -> None:
    assert classify('--8<-- "examples/x.py"', set()) == ["includes a file (--8<--)"]


def test_top_level_await_is_allowed() -> None:
    assert classify("await asyncio.sleep(0)", {"asyncio"}) == []


def test_a_name_used_inside_a_function_counts() -> None:
    assert classify("def f():\n    return ctx", set()) == ["uses ctx"]


def test_reasons_are_sorted_and_unique() -> None:
    source = "import models\nimport models\nx = Note\ny = Note\nz = ctx"
    assert classify(source, set()) == ["imports models", "uses Note", "uses ctx"]


@pytest.mark.parametrize(
    "source",
    [
        "[y for y in range(3)]",
        "def f():\n    global g\n    g = 1",
        "def f():\n    global g\n    g = 1\nf()\nprint(g)",
        "(n := 1)",
        "try:\n    pass\nexcept Exception as e:\n    print(e)",
        "class A:\n    b = 1\n    c = b",
        "import os.path\nos.getcwd()",
        "def f(a, *args, k=1, **kw):\n    return a, args, k, kw",
        "import asyncio\nawait asyncio.sleep(0)\nasync def g():\n    return asyncio",
        "print(__name__)",
    ],
)
def test_no_false_positives(source: str) -> None:
    assert classify(source, set()) == []


@pytest.mark.parametrize(
    "source",
    [
        "limit: int = 3",
        "class Note:\n    title: str\n    if True:\n        body: str",
        "class Note:\n    Text = str\n    title: Text",
        "class Note:\n    from datetime import date\n    due: date",
        "import asyncio\nlimit: int = 3\nawait asyncio.sleep(0)",
    ],
    ids=["a variable", "a condition in a class", "a name of the class", "an import in the class", "top-level await"],
)
def test_annotations_do_not_make_a_block_partial(source: str) -> None:
    """Python 3.14 compiles annotations in a scope of their own, with names it adds itself."""
    assert classify(source, set()) == []


def test_an_undefined_name_in_an_annotation_makes_a_block_partial() -> None:
    assert classify("class Note:\n    author: Writer", set()) == ["uses Writer"]


def test_unparsable_source_raises() -> None:
    with pytest.raises(SyntaxError):
        classify("def (", set())


# --- PageRunner ------------------------------------------------------------------------------


@pytest.fixture
def runner() -> Iterator[ModuleType]:
    page = PageRunner(timeout=120)
    try:
        yield page
    finally:
        page.close()


def test_a_pages_blocks_share_a_namespace(runner: ModuleType) -> None:
    assert runner.run("x = 1", "page.md:1").status == "passed"
    assert runner.run("assert x == 1", "page.md:5").status == "passed"


def test_a_partial_block_is_skipped_with_the_reason(runner: ModuleType) -> None:
    outcome = runner.run("x = Note()", "page.md:1")
    assert outcome.status == "skipped"
    assert "uses Note" in outcome.detail


def test_a_name_only_a_skipped_block_defines_makes_the_next_block_skipped(runner: ModuleType) -> None:
    assert runner.run("note = Note()", "page.md:1").status == "skipped"
    outcome = runner.run("print(note)", "page.md:5")
    assert outcome.status == "skipped"
    assert "uses note" in outcome.detail


def test_an_import_error_fails(runner: ModuleType) -> None:
    outcome = runner.run("from bast import Nope", "page.md:1")
    assert outcome.status == "failed"
    assert "ImportError" in outcome.detail


def test_a_failure_points_at_the_page(runner: ModuleType) -> None:
    outcome = runner.run("x = 1\nassert x == 2", "docs/features/jobs.md:42")
    assert outcome.status == "failed"
    assert "AssertionError" in outcome.detail
    assert "docs/features/jobs.md:42" in outcome.detail


def test_a_syntax_error_fails(runner: ModuleType) -> None:
    outcome = runner.run("def (", "page.md:1")
    assert outcome.status == "failed"
    assert "SyntaxError" in outcome.detail


def test_top_level_await_runs(runner: ModuleType) -> None:
    assert runner.run("import asyncio", "page.md:1").status == "passed"
    outcome = runner.run("await asyncio.sleep(0)\nresult = 7", "page.md:5")
    assert outcome.status == "passed", outcome.detail
    assert runner.run("assert result == 7", "page.md:9").status == "passed"


def test_printing_does_not_corrupt_the_protocol(runner: ModuleType) -> None:
    source = 'print("{\\"status\\": \\"failed\\"}")\nimport os\nos.system("echo hello")'
    assert runner.run(source, "page.md:1").status == "passed"
    assert runner.run("print(2)", "page.md:5").status == "passed"


def test_the_working_directory_is_a_fresh_empty_temp_dir(runner: ModuleType) -> None:
    source = (
        "import os\n"
        "assert os.listdir('.') == [], os.listdir('.')\n"
        f"assert os.path.realpath(os.getcwd()) != os.path.realpath({str(REPO)!r})\n"
        "open('x.db', 'w').close()\n"
    )
    outcome = runner.run(source, "page.md:1")
    assert outcome.status == "passed", outcome.detail
    assert not (REPO / "x.db").exists()
    assert (Path(runner.workdir) / "x.db").exists()


def test_a_block_does_not_inherit_the_runners_future_imports(runner: ModuleType) -> None:
    outcome = runner.run('def f(x: int): pass\nassert f.__annotations__["x"] is int', "page.md:1")
    assert outcome.status == "passed", outcome.detail


def test_the_page_namespace_is_the_main_module(runner: ModuleType) -> None:
    source = (
        "from __future__ import annotations\n"
        "import dataclasses, sys, typing\n"
        "@dataclasses.dataclass\n"
        "class Order:\n"
        "    item: Item\n"
        "class Item:\n"
        "    pass\n"
        "assert typing.get_type_hints(Order)['item'] is Item\n"
        "assert sys.modules['__main__'].Item is Item\n"
    )
    outcome = runner.run(source, "page.md:1")
    assert outcome.status == "passed", outcome.detail


def test_a_failed_block_says_its_names_remain(runner: ModuleType) -> None:
    outcome = runner.run("x = 1\nraise ValueError('boom')", "page.md:1")
    assert outcome.status == "failed"
    assert "ValueError: boom" in outcome.detail
    assert "names it bound before failing" in outcome.detail


def test_a_failed_block_that_bound_nothing_says_nothing_about_names(runner: ModuleType) -> None:
    outcome = runner.run("raise ValueError('boom')", "page.md:1")
    assert outcome.status == "failed"
    assert "ValueError: boom" in outcome.detail
    assert "names it bound before failing" not in outcome.detail


def test_a_failed_block_that_rebound_a_name_says_its_names_remain(runner: ModuleType) -> None:
    assert runner.run("x = 1", "page.md:1").status == "passed"
    outcome = runner.run("x = 2\nraise ValueError('boom')", "page.md:5")
    assert outcome.status == "failed"
    assert "names it bound before failing" in outcome.detail


def test_only_an_allowlisted_environment_reaches_the_child(monkeypatch: pytest.MonkeyPatch) -> None:
    leaks = ("GITHUB_TOKEN", "OPENAI_API_KEY", "DATABASE_URL", "QUEUE_DRIVER", "SOMETHING_ELSE",
             "UV_PUBLISH_TOKEN", "UV_INDEX_X_PASSWORD")  # fmt: skip
    for name in leaks:
        monkeypatch.setenv(name, "leak")
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("LC_DOCS_TEST", "kept")
    monkeypatch.setenv("LOCALAPPDATA", "kept")
    page = PageRunner(timeout=120)
    try:
        source = (
            "import os\n"
            f"for name in {leaks!r}:\n"
            "    assert name not in os.environ, name\n"
            "assert os.environ['LOCALAPPDATA'] == 'kept'\n"
            "assert os.environ['TZ'] == 'UTC'\n"
            "assert os.environ['LC_DOCS_TEST'] == 'kept'\n"
            "assert 'PATH' in os.environ\n"
        )
        outcome = page.run(source, "page.md:1")
        assert outcome.status == "passed", outcome.detail
    finally:
        page.close()


def test_two_pages_do_not_share_registries() -> None:
    source = (
        "from bast import policy\n"
        "@policy('docs.runner.pin')\n"
        "def pin(actor, record):\n"
        "    return True\n"
    )
    first, second = PageRunner(timeout=120), PageRunner(timeout=120)
    try:
        assert first.run(source, "a.md:1").status == "passed"
        outcome = second.run(source, "b.md:1")
        assert outcome.status == "passed", outcome.detail
        # in one interpreter, the same name twice is an error: proves the pages are separate
        again = first.run(source, "a.md:9")
        assert again.status == "failed"
        assert "already registered" in again.detail
    finally:
        first.close()
        second.close()


def test_a_hung_block_times_out_and_the_next_runs_in_a_new_child() -> None:
    page = PageRunner(timeout=2)
    try:
        outcome = page.run("import time\ntime.sleep(30)", "page.md:1")
        assert outcome.status == "failed"
        assert "timed out after 2s" in outcome.detail
        assert "lost" in outcome.detail
        assert 'File "page.md:1", line 2' in outcome.detail  # where it hung (faulthandler)
        assert page.run("print(1)", "page.md:5").status == "passed"
    finally:
        page.close()


def test_the_hang_trace_comes_from_the_parent_not_a_timer() -> None:
    # the block cancels the child's own timer: the trace must still come (the parent asks for it)
    page = PageRunner(timeout=2)
    try:
        source = "import faulthandler, time\nfaulthandler.cancel_dump_traceback_later()\ntime.sleep(30)"
        outcome = page.run(source, "page.md:1")
        assert outcome.status == "failed"
        assert 'File "page.md:1", line 3' in outcome.detail
    finally:
        page.close()


def test_the_timeout_detail_shows_the_trace_not_earlier_output() -> None:
    page = PageRunner(timeout=2)
    try:
        source = "import sys, time\nsys.stderr.write('JUNK\\n' * 2000)\nsys.stderr.flush()\ntime.sleep(30)"
        outcome = page.run(source, "page.md:1")
        assert outcome.status == "failed"
        assert 'File "page.md:1", line 4' in outcome.detail
        assert "JUNK" not in outcome.detail
    finally:
        page.close()


def test_a_reply_with_the_right_id_but_no_status_is_out_of_step(runner: ModuleType) -> None:
    source = (
        "import json, os, sys\n"
        "frame = sys._getframe()\n"
        "while frame is not None and not isinstance(frame.f_locals.get('request'), dict):\n"
        "    frame = frame.f_back\n"
        "line = (json.dumps({'id': frame.f_locals['request']['id']}) + '\\n').encode()\n"
        "for fd in range(3, 64):\n"
        "    try:\n"
        "        os.write(fd, line)\n"
        "    except OSError:\n"
        "        pass\n"
    )
    outcome = runner.run(source, "page.md:1")
    assert outcome.status == "failed"
    assert "out of step" in outcome.detail
    assert runner.run("print(1)", "page.md:9").status == "passed"


def test_a_child_that_dies_fails_the_block_and_the_next_runs(runner: ModuleType) -> None:
    assert runner.run("x = 1", "page.md:1").status == "passed"
    outcome = runner.run("import os, sys\nsys.stderr.write('last words\\n')\nsys.stderr.flush()\nos._exit(1)", "page.md:5")
    assert outcome.status == "failed"
    assert "last words" in outcome.detail
    assert "lost" in outcome.detail
    assert runner.run("print(1)", "page.md:9").status == "passed"
    # the namespace went with the child
    assert runner.run("print(x)", "page.md:13").status == "skipped"


def test_a_forged_reply_does_not_pass_the_block(runner: ModuleType) -> None:
    source = (
        "import os\n"
        "for fd in range(3, 64):\n"
        "    try:\n"
        "        os.write(fd, b'{\"status\": \"passed\", \"detail\": \"\"}\\n')\n"
        "    except OSError:\n"
        "        pass\n"
        "raise ValueError('boom')\n"
    )
    outcome = runner.run(source, "page.md:1")
    assert outcome.status == "failed", outcome.detail
    assert "out of step" in outcome.detail
    assert runner.run("print(1)", "page.md:9").status == "passed"
    assert runner.run("assert 1 + 1 == 2", "page.md:13").status == "passed"


def test_input_fails_at_once_instead_of_reading_the_protocol() -> None:
    page = PageRunner(timeout=10)
    try:
        outcome = page.run("input()", "page.md:1")
        assert outcome.status == "failed"
        assert "EOFError" in outcome.detail
        assert page.run("import sys\nassert sys.stdin.read() == ''", "page.md:5").status == "passed"
    finally:
        page.close()


def test_a_missing_name_that_is_a_module_fails_with_name_error(runner: ModuleType) -> None:
    outcome = runner.run("x = bast.Model", "page.md:1")
    assert outcome.status == "failed"
    assert "NameError" in outcome.detail


def test_close_removes_the_temp_dir_and_is_idempotent() -> None:
    page = PageRunner(timeout=120)
    assert page.run("open('f.txt', 'w').close()", "page.md:1").status == "passed"
    workdir = Path(page.workdir)
    assert workdir.exists()
    page.close()
    assert not workdir.exists()
    page.close()


# --- collection ------------------------------------------------------------------------------


@pytest.mark.parametrize("dist", [[], ["--dist", "worksteal"], ["--dist", "loadgroup"]], ids=["load", "worksteal", "loadgroup"])
def test_a_pages_blocks_stay_on_one_xdist_worker(tmp_path: Path, dist: list[str]) -> None:
    for name in ("conftest.py", "examples_runner.py"):
        (tmp_path / name).write_text((REPO / "docs" / name).read_text())
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    blocks = ["```python\nx0 = 0\n```\n"]
    blocks += [f"```python\nx{i} = x{i - 1} + 1\n```\n" for i in range(1, 20)]
    blocks.append("```python\nassert x19 == 19\n```\n")
    (tmp_path / "page.md").write_text("# Page\n\n" + "\nSome text.\n\n".join(blocks))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-n", "2", *dist, "page.md"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    assert "21 passed" in result.stdout, result.stdout[-3000:]


def test_a_skipped_block_is_reported_at_its_page_and_line(tmp_path: Path) -> None:
    for name in ("conftest.py", "examples_runner.py"):
        (tmp_path / name).write_text((REPO / "docs" / name).read_text())
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "page.md").write_text(
        "# Page\n\n"
        '<!-- skip: next "needs a server" -->\n'
        "```python\nx = 1\n```\n\n"
        "```python\nprint(Note)\n```\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "page.md"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    skipped = [line for line in result.stdout.splitlines() if line.startswith("SKIPPED")]
    assert skipped == [
        "SKIPPED [1] page.md:4: needs a server",
        "SKIPPED [1] page.md:8: partial example: uses Note",
    ], result.stdout[-3000:]


def test_the_main_suite_never_collects_the_docs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert not [line for line in result.stdout.splitlines() if ".md::" in line]
