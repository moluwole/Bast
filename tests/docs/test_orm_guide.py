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
    "bulk-and-locks.md",
    "contexts.md",
    "hidden-rows.md",
    "extending.md",
    "migrations.md",
    "testing.md",
    "coming-from-django.md",
    "reference-fields.md",
    "reference-queries.md",
)
"""The pages of the guide. A new page is added here, so a page cannot go untested."""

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
    # A served model registers its actions for good, and Bast's own models are declared once, so each such example
    # runs in a process of its own.
    served = [example for example in page.examples if "expose = " in example.model or example.features]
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
            contexts = call.source.count("async with")
            allowed = name == "contexts.md" or (name == "relations.md" and contexts == 2)  # about a second context
            wrapped = contexts > 0 and not allowed
            assert not wrapped and "print(" not in call.source, f"{name}:{call.line}"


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


PROJECTS = ("first-models.md", "migrations.md", "testing.md")
"""The pages with a project of their own."""


@pytest.mark.parametrize("name", sorted(set(PAGES) - set(PROJECTS)))
def test_only_a_project_page_shows_files(name: str) -> None:
    """A block titled with a file name runs only as part of a project, so elsewhere it would go untested."""
    page = parse((GUIDE / name).read_text(encoding="utf-8"))
    assert page.files == {} and page.requests == []
    assert [step for step in page.steps if step[0] != "panther"] == []


def _project(text: str, folder: Path) -> PageExamples:
    """The page, with its files written to `folder`."""
    page = parse(text)
    for path, body in page.files.items():
        file = folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body, encoding="utf-8")
    return page


WIPE = """
import asyncio, sys
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from bast.testing.database import check_safe_to_empty
def wipe(connection):
    metadata = sa.MetaData()
    metadata.reflect(connection)
    metadata.drop_all(connection)
async def main():
    check_safe_to_empty(sys.argv[1])
    engine = create_async_engine(sys.argv[1])
    async with engine.begin() as connection:
        await connection.run_sync(wipe)
    await engine.dispose()
asyncio.run(main())
"""
SQL = """
import asyncio, sys
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
async def main():
    engine = create_async_engine(sys.argv[1])
    async with engine.begin() as connection:
        await connection.execute(sa.text(sys.argv[2]))
    await engine.dispose()
asyncio.run(main())
"""
PAGE_URL = "sqlite+aiosqlite:///notes.db"
"""The database every project page uses: replaced by the one the tests run on."""


def _command(kind: str, arguments: str, folder: Path) -> tuple[int, str]:
    """`panther ...`, `python -m pytest ...` or `python file.py`: its exit code, and all it printed."""
    command = {"panther": ["-c", PANTHER], "pytest": ["-m", "pytest", "-p", "no:cacheprovider"], "python": []}[kind]
    kept = ("PATH", "HOME", "TMPDIR", "SYSTEMROOT", "BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL")
    # No `.pyc`: a file edited twice in one second, to the same size, would run as it was before.
    env = {name: value for name, value in os.environ.items() if name in kept} | {"PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run(
        [sys.executable, *command, *shlex.split(arguments)], capture_output=True, text=True, cwd=folder, timeout=120, check=False, env=env,
    )
    return done.returncode, done.stdout + done.stderr


def _prints(shown: str, printed: str) -> bool:
    """Whether every line of `shown` is one `printed` has, where `...` is any text."""
    patterns = [".*".join(re.escape(part) for part in line.rstrip().split("...")) for line in shown.splitlines()]
    return all(re.search(f"^{pattern}$", printed, re.MULTILINE) for pattern in patterns)


def _added(block: str, migration: str, line: str, database: str) -> str:
    """`migration` with `block` above the line that starts with `line`, or at the end of `upgrade()` where there is none."""
    if line and database == "sqlite":
        assert f"\n    {line}" in migration, f"no {line!r} in {migration}"
    above = bool(line) and f"\n    {line}" in migration
    before, found, after = migration.partition(f"\n    {line}" if above else "\n\ndef downgrade()")
    assert found, f"no downgrade() in {migration}"
    return before.rstrip() + ("\n\n" if above else "\n") + block + found + after


def run_project(page: PageExamples, folder: Path) -> None:
    """Do what the page says, in its order: a step that needs a later one fails here too."""
    url = _database_url(folder)
    database = url.split(":")[0].split("+")[0]
    if database != "sqlite":
        _child(["-c", WIPE, url], folder)
    done: tuple[int, str] | None = None
    """The last command's exit code and output, until a block under it, or the next command, says what it should be."""
    try:
        for place, (kind, what, shown) in enumerate(page.steps):
            if database not in page.only.get(place, [database]):
                continue
            if kind == "fails":
                assert done is not None and done[0] != 0 and _prints(shown, done[1]), f"shown to fail with {shown!r}: {done}"
                done = None
                continue
            assert done is None or done[0] == 0, done[1][-3000:]
            if kind == "prints":
                assert done is not None and _prints(shown, done[1]), f"shown {shown!r}: {done}"
            done = None
            if kind == "file" and "/..." in what:
                [revision] = folder.glob(what.replace("...", "*"))
                written = revision.read_text(encoding="utf-8")
                revision.write_text(written[: written.index("def upgrade()")] + shown, encoding="utf-8")
            elif kind in ("append", "above"):
                name, line = what.split("\n")
                [revision] = folder.glob(name.replace("...", "*"))
                revision.write_text(_added(shown, revision.read_text(encoding="utf-8"), line, database), encoding="utf-8")
            elif kind == "file":
                file = folder / what
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(shown.replace(PAGE_URL, url) if database != "sqlite" else shown, encoding="utf-8")
            elif kind == "edit":
                revision = max((folder / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)
                written = revision.read_text(encoding="utf-8")
                assert written.count(what) == 1, f"{what!r} is not one line of {written}"
                revision.write_text(written.replace(what, shown), encoding="utf-8")
            elif kind == "sql":
                _child(["-c", SQL, url if database != "sqlite" else PAGE_URL, what], folder)
            elif kind in ("panther", "pytest", "python"):
                done = _command(kind, what, folder)
            elif kind == "output":
                assert _child([what], folder) == shown
            elif kind == "request":
                status, got = json.loads(_child(["-c", CALL, what], folder).splitlines()[-1])
                assert (status, _without_times(got)) == (200, _without_times(json.loads(shown)))
        assert done is None or done[0] == 0, done[1][-3000:]
    finally:
        if database != "sqlite":
            _child(["-c", WIPE, url], folder)


@pytest.mark.parametrize("name", PROJECTS)
def test_the_pages_project_runs_as_shown(name: str, tmp_path: Path) -> None:
    """The files of the page make an app: `panther` creates its tables, and its scripts and requests answer as shown."""
    page = parse((GUIDE / name).read_text(encoding="utf-8"))
    assert page.files
    if name == "first-models.md":  # its one edit is of a migration the reader makes: `test_a_field_can_be_added_later_as_shown`
        page.steps = [step for step in page.steps if step[0] != "edit"]
    run_project(page, tmp_path)


def test_a_query_with_no_context_says_what_the_first_page_shows(tmp_path: Path) -> None:
    text = (GUIDE / "first-models.md").read_text(encoding="utf-8")
    _project(text, tmp_path)
    refused = _child(["-c", SEED, "[]"], tmp_path).strip()
    assert refused.split(";")[0] in text  # MissingContextError: No active Bast context


PROJECT = f"""
```python title="app.py"
from bast import Bast, Settings

app = Bast(modules=["models"], features=["database"], settings=Settings(database_url="{PAGE_URL}"))
```

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

```sh
panther migration:create -m "notes"
```

```text title="Output"
Created migrations/versions/..._notes.py
```

```sh
panther migration:run
```
"""
AGAIN = '\n```sh\npanther migration:create\n```\n\n```text title="TITLE"\nSHOWN\n```\n'


def test_a_project_page_is_held_to_what_its_commands_print(tmp_path: Path) -> None:
    folders = iter(tmp_path / str(number) for number in range(9))

    def run(text: str) -> None:
        folder = next(folders)
        folder.mkdir()
        run_project(parse(text), folder)

    def again(title: str, shown: str) -> str:
        return PROJECT + AGAIN.replace("TITLE", title).replace("SHOWN", shown)

    here = _database_url(tmp_path).split(":")[0].split("+")[0]
    other = "mysql" if here != "mysql" else "sqlite"
    run(again("Output", "No changes detected"))
    with pytest.raises(AssertionError, match="shown 'Created"):
        run(again("Output", "Created ..."))
    with pytest.raises(AssertionError, match="shown to fail"):
        run(again("Error", "No changes detected"))
    run(again("Output", "No changes detected").replace("```text", f"<!-- only: {here} -->\n```text"))
    run(again("Output", "Nothing like this").replace("```text", f"<!-- only: {other} -->\n```text"))
    edited = '\n```python title="migrations/versions/..._notes.py"\ndef upgrade() -> None:\n    raise ValueError("typo")\n```\n'
    at = PROJECT.index("```sh\npanther migration:run")
    with pytest.raises(AssertionError, match="typo"):
        run(PROJECT[:at] + edited.lstrip() + "\n" + PROJECT[at:])
    run(PROJECT[:at] + edited.lstrip() + "\n" + PROJECT[at:] + '\n```text title="Error"\nValueError: typo\n```\n')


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


def _page(model: str, rows: str, query: str, response: str, notes: str = "", model_notes: str = "") -> PageExamples:
    """One example, for the tests of the checker below."""
    return parse(
        f'{model_notes}```python title="Model"\n{model}\n```\n\n{rows}\n{notes}```python title="Query"\n{query}\n```\n\n'
        f'```python title="Response"\n{response}\n```\n'
    )


SCOPED = """from bast import Actor, Model, Query, scope


class Memo(Model):
    title: str
    author_id: int


@scope(Memo)
def own_memos(actor: Actor, query: Query[Memo]) -> Query[Memo]:
    return query.where(author_id=int(actor.id or 0))"""
MEMOS = """Rows in `Memo`:

| id | title | author_id | organization_id |
|---|---|---|---|
| 1 | Plan | 1 | 1 |
| 2 | Budget | 2 | 1 |
| 3 | Rent | 1 | 2 |
"""


@pytest.mark.parametrize(
    ("caller", "found"),
    [
        ("user 1 org 1", '["Plan"]'),
        ("user 2 org 1", '["Budget"]'),
        ("system org 1", '["Plan", "Budget"]'),
        ("system org 2", '["Rent"]'),
        ("system org none", "[]"),
    ],
)
def test_a_query_can_be_asked_by_someone(caller: str, found: str, tmp_path: Path) -> None:
    """`as:` says who asks, in which organization: scopes and the organization filter apply as in an app."""
    query = 'titles = [memo.title for memo in await Memo.query().order_by("id").get()]'
    features = "<!-- features: auth organizations -->\n"
    page = _page(SCOPED, MEMOS, query, found, f"<!-- as: {caller} -->\n", features)
    assert problems_of(page, tmp_path) == []
    wrong = _page(SCOPED, MEMOS, query, '["Nothing"]', f"<!-- as: {caller} -->\n", features)
    assert "shown ['Nothing']" in problems_of(wrong, tmp_path)[0]


HELD = "from bast import Model\n\n\nclass Note(Model):\n    title: str"
TWO = "Rows in `Note`:\n\n| id | title |\n|---|---|\n| 1 | Groceries |\n| 2 | Holiday |\n"


def test_a_row_can_be_held_and_a_query_run_as_an_action(tmp_path: Path) -> None:
    """`held:` locks a row in another transaction; `in: action` runs the query in an action, whose errors differ."""
    query = "note = await Note.where(id=1).for_update(nowait=True).first()"
    busy = '"Busy: The database is busy; try again in a moment"'
    held = "<!-- held: Note 1 -->\n"
    assert problems_of(_page(HELD, TWO, query, busy, held + "<!-- in: action -->\n"), tmp_path) == []
    assert "Note" in problems_of(_page(HELD, TWO, query, busy, "<!-- in: action -->\n"), tmp_path)[0]  # nobody holds it
    assert "Busy" not in problems_of(_page(HELD, TWO, query, busy, held), tmp_path)[0].split("shown")[0]


def test_an_example_can_extend_basts_own_models(tmp_path: Path) -> None:
    model = (
        "from bast import Model\nfrom bast.auth.models import User\n\n\n"
        "class AccountFields(Model, abstract=True):\n    seats: int = 5"
    )
    rows = "Rows in `User`:\n\n| id | name | seats |\n|---|---|---|\n| 1 | Ada | 5 |\n| 2 | Bob | 9 |\n"
    notes = "<!-- features: auth -->\n<!-- extend: User=AccountFields -->\n"
    page = _page(model, rows, "users = await User.query().where(seats=9).get()", '[User(id=2, name="Bob", seats=9)]', "", notes)
    assert problems_of(page, tmp_path) == []


def test_the_end_of_a_long_error_can_be_left_out(tmp_path: Path) -> None:
    text = GOOD.replace("notes = await Note.query().get()", "note = await Note.find_or_fail(99)")
    text = text.replace('```python title="Response"\n[Note(id=1, title="Groceries")]', '```text title="Response"\nNotFound: Note ...')
    assert problems_of(parse(text), tmp_path) == []
    assert "NotFound: Notes" in problems_of(parse(text.replace("Note ...", "Notes ...")), tmp_path)[0]


@pytest.mark.parametrize("note", ["as: user", "as: org 1 2", "held: Note", "in: job", "as: admin org 1"])
def test_a_note_that_says_nothing_clear_is_refused(note: str) -> None:
    with pytest.raises(BadPage, match="note"):
        parse(GOOD.replace("<!-- statements: 1 -->", f"<!-- {note} -->"))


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


def test_a_query_that_writes_by_assignment_does_not_reach_the_next_one(tmp_path: Path) -> None:
    """Each query starts from the rows the page shows, also when the one before changed a record with no `save()`."""
    change = GOOD.replace("notes = await Note.query().get()", 'note = await Note.find_or_fail(1)\nnote.title = "Changed"\ntitle = str(note.title)')
    change = change.replace("<!-- statements: 1 -->\n", "").replace('[Note(id=1, title="Groceries")]', '"Changed"')
    query = GOOD[GOOD.index("<!-- statements: 1 -->") :]
    assert problems_of(parse(change + query), tmp_path) == []


def test_rows_the_checker_would_miss_are_refused() -> None:
    with pytest.raises(BadPage, match="not tested"):
        parse(GOOD + "\nRows in `Note` afterwards:\n\n| id | title |\n|---|---|\n| 1 | Wrong |\n")


def test_true_is_not_one(tmp_path: Path) -> None:
    query = "count = await Note.query().count()"
    assert problems_of(_page(HELD, TWO.replace("| 2 | Holiday |\n", ""), query, "1"), tmp_path) == []
    assert "shown True" in problems_of(_page(HELD, TWO.replace("| 2 | Holiday |\n", ""), query, "True"), tmp_path)[0]


def test_a_block_can_add_lines_to_a_migration_and_a_script_can_be_run(tmp_path: Path) -> None:
    page = parse(
        '```python title="migrations/versions/..._x.py, at the end of upgrade()"\n    two()\n```\n\n'
        '```python title="hello.py"\nprint("hello")\n```\n\n```sh\npython hello.py\n```\n\n```text title="Output"\nhello\n```\n'
    )
    revision = tmp_path / "migrations" / "versions" / "1_x.py"
    revision.parent.mkdir(parents=True)
    revision.write_text("def upgrade():\n    one()\n\n\ndef downgrade():\n    pass\n", encoding="utf-8")
    run_project(page, tmp_path)
    assert revision.read_text(encoding="utf-8") == "def upgrade():\n    one()\n    two()\n\n\ndef downgrade():\n    pass\n"


def test_a_block_can_go_above_a_line_of_a_migration(tmp_path: Path) -> None:
    page = parse('```python title="migrations/versions/..._x.py, above # Bast: restore"\n    two()\n```\n')
    revision = tmp_path / "migrations" / "versions" / "1_x.py"
    revision.parent.mkdir(parents=True)
    revision.write_text("def upgrade():\n    one()\n\n    # Bast: restore the rest\n    three()\n", encoding="utf-8")
    run_project(page, tmp_path)
    expected = "def upgrade():\n    one()\n\n    two()\n\n    # Bast: restore the rest\n    three()\n"
    assert revision.read_text(encoding="utf-8") == expected


def test_true_is_not_one_in_the_rows_after_a_query(tmp_path: Path) -> None:
    counted = HELD.replace("title: str", "count: int")
    rows = "Rows in `Note`:\n\n| id | count |\n|---|---|\n| 1 | 1 |\n"
    page = _page(counted, rows, "count = await Note.query().count()", "1")
    page.examples[0].calls[0].rows_now.append(("Note", [{"id": "1", "count": "True"}]))
    assert "now holds" in problems_of(page, tmp_path)[0]


def test_a_block_goes_to_the_end_when_the_migration_lacks_the_line(tmp_path: Path) -> None:
    """Bast writes `# Bast: on SQLite, ...` only on SQLite: there it must be found, elsewhere the end will do."""
    text = "def upgrade():\n    one()\n\n\ndef downgrade():\n    pass\n"
    assert _added("    two()\n", text, "# Bast: restore", "postgresql") == text.replace("one()\n", "one()\n    two()\n")
    with pytest.raises(AssertionError, match="restore"):
        _added("    two()\n", text, "# Bast: restore", "sqlite")
