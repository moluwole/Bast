"""The ORM guide (docs/orm/): every example gives what the page shows, and old links to docs/models.md still work.

How an example is written and run is in tests/docs/orm_examples.py. The examples run on SQLite, or on the database
`BAST_TEST_DATABASE_URL` or `TEST_DATABASE_URL` names.
"""

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from bast.testing.database import test_database_url as _database_url
from tests.docs.orm_examples import BadPage, PageExamples, job, parse

REPO = Path(__file__).resolve().parents[2]
GUIDE = REPO / "docs" / "orm"
CHILD = Path(__file__).with_name("orm_examples.py")
PAGES = (
    "index.md",
    "first-models.md",
    "fields.md",
    "table-settings.md",
    "saving.md",
    "queries.md",
    "lookups.md",
    "long-lists.md",
    "totals.md",
    "relations.md",
    "reference-fields.md",
    "reference-queries.md",
)
"""Part 1 of the guide. A new page is added here, so a page cannot go untested."""

MODELS_HEADINGS = (
    "Generating a model",
    "Defining a model",
    "Field types",
    "Identifiers: `Id`",
    "Numbers: `BigInt`, `Int32` and `AsString`",
    "Decimal digits and places",
    "Field options",
    "Names you cannot use",
    "Table names and `class Meta`",
    "Sharing fields: abstract models",
    "The rules",
    "`Meta` on an abstract model",
    "Relations on a base",
    "Public ids",
    "Adding fields to Bast's own models",
    "Rules for extension fields",
    "Defaults and migrations",
    "Reading the fields",
    "Linking to an organization's records",
    "Exposing a model over the API",
    "Relations",
    "When the target is deleted: `on_delete`",
    "Querying and saving",
    "OR: `bast.Q`",
    "Numbered pages: `page()` and `Meta.pagination`",
    "A page of your own rows: `map`",
    "Updating many rows at once: `update()`",
    "Locking rows: `for_update()`",
    "On each database",
    "Lock in a fixed order",
    "What a lock refuses",
    "The context rule",
    "Migrations",
    "Common errors",
    "The notes app so far",
)
"""The headings docs/models.md had before the guide. Other pages, UPGRADE.md and people's bookmarks link to them."""


def _child(command: list[str], cwd: Path, given: str | None = None) -> str:
    env = {name: value for name, value in os.environ.items() if name in ("PATH", "HOME", "TMPDIR", "SYSTEMROOT")}
    done = subprocess.run(
        [sys.executable, *command], input=given, capture_output=True, text=True, cwd=cwd, timeout=120, check=False,
        env=env | {"APP_ENV": "test"},
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout


def problems_of(page: PageExamples, tmp_path: Path) -> list[str]:
    """What the page's examples get wrong, each with its line."""
    url = _database_url(tmp_path)
    # A served model registers its actions for good, so each such example runs in a process of its own.
    served = [example for example in page.examples if "expose = " in example.model]
    batches = [[example for example in page.examples if example not in served], *([example] for example in served)]
    problems: list[str] = []
    for batch in batches:
        output = _child([str(CHILD)], tmp_path, job(batch, url))
        problems += cast(list[str], json.loads(output.splitlines()[-1]))
    return problems


def test_every_page_of_the_guide_is_listed_here() -> None:
    assert sorted(path.name for path in GUIDE.glob("*.md")) == sorted(PAGES)


@pytest.mark.parametrize("name", PAGES)
def test_the_examples_give_what_the_page_shows(name: str, tmp_path: Path) -> None:
    page = parse((GUIDE / name).read_text(encoding="utf-8"))
    if page.examples:
        assert problems_of(page, tmp_path) == []


@pytest.mark.parametrize("name", PAGES)
def test_a_query_is_shown_as_the_bare_call(name: str) -> None:
    """The context is explained once, in the project's files, not wrapped round each query."""
    for example in parse((GUIDE / name).read_text(encoding="utf-8")).examples:
        for call in example.calls:
            assert "async with" not in call.source and "print(" not in call.source, f"{name}:{call.line}"


SEED = """
import asyncio, json, sys
import bast
from app import app
from bast.models import registry
async def seed():
    async with bast.context(actor=bast.system("docs"), org=None):
        for name, rows in json.loads(sys.argv[1]):
            for row in rows:
                values = {k: {"True": True, "False": False}.get(v, v) for k, v in row.items() if k != "id"}
                await registry.resolve(name)(**values).save()
    try:
        await registry.resolve("Note").query().get()
    except bast.MissingContextError as error:
        print(f"{type(error).__name__}: {error}")
asyncio.run(seed())
"""
CALL = """
import json, sys
from starlette.testclient import TestClient
from app import app
with TestClient(app) as client:
    method, path = sys.argv[1].split()[:2]
    answer = client.request(method, path)
    print(json.dumps([answer.status_code, answer.json()]))
"""
PANTHER = "from bast.cli import main; main()"


def _without_times(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_times(item) for item in cast(list[Any], value)]
    if isinstance(value, dict):
        entries = cast(dict[str, Any], value)
        return {key: "a time" if key.endswith("_at") else _without_times(item) for key, item in entries.items()}
    return value


PROJECTS = ("first-models.md",)
"""The pages with a project of their own."""


@pytest.mark.parametrize("name", sorted(set(PAGES) - set(PROJECTS)))
def test_only_a_project_page_shows_files(name: str) -> None:
    """A block titled with a file name runs only as part of a project, so elsewhere it would go untested."""
    page = parse((GUIDE / name).read_text(encoding="utf-8"))
    assert page.files == {} and page.requests == []


def _project(text: str, folder: Path) -> PageExamples:
    """The page, with its files written to `folder`."""
    page = parse(text)
    for path, body in page.files.items():
        file = folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body, encoding="utf-8")
    return page


@pytest.mark.parametrize("name", PROJECTS)
def test_the_pages_project_runs_as_shown(name: str, tmp_path: Path) -> None:
    """The files of the page make an app: `panther` creates its tables, and its scripts and requests answer as shown."""
    text = (GUIDE / name).read_text(encoding="utf-8")
    page = parse(text)
    assert page.files and page.outputs and page.requests
    for kind, what, shown in page.steps:  # in the page's order, so a step that needs a later one fails here too
        if kind == "file":
            file = tmp_path / what
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(shown, encoding="utf-8")
        elif kind == "panther":
            _child(["-c", PANTHER, *shlex.split(what)], tmp_path)
        elif kind == "output":
            assert _child([what], tmp_path) == shown
        else:
            status, got = json.loads(_child(["-c", CALL, what], tmp_path).splitlines()[-1])
            assert (status, _without_times(got)) == (200, _without_times(json.loads(shown)))
    refused = _child(["-c", SEED, "[]"], tmp_path).strip()
    assert refused.split(";")[0] in text  # MissingContextError: No active Bast context


def test_a_field_can_be_added_later_as_shown(tmp_path: Path) -> None:
    """first-models.md, "Add a field later": the warning, the edit to the migration, and the way out when it failed."""
    text = (GUIDE / "first-models.md").read_text(encoding="utf-8")
    page = _project(text, tmp_path)
    _child(["-c", PANTHER, "migration:create"], tmp_path)
    _child(["-c", PANTHER, "migration:run"], tmp_path)
    _child(["-c", SEED, json.dumps([("Notebook", [{"name": "Home"}]), ("Note", [{"notebook_id": 1, "title": "a"}])])], tmp_path)
    before = "    pinned: bool = False\n"
    assert before in page.files["models/notes.py"]
    changed = page.files["models/notes.py"].replace(before, before + "    done: bool = False\n")
    (tmp_path / "models" / "notes.py").write_text(changed, encoding="utf-8")
    old = set((tmp_path / "migrations" / "versions").glob("*.py"))
    _child(["-c", PANTHER, "migration:create"], tmp_path)
    with pytest.raises(AssertionError, match="Cannot add a NOT NULL column"):
        _child(["-c", PANTHER, "migration:run"], tmp_path)
    [revision] = set((tmp_path / "migrations" / "versions").glob("*.py")) - old
    shown = re.search(r"^```diff\n- (.+)\n\+ (.+)\n```", text, re.MULTILINE)
    assert shown is not None
    written = revision.read_text(encoding="utf-8")
    assert written.count(shown[1]) == 1
    revision.write_text(written.replace(shown[1], shown[2]), encoding="utf-8")
    _child(["-c", PANTHER, "migration:run"], tmp_path)
    assert "No changes detected" in _child(["-c", PANTHER, "migration:create"], tmp_path)


def test_every_old_heading_of_the_models_page_is_still_there() -> None:
    text = re.sub(r"^```.*?^```", "", (REPO / "docs" / "models.md").read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
    headings = re.findall(r"^#{2,4} (.+)$", text, re.MULTILINE)
    assert [heading for heading in MODELS_HEADINGS if heading not in headings] == []
    assert headings.count("Public ids") == 2  # the second is `#public-ids_1`, the first `#public-ids`


# --- the checker catches a wrong page ------------------------------------------------------------

GOOD = """
```python title="Model"
from bast import Model


class Note(Model):
    title: str
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |

<!-- statements: 1 -->
```python title="Query"
notes = await Note.query().get()
```

```python title="Response"
[Note(id=1, title="Groceries")]
```
"""


@pytest.mark.parametrize(
    ("shown", "wrong", "said"),
    [
        ('title="Groceries")]', 'title="Shopping")]', "shown"),
        ("statements: 1", "statements: 2", "1 statements, shown 2"),
        ('[Note(id=1, title="Groceries")]', "[Note(id=1)]", "shown"),
        ("Note.query()", "Note.where(nope=1)", "Cannot filter on 'nope'"),
    ],
)
def test_a_wrong_response_is_found(shown: str, wrong: str, said: str, tmp_path: Path) -> None:
    assert problems_of(parse(GOOD), tmp_path) == []
    problem = problems_of(parse(GOOD.replace(shown, wrong)), tmp_path)[0]
    assert said in problem


def test_a_block_that_would_not_be_tested_is_refused() -> None:
    with pytest.raises(BadPage, match="not tested"):
        parse(GOOD + "\n```python\nNote.nope()\n```\n")
    with pytest.raises(BadPage, match="a Query with no Response"):
        parse(GOOD + '\n```python title="Query"\nNote.query()\n```\n')


@pytest.mark.parametrize(
    "block",
    [
        "!!! note\n\n    ```python\n    Note.nope()\n    ```\n",
        "```py\nNote.nope()\n```\n",
        "<!-- statements: 9 -->\n\n```python title=\"Query\"\nnotes = 1\n```\n\n```python title=\"Response\"\n1\n```\n",
    ],
)
def test_a_block_the_checker_would_miss_is_refused(block: str) -> None:
    with pytest.raises(BadPage, match="not tested"):
        parse(GOOD + "\n" + block)


def test_a_difference_between_databases_is_held_to_the_page(tmp_path: Path) -> None:
    """A page may give another count or error for a database, or name the only ones a model works on: each is checked."""
    here = _database_url(tmp_path).split(":")[0].split("+")[0]
    other = "mysql" if here != "mysql" else "sqlite"
    count = "<!-- statements: 1 -->"
    assert problems_of(parse(GOOD.replace(count, f"<!-- statements: 7; {here} 1 -->")), tmp_path) == []
    assert "shown 7" in problems_of(parse(GOOD.replace(count, f"<!-- statements: 1; {here} 7 -->")), tmp_path)[0]
    assert problems_of(parse(GOOD.replace(count, f"<!-- statements: 1; {other} 7 -->")), tmp_path) == []

    model = '```python title="Model"'
    assert problems_of(parse(GOOD.replace(model, f"<!-- only: {here} -->\n{model}")), tmp_path) == []
    problem = problems_of(parse(GOOD.replace(model, f"<!-- only: {other} -->\n{model}")), tmp_path)[0]
    assert f"works on {here}" in problem

    response = '```python title="Response"'
    problem = problems_of(parse(GOOD.replace(response, f"<!-- on: {here} NotFound -->\n{response}")), tmp_path)[0]
    assert "shown 'NotFound'" in problem
    assert problems_of(parse(GOOD.replace(response, f"<!-- on: {other} NotFound -->\n{response}")), tmp_path) == []

    failing = """<!-- on: HERE NotFound: Note TEXT -->
```text title="Response"
Another: error
```"""
    page = GOOD[: GOOD.index('```python title="Query"')] + '```python title="Query"\nawait Note.find_or_fail(99)\n```\n\n' + failing
    page = page.replace("HERE", here)
    assert problems_of(parse(page.replace("TEXT", "not found")), tmp_path) == []
    assert "Note is gone" in problems_of(parse(page.replace("TEXT", "is gone")), tmp_path)[0]


@pytest.mark.parametrize(
    ("block", "note"),
    [
        ("Response", "<!-- statements: 1 -->"),
        ("Query", "<!-- on: mssql ProgrammingError -->"),
        ("Response", "<!-- only: sqlite -->"),
        ("Query", "<!-- statements: 1; mysq 2 -->"),
        ("Response", "<!-- on: msql ProgrammingError -->"),
        ("Model", "<!-- only: postgres -->"),
    ],
)
def test_a_note_that_would_check_nothing_is_refused(block: str, note: str) -> None:
    """A note above the wrong block, or with a mistyped database."""
    fence = f'```python title="{block}"'
    page = GOOD.replace("<!-- statements: 1 -->\n", "")
    assert fence in page
    with pytest.raises(BadPage, match="note"):
        parse(page.replace(fence, f"{note}\n{fence}", 1))


def test_the_runner_leaves_a_database_that_is_not_for_tests_alone(tmp_path: Path) -> None:
    """The search tables too: they are dropped before the model tables, whose own check would come too late."""
    database = tmp_path / "real.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE search_entries (id INTEGER)")
        connection.commit()
    page = parse((GUIDE / "index.md").read_text())
    with pytest.raises(AssertionError, match="Refusing to empty"):
        _child([str(CHILD)], tmp_path, job(page.examples, f"sqlite+aiosqlite:///{database}"))
    with closing(sqlite3.connect(database)) as connection:
        kept = connection.execute("SELECT name FROM sqlite_master WHERE name = 'search_entries'").fetchall()
    assert kept == [("search_entries",)]
