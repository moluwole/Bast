# Writing the docs

This is the maintenance guide for this site. Read it before you add a page, change a feature's
documentation, document a deprecation or break something on purpose. The short rule is in
[Contributing](contributing.md): **a change to public behaviour comes with a change to `docs/`.**

## How the site is organised

The pages are Markdown files in `docs/`, listed in the `nav` of `mkdocs.yml` and built by
[Zensical](https://zensical.org), which reads that file. The site is organised by the
[Diátaxis](https://diataxis.fr) idea: each page does one of four jobs, and mixing them makes a page
bad at all of them.

| Job | Reader's question | Where it lives |
|---|---|---|
| **Tutorial** | "Teach me, step by step." | Get started, and the [tutorial](../tutorial/index.md) that grows the notes app |
| **How-to** | "How do I do this task?" | [How-to guides](../how-to/index.md), and the CLI's everyday workflows |
| **Reference** | "What exactly is the name, the default, the signature?" | [API reference](../reference/index.md), the [CLI commands](../cli/commands.md), settings |
| **Explanation** | "Why does it work this way?" | [Architecture](../architecture/index.md), [Concepts](../concepts.md), the feature pages' background |

The top-level sections of the nav:

| Section | Holds |
|---|---|
| Get started | What Bast is, installation, the quickstart, concepts. |
| Tutorial | One growing app, in order. Each page starts where the last stopped. |
| Models and data | The ORM guide: models, fields, queries and relations, in reading order, and two reference pages. Its examples have [a shape of their own](#examples-in-the-orm-guide). |
| Features | One page per feature (`database`, `auth`, `organizations`, `audit`, events, `jobs`, scheduling, `mail`, `storage`). What it does, how to turn it on, its settings and limits. |
| Panther CLI | Every command, and the CLI's errors. |
| How-to guides | Single tasks. |
| Testing | How to test an app. |
| Deployment | Production. |
| Architecture | How Bast is built, and the known limitations. |
| API reference | Generated from the source. |
| Project | This section: FAQ, troubleshooting, what is not built, releases, contributing, security. |

When you are unsure where something goes, ask what the reader is doing. Someone running a task needs
a how-to. Someone looking up a name needs reference. Put the *why* in an explanation page and link to it.

## Run the site locally

Install the docs extra, then serve the site. It rebuilds when you save a file.

```sh
uv sync --extra docs
uv run zensical serve      # http://localhost:8000
```

Before you push, build it the way CI does. The strict build fails on any warning, such as a link to
a page or an anchor that does not exist:

```sh
uv run zensical build --strict
```

CI runs that command (the `checks` job in `.github/workflows/ci.yml`), and Read the Docs builds the
published site with it (`.readthedocs.yaml`).

## Add a page

1. Create the Markdown file under `docs/`, in the folder for its section. Start with one H1, the page
   title.
2. Add it to `nav` in `mkdocs.yml`, in the right place. The nav is the table of contents; a page that
   is not in it is not reachable from the site.
3. Link to it from at least one other page, such as the section index.
4. Run `uv run zensical build --strict`.
5. If you moved or renamed a page, add a line under `redirect_maps` in the `redirects` plugin of
   `mkdocs.yml` (the old path on the left, the new on the right) so old links still work.

A stub is enough to start:

```markdown
# Send a notification

This page is being written.
```

Do not merge a stub. Write the page, or leave it out of `nav`.

### Page anatomy

Use the shape for the page's job.

=== "Tutorial"

    1. The goal, in one or two sentences.
    2. The start state: what the reader must already have.
    3. Steps. Full code with the file name, and the command to run.
    4. The expected output after each step that has one.
    5. "The app so far": what now exists.
    6. A link to the next page.

    A tutorial must run as written. Copy the steps into a clean project and run them.

=== "How-to"

    1. A task title: "Connect PostgreSQL", not "PostgreSQL".
    2. Prerequisites.
    3. Numbered steps.
    4. How to verify it worked.
    5. Troubleshooting for the failures people hit.
    6. Related links.

    At most one paragraph of theory.

=== "Reference"

    Tables of exact names, defaults, types and meanings. No narrative. Use the API reference for
    signatures, and link to it rather than repeating them.

=== "Explanation"

    What it is and why, with a diagram where a picture helps, the trade-offs and links to the
    source as full GitHub URLs.

Every feature or how-to page ends with "Related" or "Next" links.

### Style

- Plain, short, active English. Explain a term the first time you use it. Say why, not only how.
- Direct and concrete. No marketing, no filler, no "simply", "just" or "easily", no emoji.
- Sentence-case headings, short. One H1 per page.
- Use the site's words: **action**, **door** (REST, GraphQL, MCP, WebSocket, internal, jobs), **pipeline**,
  **policy**, **scope**, **actor**, **context**, **feature** (not "module" or "plugin"),
  **organization**, **disk**, **mailer** and **transport**, **job**, **worker** and **scheduler**.
- Name GraphQL fields in camelCase.
- Never invent an import, class, setting, command, route or output. Run it, or read the source.
  Where Bast does not do something, say so plainly and say what to use instead. Planned
  features are listed only on [Not in Bast yet](not-yet.md).
- Mark internal APIs as internal, and best-effort databases (Oracle, CockroachDB, other SQLAlchemy
  async dialects) as best-effort.
- Placeholders for secrets, never real ones: `change-me-to-at-least-32-random-bytes`.

### Code blocks

Always give a language (`python`, `sh`, `text`, `http`, `graphql`, `json`, `toml`, `dockerfile`,
`yaml`). Put the file path in a title or as a first-line comment, and include imports:

````markdown
```python title="actions/pin_note.py"
from bast import Action, Context
```
````

Available Markdown includes admonitions (`!!! note`, `tip`, `warning`, `danger`, `info`, and
collapsible `???`), content tabs (`=== "REST"` and `=== "GraphQL"`, or per-OS), code annotations
(`# (1)!` and a numbered list after the block), mermaid diagrams (a fenced block with the language
`mermaid`), definition lists, footnotes and key caps (`++ctrl+c++`). Use REST and GraphQL tabs where
showing both doors helps. Draw a diagram only where it explains something, and make every box and
arrow match the code.

### Examples in the ORM guide

An example in `docs/orm/` shows the model, the rows in its table, the query and the response, each in plain sight. The
titles are what the test reads: `tests/docs/orm_examples.py` says how to write each one, and
`tests/docs/test_orm_guide.py` runs them and compares every value.

- Declare the model again in each section, with only the fields it needs, so a section can be read on its own.
- Write the query as the bare call, with no `async with` and no `print`.
- A new field option, `Meta` option, lookup or query method needs an entry in `docs/orm/reference-fields.md` or
  `docs/orm/reference-queries.md`. `tests/docs/test_orm_reference.py` fails until it has one.

### Include real code, not copies

A copy drifts. Include code from `examples/` so it cannot. The snippets extension (base path: the
repository root) includes a whole file, or a marked section of one.

In the example file, wrap the part you want in section markers:

```python
# examples/shop/config/schedule.py
# --8<-- [start:schedule-entry]
schedule = [
    Schedule("pending-orders", CountPendingOrders, hourly(), per_organization=True),
]
# --8<-- [end:schedule-entry]
```

In the page, include the section by file path and name. Put the line on its own, inside a code fence
with the right language:

````markdown
```python
;--8<-- "examples/shop/config/schedule.py:schedule-entry"
```
````

In your page, write the line without the leading semicolon. It is there only so that this page shows
the line instead of running it: the snippets extension includes any line that is only `--8<--` and a
quoted path, even inside a code fence, and a leading `;` turns that off.

Leave the markers in place when you edit the example, and keep the names unique within the file. A path
that does not exist fails the build, which is the check you want. The notes app of the tutorial lives in
`examples/notes`, and the reference shop in `examples/shop`.

### Links

- Between pages: relative `.md` links, with an anchor if you need one: `../features/jobs.md#retries`.
- To anything outside `docs/` (`examples/`, `bench/`, `README.md`, `UPGRADE.md`): a full GitHub URL,
  such as `https://github.com/moluwole/Bast/blob/main/src/bast/pipeline.py`. A relative `../` link
  that leaves `docs/` works on GitHub but not on the site, and a test refuses it.
- To the API reference for exact signatures: `../reference/jobs.md`.

## The checks that guard the docs

These run in the normal test suite (`uv run pytest`) and in CI. Run the fast ones as you write:

```sh
uv run pytest tests/docs tests/test_docs_database.py -q
```

| Check | What it guards |
|---|---|
| `uv run zensical build --strict` | The site builds with no warnings: no broken page links or anchors, no missing snippet file, no unknown nav entry. |
| `tests/docs/test_site_links.py` | No relative link leaves `docs/`. Use a GitHub URL. |
| `tests/docs/test_public_docstrings.py` | Every name that `bast` and its feature packages export in `__all__`, and each public method of those classes, has a docstring, so the API reference is not blank. |
| `tests/docs/test_cli_docs.py` | `docs/cli/commands.md` has a ``## `name` `` section for every command on `panther`, and each section mentions every option of its command. |
| `tests/docs/test_home_example.py` | The example on the home page runs as printed, through both doors. |
| `tests/test_docs_database.py` | `docs/features/database.md` names every database URL scheme and driver extra Bast supports, and every database setting. |
| `tests/e2e/` | The reference shop (`test_shop.py`) and the notes app of the tutorial (`test_notes.py`) work end to end through both doors, and the quickstart's copy of the shop imports. |

If you change something a check reads, such as adding a `panther` command or a driver, the check
fails until the page is updated. That is its purpose.

### Python examples run as tests

`uv run pytest docs -n auto -rs` runs the complete `python` blocks of every page, and CI runs it too.
It needs `uv sync --extra dev`, because the examples import every feature.
Each page gets a fresh Python, in an empty temporary folder, with none of your settings
(`DATABASE_URL`, `APP_KEY`, tokens and keys are not passed on). Its blocks run in order and share their names,
as if you typed them into one session; top-level `await` works.

- A block that uses a name it never defines (`Note`, `ctx`), imports a module of a project
  (`from models import Note`), uses a relative import or is a `--8<--` include is a fragment. It is
  skipped, and `-rs` prints why (`uses Note`). A forgotten import is the exception: a block that
  only uses `bast.Model` or `datetime.date` (`bast` or a standard-library module, followed by
  something the module has) without importing it runs and fails. A name used any other way, such as
  `print(token)` or `email.verified`, is the project's own name and makes the block a fragment.
- A block with a title (`python title="actions/pin_note.py"`) is a file of a project and is not run.
- A complete block that cannot run on its own, because it needs a project's packages, a running
  server or a real service, takes a marker on the line just before its fence, at the fence's
  indentation: `<!-- skip: next "needs the notes app running" -->`. The reason is optional, and
  `-rs` prints it. Do not use the marker to hide an example that is wrong: fix the example.

A complete block that fails is a failure of the check, with the traceback pointing at the page and
line. The usual cause is an API that changed. A block that forgets to import one of its own names
(`from bast import Model`) is not a failure: it looks like a fragment and is skipped. After you
change an example, glance at the `-rs` list to check that it still runs.

On a pull request, CI also lists the feature pages whose code the pull request changed without
changing the page. It is a reminder, and never fails the build.

## Keep the API reference current

The [API reference](../reference/index.md) is generated from the source by mkdocstrings. A reference page
lists what to show with a `:::` entry:

```markdown
::: bast.jobs.Job
```

To document a new public class or function:

1. Export it from the package's `__all__` (for example `bast/jobs/__init__.py`).
2. Give it a docstring. The class needs its own, and each public method needs one (a method may inherit
   one). `tests/docs/test_public_docstrings.py` fails otherwise. An action's `handle` is covered by the
   action's class docstring, which is also its description in the API.
3. Add a `:::` entry for it to the matching page in `docs/reference/`.
4. Build the site and read the rendered page.

Write the docstring for the reader of the reference: what it is, what its arguments mean, what it
raises. A one-line summary, then detail.

## Document a change

### A new feature

- Create or extend the feature's page in `docs/features/`: what it does, how to turn it on in
  `config/app.py`, the settings it reads (and their defaults), what it does not do.
- Add the settings to the settings reference, and to the `.env` template if it needs one.
- If it adds a `panther` command, add its section to `docs/cli/commands.md`. The test will make you.
- If it is a task people will do, add a how-to.
- Add it to the production checklist if it changes how you deploy.
- If the feature was listed as planned, remove it from [Not in Bast yet](not-yet.md).
- Add tests, and run the examples you show.

### A change in behaviour

Find every page that describes the old behaviour (search the docs for the setting, class or
message), and change them all in the same pull request. Update the error messages the
troubleshooting pages quote, if they changed. If the change is not backwards compatible, it is a
breaking change: see below.

### A deprecation

1. Put a warning on the feature's page where the thing is documented:

   ```markdown
   !!! warning "Deprecated in 2.3"
       `old_name` is deprecated. Use `new_name`. `old_name` will be removed in 3.0.
   ```

2. Say what replaces it, and show the replacement.
3. Keep the deprecated behaviour working until the next major version: semantic versioning allows
   only a new major version to remove public API. The CLI is the model: `bast` still works, and prints a
   rename notice, while `panther` replaces it.
4. Add it under `Unreleased` in `CHANGELOG.md` (the GitHub release notes are written from it), and to the upgrade guide if it needs action.

### A breaking change

Only a major version may break public API (see [Upgrading](upgrading.md)). When you do:

1. Add a section to `UPGRADE.md` named "Upgrading to X from Y", with a "Likelihood of impact" line
   (high, medium or low), then each change and what to do about it. The site's
   [upgrade page](upgrading.md) mirrors that file, so update both.
2. Update every page that showed the old way.
3. Say it first in the pull request description (the template has a place for it).
4. Put it first under `Unreleased` in `CHANGELOG.md`, so it leads the release notes.

### A new, moved or removed page

Add it to `nav`, fix every link to it (the strict build finds the broken ones), and add a redirect for a
page that moved or went.

## Before you open the pull request

- [ ] I changed the docs for every change in public behaviour, in this pull request.
- [ ] Every command, import and output I show is real: I ran it, or I read it in the source.
- [ ] Code blocks have a language and a file name, and imports are included.
- [ ] Code comes from `examples/` through a snippet where it can.
- [ ] Links between pages are relative `.md` links; links outside `docs/` are full GitHub URLs.
- [ ] A new page is in `nav` and linked from another page, and ends with Related or Next links.
- [ ] New public names are in `__all__`, have docstrings and have a `:::` entry.
- [ ] `uv run pytest tests/docs tests/test_docs_database.py -q` passes.
- [ ] `uv run pytest docs -n auto -rs` passes.
- [ ] `uv run zensical build --strict` passes.
- [ ] A breaking change is in `UPGRADE.md` and the pull request description.

## Related

- [Contributing](contributing.md)
- [`CONTRIBUTING.md` on GitHub](https://github.com/moluwole/Bast/blob/main/CONTRIBUTING.md)
- [API reference](../reference/index.md)
