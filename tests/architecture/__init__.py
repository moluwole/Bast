"""Bast's architecture rules: how its code is allowed to be structured.

DO NOT EDIT THESE RULES TO MAKE A CHANGE PASS.

A failure here means a change crosses a boundary Bast is built on (design 0001's anti-goals: users never
write SQLAlchemy, Strawberry or Starlette code, and no door can bypass the policy check). Change the code
so it keeps to the boundary. If the boundary itself should move, that is a design decision: make it in a
pull request of its own that says why, and have the code owner of this folder approve it (CODEOWNERS).
Removing a named exception that the code no longer needs is always welcome (the rule says when).

The rules:

- `test_engines.py`: each hidden engine (SQLAlchemy, Strawberry with graphql-core and cross-web,
  Starlette, Alembic, Granian) is imported only by the modules named for it; Bast's example apps and test
  apps, written the way users write Bast, import none of them.
- `test_public_api.py`: `bast/__init__.py` imports no engine, and no name in `bast.__all__` is, or is
  built on, an engine class.
- `test_doors.py`: every door (REST, GraphQL, MCP tools, WebSocket, pages) runs actions through
  `bast.doors.run_served` and never calls `run_action` around it; no door, nor the subscription push
  side, reaches SQLAlchemy, the database layer or model persistence except the named, explained
  exceptions; only the named modules import the data layer at all (so a helper cannot carry it into a
  door); and no Bast module is imported by a name string, which would hide it from every rule.
- `test_layers.py`: which internal modules may import which (the kernel, the app, the database layer).
- `test_cycles.py`: no import-time cycle between Bast's top-level modules.
- `test_public_ids.py`: with public ids, one resolver module (`bast.models.ids`) reads every id a client sends
  and one output builder (`bast.models.schema`) writes every record it gets: no door, push-side or
  caller-resolving module parses an id, looks a record up or builds an output or a cursor itself (named
  exceptions only), and every door and push-side module is walked over an app with public ids, which must name
  records by them and answer no primary key (a new door fails until it has a walk).
- `test_oauth.py`: OAuth is not loaded with its feature off, only the named modules import it (no door but MCP reads
  an OAuth token), and its engine imports are the named ones.
- `test_checkers.py`: the checkers find planted violations, so no rule passes vacuously.

How imports are counted (see `_imports.py`): the engine rules count every import, inside functions and
under `if TYPE_CHECKING:` too. The layer rules count imports that run (module level and inside
functions), not type-only ones. The cycle rule and "the kernel loads no feature" count module-level
imports only, because only those run when a module is loaded: Bast defers imports into functions on
purpose, so `import bast` stays cheap and optional extras stay optional.

The engine rules use ArchUnitPython, which names third-party imports exactly. The internal rules use
`_imports.py`, because ArchUnitPython resolves `from bast import policies` to `bast/__init__.py` (not
`bast/policies.py`) and cannot tell an import inside a function from one at module level.

`test_engines.py` also fails on an `# archunit: ignore` comment anywhere in Bast's code, which would make
ArchUnitPython skip an import.

Limits: a new door must be added to `test_doors.py` by hand (its Starlette import fails
`test_engines.py` until the module is named, which is the prompt). These rules see imports, not calls: a
door reaching the model layer through an attribute (`models.persistence`) or an object it was handed is
the behaviour tests' to catch, and so is a name re-exported to a door by a module that may import the
data layer (`from bast.audit import write_session`). A named exception allows its name anywhere in that
module. Dynamic imports are found through `importlib` aliases bound by an import statement (not one
rebound by assignment, `load = import_module`), in Bast and the user-style apps. Doors and the push side
may not import `importlib`, `builtins`, `sys` or `os`, nor name `exec`, `eval`, `compile`, `__import__`
or `__builtins__`; a module elsewhere reaching a loader through `getattr`, an assignment or
`sys.modules` is not seen. The CI job `architecture` runs this folder on its own, so no other conftest
can drop it. `test_engines.py` fails if a `.archignore` exists or ArchUnitPython skips a file.
`bast.storage.routes` is not a door in this sense: it serves signed links outside the pipeline by
design, and the link's signature is the authority (see its docstring).
"""
