"""Reads and runs the examples of the ORM guide (docs/orm/), for tests/docs/test_orm_guide.py.

On a page, an example is a run of titled blocks:

- ```python title="Model"``` starts one: the classes it declares. A ```text title="Error"``` right after it is
  what declaring them (or starting an app with them) raises.
- "Rows in `Note`:" and a table: what is in the table before each query.
- ```python title="Query"```: the bare call. `<!-- statements: 1 -->` above it is how many statements it sends;
  `<!-- statements: 1; mysql 2 -->` when a database differs.
- `<!-- only: postgresql sqlite -->` above a Model: on every other database its table must be refused.
- `<!-- on: mssql ProgrammingError: a part of its text -->` above a Response: the error on that database instead.
- A reader never sees these notes, and no test reads the text around them: say the same in the text.
- ```python title="Response"```: the query's value; ```text title="Response"``` is the error it raises, as
  `ErrorClass: message`. A record shows every field it declares. A `...` string stands for any string.
- "Rows in `Note` now:" and a table: what is in the table after the query.

`<!-- features: search -->` above a Model turns on more features than `database`, and
`<!-- extend: User=AccountFields -->` adds the fields of a class of the Model block to one of Bast's own models.

With `organizations`, organizations 1 (Acme) and 2 (Globex) are there, a row goes into the one its `organization_id`
column names, else 1, and a query is asked in organization 1. Above a Query:

- `<!-- as: user 2 org 1 -->`: who asks (`user N` or `system`), and the organization (`org N`, `org none`).
- `<!-- held: Note 1 -->`: another transaction has locked that row.
- `<!-- in: action -->`: the query runs in an action, not in a context of a script. Some errors differ.

A text Response that ends in `...` is the start of the error.

Blocks titled with a file name are one small project per page: every file is written, `panther` makes the
tables, and each script's Output and each Request's Answer must be what the page shows. In a project:

- An Output under a ```sh``` block is the lines its last command prints, among others; an Error is the same for a
  command that must fail. `...` in a line stands for any text. The commands run are `panther migration:` and `python`.
- `migrations/versions/..._color.py` is the migration made with that message: the block replaces its functions.
- `migrations/versions/..._color.py, at the end of upgrade()` adds the block's lines there, and
  `..., above # Bast: on SQLite, restore` adds them above the first line that starts so
  (Bast writes that line only on SQLite; elsewhere they go to the end).
- ```diff``` changes one line, or a part of one, of the newest migration.
- ```sql``` is one statement, run on the project's database.
- `<!-- only: mysql mariadb -->` above any of these: a step for a reader on those databases.

Run as a program, this file is the child process that runs a page's examples: it reads a job on stdin and prints the
problems as JSON.
"""

import ast
import importlib
import asyncio
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

BLOCK = re.compile(
    r"^(?P<notes>(?:<!-- (?:statements|features|only|on|as|held|in|extend): [^\n]* -->\n)*)"
    r'```(?P<lang>\w+)(?: title="(?P<title>[^"]+)")?\n(?P<body>.*?)^```$'
    r"|^Rows in `(?P<model>\w+)`(?P<now> now)?:\n\n(?P<table>(?:\|[^\n]*\n)+)",
    re.MULTILINE | re.DOTALL,
)
MISSED = re.compile(
    r"^[ \t]+```(?:py(?:thon)?|sh|sql|diff)\b.*$|^```py\b.*$|^[ \t]*<!-- (?:statements|features|only|on|as|held|in|extend):[^\n]*\n(?!```|<!-- (?:statements|features|only|on|as|held|in|extend):)",
    re.MULTILINE,
)
"""What `BLOCK` would pass over without a word: an indented or `py` block, and a note that is not right above its block."""


@dataclass
class Call:
    """One Query block and what the page shows under it."""

    source: str
    line: int
    statements: str | None = None
    asker: str | None = None
    held: str | None = None
    action: bool = False
    otherwise: str | None = None
    """`mssql ProgrammingError`: the error on that database, where the page says the response is another one."""
    response: str | None = None
    rows_now: list[tuple[str, list[dict[str, str]]]] = field(default_factory=list[tuple[str, list[dict[str, str]]]])


@dataclass
class Example:
    """One Model block, its rows, and the queries that run on them."""

    model: str
    line: int
    features: list[str]
    only: list[str]
    extend: list[str] = field(default_factory=list[str])
    error: str | None = None
    rows: list[tuple[str, list[dict[str, str]]]] = field(default_factory=list[tuple[str, list[dict[str, str]]]])
    calls: list[Call] = field(default_factory=list[Call])


@dataclass
class PageExamples:
    """Everything a page shows: its examples, and the files of its project."""

    examples: list[Example]
    files: dict[str, str]
    rows: list[tuple[str, list[dict[str, str]]]]
    outputs: dict[str, str]
    requests: list[tuple[str, str]]
    steps: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    only: dict[int, list[str]] = field(default_factory=dict[int, list[str]])
    """The databases a step is for, by its place in `steps`; a step for all of them is not here."""
    """What a reader does, in the page's order: (file, its name, its text), (panther, the arguments, ""),
    (output, the script, what it prints), (request, the request, its answer), (edit, the old line, the new line),
    (pytest, the arguments, ""), and after a command (prints, "", the lines) or (fails, "", the lines)."""


class BadPage(Exception):
    """The page's blocks do not make a complete example, so part of it would go untested."""


def _note(notes: str, name: str) -> str | None:
    found = re.search(rf"<!-- {name}: (.*?) -->", notes)
    return found[1] if found else None


DATABASES = {"sqlite", "postgresql", "mysql", "mariadb", "mssql"}
NOTES = {"Model": {"features", "only", "extend"}, "Query": {"statements", "as", "held", "in"}, "Response": {"on"}}
CLEAR = {"as": r"(user \d+|system)( org (\d+|none))?", "held": r"\w+ \d+", "in": "action", "extend": r"\w+=\w+( \w+=\w+)*"}
"""How a note is written, for those that are not a list of databases."""


def _check_notes(notes: str, title: str | None, line: int) -> None:
    """`BadPage` for a note that would check nothing: above the wrong block, or naming no database Bast knows."""
    for name, value in re.findall(r"<!-- (\w+): (.*?) -->", notes):
        project = title is None or title in ("Output", "Error") or "." in title
        if name not in NOTES.get(title or "", set()) and not (project and name == "only"):
            raise BadPage(f"line {line}: a {name!r} note above {title!r}")
        if name in CLEAR and not re.fullmatch(CLEAR[name], value):
            raise BadPage(f"line {line}: the {name!r} note says {value!r}")
        named = {
            "only": value.split(),
            "statements": [other.split()[0] for other in value.split(";")[1:]],
            "on": value.split()[:1],
        }.get(name, [])
        for database in named:
            if database not in DATABASES:
                raise BadPage(f"line {line}: the {name!r} note names {database!r}, not one of {sorted(DATABASES)}")


def _table(text: str) -> list[dict[str, str]]:
    head, _, *rows = [[cell.strip().strip("`") for cell in row.strip().strip("|").split("|")] for row in text.splitlines()]
    return [dict(zip(head, row, strict=True)) for row in rows]


def parse(text: str) -> PageExamples:
    """The page's examples; `BadPage` when a block would not be tested."""
    page = PageExamples([], {}, [], {}, [])
    for missed in MISSED.finditer(text):
        raise BadPage(f"line {text.count(chr(10), 0, missed.start()) + 1}: not tested: {missed[0].strip()!r}")
    blocks = {found.start("model") for found in BLOCK.finditer(text) if found["model"]}
    for rows in re.finditer(r"^Rows in `(?=\w)", text, re.MULTILINE):
        if rows.end() not in blocks:
            raise BadPage(f"line {text.count(chr(10), 0, rows.start()) + 1}: not tested: rows that are not `Rows in `X`:` or `now:`")
    script = request = None
    command = False
    for found in BLOCK.finditer(text):
        line = text.count("\n", 0, found.start()) + 1 + (found["notes"] or "").count("\n")
        title, body = found["title"], found["body"]
        _check_notes(found["notes"] or "", title, line)
        last = page.examples[-1] if page.examples else None
        steps = len(page.steps)
        if found["model"]:
            rows = (found["model"], _table(found["table"]))
            if found["now"]:
                if last is None or not last.calls:
                    raise BadPage(f"line {line}: rows after a query, but no query")
                last.calls[-1].rows_now.append(rows)
            else:
                (page.rows if last is None else last.rows).append(rows)
        elif title == "Model":
            command = False
            features, only, extend = ((_note(found["notes"], name) or "").split() for name in ("features", "only", "extend"))
            page.examples.append(Example(body, line, features, only, extend))
        elif title in ("Output", "Error") and command:
            page.steps.append(("prints" if title == "Output" else "fails", "", body))
            command = _note(found["notes"], "only") is not None  # another block may say it for the other databases
        elif title in ("Error", "Query", "Response"):
            if last is None:
                raise BadPage(f"line {line}: {title} with no Model above it")
            if title == "Error":
                last.error = body.strip()
            elif title == "Query":
                if last.calls and last.calls[-1].response is None:
                    raise BadPage(f"line {last.calls[-1].line}: a Query with no Response")
                statements = _note(found["notes"], "statements")
                asker, held = _note(found["notes"], "as"), _note(found["notes"], "held")
                last.calls.append(Call(body, line, statements, asker, held, _note(found["notes"], "in") is not None))
            else:
                if not last.calls or last.calls[-1].response is not None:
                    raise BadPage(f"line {line}: a Response with no Query")
                last.calls[-1].response = body.strip()
                last.calls[-1].otherwise = _note(found["notes"], "on")
        elif title == "Output":
            if script is None:
                raise BadPage(f"line {line}: Output with no script above it")
            page.outputs[script] = body
            page.steps.append(("output", script, body))
        elif title == "Request":
            request = body
        elif title == "Answer":
            if request is None:
                raise BadPage(f"line {line}: Answer with no Request")
            page.requests.append((request, body))
            page.steps.append(("request", request, body))
            request = None
        elif title in ("Signature", "Django"):  # nothing of Bast to run
            continue
        elif title and (added := re.fullmatch(r"(.+\.py), (?:at the end of upgrade\(\)|above (# .+))", title)):
            command = False
            page.steps.append(("above" if added[2] else "append", f"{added[1]}\n{added[2] or ''}", body))
        elif title and re.search(r"\.(py|ini)$", title):
            command = False
            if "/..." not in title:
                page.files[title] = body
            page.steps.append(("file", title, body))
            if "asyncio.run(" in body:
                script = title
        elif found["lang"] == "sh":
            for line_ in body.splitlines():
                for kind, start in (("panther", "panther "), ("pytest", "python -m pytest"), ("python", "python ")):
                    if line_.startswith(start) and (kind != "panther" or line_.startswith("panther migration:")):
                        page.steps.append((kind, line_.removeprefix(start).strip(), ""))
                        command = True
                        break
        elif found["lang"] == "diff":
            changed = re.fullmatch(r"- (.+)\n\+ (.+)\n", body)
            if changed is None:
                raise BadPage(f"line {line}: a diff of more than one line")
            page.steps.append(("edit", changed[1], changed[2]))
        elif found["lang"] == "sql":
            page.steps.append(("sql", body.strip().rstrip(";"), ""))
        elif found["lang"] == "python":
            raise BadPage(f"line {line}: this python block is not tested (title {title!r})")
        only = (_note(found["notes"] or "", "only") or "").split()
        if only and title != "Model":
            page.only |= dict.fromkeys(range(steps, len(page.steps)), only)
    if page.examples and page.examples[-1].calls and page.examples[-1].calls[-1].response is None:
        raise BadPage(f"line {page.examples[-1].calls[-1].line}: a Query with no Response")
    return page


# --- the child process -------------------------------------------------------------------------


def _counted_on(statements: str, database: str) -> int:
    """`1; mysql 2; mariadb 2`: the count on `database`, or the first one."""
    usual, *others = statements.split(";")
    return int(dict(other.split() for other in others).get(database, usual))


class _Any:
    """`...` on the page: any string, or any id."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str | UUID)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "'...'"


_VALUES: dict[str, Any] = {"date": date, "datetime": datetime, "time": time, "Decimal": Decimal, "UUID": UUID}


def _cell(text: str) -> Any:
    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return date.fromisoformat(text)
    if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", text):
        return datetime.fromisoformat(text).replace(tzinfo=UTC)
    if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", text):
        return UUID(text)
    if re.fullmatch(r"\d+\.\d+", text):
        return Decimal(text)
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def _written(node: ast.AST) -> Any:
    """A Response block as a value: a record is `(class name, {field: value})`."""
    if isinstance(node, ast.List):
        return [_written(item) for item in node.elts]
    if isinstance(node, ast.Dict):
        return {ast.literal_eval(cast(ast.expr, key)): _written(value) for key, value in zip(node.keys, node.values, strict=True)}
    if isinstance(node, ast.Name) and node.id == "UTC":
        return UTC
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        named = {str(keyword.arg): _written(keyword.value) for keyword in node.keywords}
        if node.func.id in _VALUES:
            args = [_written(arg) for arg in node.args]
            return args[0] if isinstance(args[0], _Any) else _VALUES[node.func.id](*args, **named)
        return (node.func.id, named)
    value = ast.literal_eval(cast(ast.expr, node))
    return _Any() if value == "..." else value


async def _run(job: dict[str, Any]) -> list[str]:
    import bast
    from bast import Action, Actor, Bast, ConfigurationError, Model, OffsetPage, Page, Settings
    from bast._annotations import own_annotations
    from bast.actions import spec_for
    from bast.models import registry
    from bast.models.registry import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
    from bast.search.tables import create_search_tables, drop_search_tables
    from bast.testing.database import check_safe_to_empty, create_tables, drop_tables, wait_for_full_text
    from pydantic import SecretStr
    from sqlalchemy import event
    from sqlalchemy.exc import CompileError, ProgrammingError

    check_safe_to_empty(job["url"])  # first: the search tables are dropped before drop_tables makes its own check
    problems: list[str] = []
    database = job["url"].split(":")[0].split("+")[0]
    settings = Settings(
        database_lock_timeout=2 if any(call["held"] for example in job["examples"] for call in example["calls"]) else None,
        database_url=job["url"], app_env="test", app_key=SecretStr("docs-example-key-at-least-32-bytes"),
        cache_store="memory", realtime_broker="memory",
    )

    def fields(model: type[Model]) -> list[str]:
        if model.__module__.startswith("bast."):  # Bast's own: its key, its name, and what the example added
            return ["id", *(["name"] if "name" in model.__bast__.fields else []), *added.get(model.__name__, [])]
        relations = model.__bast__.relations
        kept = {name: str(relation.column) for name, relation in relations.items() if relation.column is not None}
        names: list[str] = [n for base in reversed(model.__mro__) for n in own_annotations(base) if issubclass(base, Model)]
        own: list[str] = [kept.get(n, n) for n in names if n in kept or (n not in relations and not n.startswith("_"))]
        generated = ("created_at", "updated_at", "is_deleted")
        return ["id", *dict.fromkeys(n for n in own if n != "id" and n not in generated)]

    def shown(value: Any) -> Any:
        if isinstance(value, Model):
            return (type(value).__name__, {name: getattr(value, name) for name in fields(type(value))})
        if isinstance(value, list):
            return [shown(item) for item in cast(list[Any], value)]
        if isinstance(value, Page | OffsetPage):
            page = cast(Any, value)
            return (type(page).__name__, {name: shown(getattr(page, name)) for name in page.__dataclass_fields__})
        return value

    allowed: set[str] = set()
    added: dict[str, list[str]] = {}
    """The fields the example adds to each of Bast's own models."""

    def system(org: int | None) -> Any:
        return bast.context(actor=bast.system("docs"), org=org)

    async def ask(query: dict[str, Any], names: dict[str, Any], home: int | None) -> Any:
        """The value of `query`, asked as its notes say."""
        asker, _, org = (query["asker"] or "system").partition(" org ")
        actor = Actor("user", asker.split()[1]) if asker != "system" else bast.system("docs")
        organization = home if not org else None if org == "none" else int(org)
        if not query["action"]:
            async with bast.context(actor=actor, org=organization) as ctx:
                return shown(await call(query["source"], names | {"ctx": ctx}))
        result: list[Any] = []

        async def handle(self: Any, ctx: bast.Context) -> None:
            result.append(shown(await call(query["source"], names | {"ctx": ctx})))

        kind = type(f"Example{query['line']}", (Action,), {"__module__": names["__name__"], "__doc__": "The query.", "policy": "public", "handle": handle})
        await bast.run_action(spec_for(kind), {}, actor=actor, organization_id=organization, via="internal")
        return result[0]

    async def allow(ctx: Any, record: Any = None) -> bool:
        return True

    def exposed() -> set[str]:
        """The policies an app registers for the operations the example's models serve: the page shows only the model."""
        models = [model.__bast__ for model in registry.models.values()]
        return {f"{model.plural}.{operation}" for model in models for operation in model.expose}

    async def clear(engine: Any) -> None:
        # Not `engine.begin()`: SQL Server drops and creates its full-text index outside a transaction.
        async with engine.connect() as connection:
            await drop_search_tables(connection)
            await connection.commit()
        await drop_tables(engine)

    async def call(source: str, names: dict[str, Any]) -> Any:
        """The value of the last line: what it assigns or evaluates to; after `await note.save()`, the note. A last
        `if` block's is that of its own last line, and `raise` has none."""
        tree = ast.parse(source)
        last = tree.body[-1]
        inner = last.body[-1] if isinstance(last, ast.If) else last
        if isinstance(last, ast.Assign) and isinstance(last.targets[0], ast.Name):
            name = last.targets[0].id
        elif isinstance(last, ast.Raise):
            name = "_value"
        elif isinstance(last, ast.If) and (saved := re.fullmatch(r"await (\w+)\.save\(\)", ast.unparse(inner))):
            name = saved[1]
        elif isinstance(last, ast.Expr):
            saved = re.fullmatch(r"await (\w+)\.save\(\)", ast.unparse(last))
            name = saved[1] if saved else "_value"
            if not saved:
                tree.body[-1] = ast.copy_location(ast.Assign([ast.Name("_value", ast.Store())], last.value), last)
                ast.fix_missing_locations(tree)
        else:
            raise ValueError("the last line of a Query must be a call or an assignment")
        coroutine = eval(compile(tree, "query", "exec", ast.PyCF_ALLOW_TOP_LEVEL_AWAIT), names)
        if coroutine is not None:
            await coroutine
        return names[name]

    for example in job["examples"]:
        names: dict[str, Any] = {"__name__": f"example_{example['line']}"}
        where = f"line {example['line']}"
        with _registry_snapshot():
            try:
                exec(example["model"], names)
                for operation in exposed():
                    if operation not in allowed:
                        bast.policy(operation)(allow)
                        allowed.add(operation)
                extend = {names[key]: names[value] for key, value in (pair.split("=") for pair in example["extend"])}
                added.clear()
                added.update({key.__name__: list(cast("dict[str, Any]", value.__annotations__)) for key, value in extend.items()})
                app = Bast(features=["database", *example["features"]], settings=settings, model_extensions=extend or None)
            except Exception as error:
                got = f"{type(error).__name__}: {error}"
                if got != example["error"]:
                    problems.append(f"{where}: declaring raised {got!r}\n  shown {example['error']!r}")
                continue
            if example["error"]:
                problems.append(f"{where}: declaring raised nothing, shown {example['error']!r}")
                continue
            assert app.database is not None
            engine = app.database.engine
            if example["only"] and database not in example["only"]:
                # The page says this model does not work here: Bast must refuse its table, or the page is wrong.
                try:
                    await clear(engine)
                    await create_tables(engine)
                    problems.append(f"{where}: works on {database}, shown only on {example['only']}")
                except (ConfigurationError, CompileError):
                    pass
                except ProgrammingError:
                    # MariaDB: Bast sends the index as it is, and the database refuses the SQL.
                    if database != "mariadb":
                        raise
                finally:
                    await clear(engine)
                    await engine.dispose()
                continue
            sent: list[str] = []

            def count(*args: Any, sent: list[str] = sent) -> None:
                sent.append(args[2])

            event.listen(engine.sync_engine, "before_cursor_execute", count)

            organized = "organizations" in example["features"]
            home = 1 if organized else None

            async def stored(model: Any, columns: list[str]) -> list[dict[str, Any]]:
                """Every row of `model`, of every organization, deleted ones too when the page shows `is_deleted`."""
                found: dict[int, dict[str, Any]] = {}
                for org in (1, 2) if organized else (None,):
                    async with system(org):
                        rows: list[Any] = await (model.with_deleted() if "is_deleted" in columns else model.query()).get()
                        found |= {row.id: {name: getattr(row, name) for name in columns} for row in rows}
                return [found[key] for key in sorted(found)]

            async def fill(example: dict[str, Any] = example, names: dict[str, Any] = names, engine: Any = engine) -> None:
                await clear(engine)
                await create_tables(engine)
                if "search" in example["features"]:
                    async with engine.connect() as connection:
                        await create_search_tables(connection, "english")
                        await connection.commit()
                if organized:
                    from bast.organizations.models import Organization

                    async with system(None):
                        for name in ("Acme", "Globex"):
                            await Organization(name=name, slug=name.lower()).save()
                if "auth" in example["features"]:  # rows of `User` need no import on the page
                    names.setdefault("User", importlib.import_module("bast.auth.models").User)
                for name, rows in example["rows"]:
                    model = names[name]
                    for row in rows:
                        values = {key: _cell(text) for key, text in row.items()}
                        want = values.pop("id")
                        org = home
                        if organized and not model.__bast__.global_model:
                            org = values.pop("organization_id", home)
                        if name == "User":
                            values = {"email": f"{values['name'].lower()}@example.com", "password_hash": "-"} | values
                        async with system(org):
                            record = model(**values)
                            await record.save()
                        assert record.id == want, f"{name} {record.id} is shown as {want}"
                if "search" in example["features"]:  # SQL Server fills its search index after the commit
                    async with bast.context(actor=bast.system("docs"), org=None) as ctx:
                        await wait_for_full_text(ctx.session)

            try:
                await fill()
                dirty = False
                for query in example["calls"]:
                    at = f"line {query['line']}"
                    if dirty:
                        await fill()
                    dirty = bool(re.search(r"\.(save|delete|update|restore|soft_delete|force_delete)\(|^\s*\w+\.\w+ [-+*]?= ", query["source"], re.MULTILINE))
                    sent.clear()
                    scope = dict(names)
                    try:
                        if query["held"]:
                            name, _, key = query["held"].partition(" ")
                            async with system(home):
                                assert await names[name].where(id=int(key)).for_update().first(), f"no {query['held']}"
                                sent.clear()
                                got = await ask(query, scope, home)
                        else:
                            got = await ask(query, scope, home)
                    except Exception as error:
                        got = f"{type(error).__name__}: {error}"
                    counted = len([s for s in sent if not s.lstrip().upper().startswith(("PRAGMA", "BEGIN"))])
                    try:
                        want = _written(ast.parse(query["response"], mode="eval").body)
                    except (SyntaxError, ValueError):
                        want = query["response"]
                    if (query["otherwise"] or "").split(" ")[0] == database:
                        # The class, and a part of the text: the rest is the driver's.
                        kind, _, part = query["otherwise"].partition(" ")[2].partition(": ")
                        same = isinstance(got, str) and got.split(":")[0] == kind and part in got
                        want = got if same else query["otherwise"].partition(" ")[2]
                    if isinstance(want, str) and want.endswith("...") and isinstance(got, str) and got.startswith(want[:-3]):
                        want = got
                    if _exact(got) != _exact(want):
                        problems.append(f"{at}: got {got!r}\n  shown {want!r}")
                    if query["statements"] is not None and counted != _counted_on(query["statements"], database):
                        problems.append(f"{at}: {counted} statements, shown {_counted_on(query['statements'], database)}")
                    for name, rows in query["rows_now"]:
                        found = await stored(names[name], list(rows[0]) if rows else ["id"])
                        shown_rows = [{k: _cell(v) for k, v in row.items()} for row in rows]
                        if _exact(found) != _exact(shown_rows):
                            problems.append(f"{at}: {name} now holds {found!r}\n  shown {shown_rows!r}")
                for name, rows in example["rows"]:
                    missing = set(fields(names[name])) - set(rows[0])
                    if missing:
                        problems.append(f"{where}: the {name} rows leave out {sorted(missing)}")
            except Exception as error:
                problems.append(f"{where}: {type(error).__name__}: {error}")
            finally:
                await clear(engine)
                await engine.dispose()
    return problems


def _exact(value: Any) -> Any:
    """`value`, where `True` is not `1` and `False` is not `0`, which Python calls equal."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, dict):
        return {key: _exact(item) for key, item in cast("dict[Any, Any]", value).items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[Any]", value)
        return type(items)(_exact(item) for item in items)
    return value


def job(examples: list[Example], url: str) -> str:
    """What the child process reads on stdin."""
    return json.dumps({"url": url, "examples": [asdict(example) for example in examples]})


if __name__ == "__main__":
    # The module's own directory is on sys.path when it runs as a program; nothing here is imported from it.
    sys.path = [entry for entry in sys.path if Path(entry or ".").resolve() != Path(__file__).parent]
    print(json.dumps(asyncio.run(_run(json.load(sys.stdin)))))
