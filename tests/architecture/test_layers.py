"""Which internal modules may import which.

The kernel is what every app loads: actions, the pipeline, policies, context, hooks, errors, events and
settings, with the pieces of uploads the pipeline resolves inputs with. It must not depend on a door or
on the app, and it loads no feature package when it is imported (features are reached inside functions,
so `import bast` stays cheap and an app without an extra still starts). The database layer sits under
the model layer and the features. Mail, storage and jobs work without the database extra.

Imports that run count (module level and inside functions); type-only ones do not, except where a rule
says module level. See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from tests.architecture._bast import bast_imports, describe, is_under
from tests.architecture._imports import ImportEdge

KERNEL = frozenset(
    {
        "bast",
        "bast._action_chain",
        "bast._address",
        "bast._client",
        "bast._context",
        "bast._dialects",
        "bast._lazy",
        "bast._naming",
        "bast._net",
        "bast._redaction",
        "bast._request_id",
        "bast.actions",
        "bast.actors",
        "bast.config",
        "bast.errors",
        "bast.events",
        "bast.hooks",
        "bast.pipeline",
        "bast.policies",
        "bast.serialization",
        "bast.settings",
        "bast.subscriptions",
        "bast.uploads.references",
        "bast.uploads.resolve",
        "bast.uploads.upload",
    }
)

# Where calls come in, and what assembles them: the kernel never depends on these.
DOOR_SIDE = (
    "bast.app",
    "bast.cli",
    "bast.doors",
    "bast.rest",
    "bast.graphql",
    "bast._graphql_shape",
    "bast._graphql_subscriptions",
    "bast.mcp",
    "bast.realtime",
    "bast.views",
    "bast.middleware",
    "bast.body_limit",
    "bast.cors",
    "bast.csrf",
    "bast.storage.routes",
    "bast.auth.request",
    "bast.organizations.request",
)

# (kernel module, module, name): the only name that kernel module may take from that module at module
# level though it is not kernel, and why. Each is a candidate to move into the kernel.
LOADING_EXCEPTIONS = {
    ("bast.uploads.resolve", "bast.uploads.multipart", "media_type"): (
        "a one-line content-type helper that lives with the multipart parser; importing it loads the "
        "parser and bast.body_limit (Starlette), which are installed with every app"
    ),
}


def _internal(edge: ImportEdge) -> bool:
    return is_under(edge.target, "bast")


def _running() -> list[ImportEdge]:
    return [e for e in bast_imports() if _internal(e) and e.kind != "type_checking"]


def test_every_kernel_module_exists() -> None:
    modules = {e.source for e in bast_imports()}
    assert sorted(KERNEL - modules) == []


def test_only_the_cli_and_the_testing_helpers_import_the_app() -> None:
    importing = [
        describe(e)
        for e in _running()
        if is_under(e.target, "bast.app") and not is_under(e.source, "bast.app", "bast.cli", "bast.testing")
    ]
    assert importing == []


def test_nothing_imports_the_cli() -> None:
    assert [describe(e) for e in _running() if is_under(e.target, "bast.cli") and e.source != "bast.cli"] == []


def test_the_kernel_never_imports_the_door_side() -> None:
    assert [describe(e) for e in _running() if e.source in KERNEL and is_under(e.target, *DOOR_SIDE)] == []


def test_the_kernel_loads_no_feature_when_imported() -> None:
    loading = [
        describe(e)
        for e in bast_imports()
        if e.source in KERNEL
        and e.kind == "module"
        and _internal(e)
        and e.target not in KERNEL
        and not (e.names and all((e.source, e.target, n) in LOADING_EXCEPTIONS for n in e.names))
    ]
    assert loading == []


def test_every_loading_exception_is_still_needed() -> None:
    taken = {(e.source, e.target, n) for e in bast_imports() if e.kind == "module" for n in e.names}
    stale = sorted(set(LOADING_EXCEPTIONS) - taken)
    assert stale == [], f"the code no longer needs these exceptions: remove them from LOADING_EXCEPTIONS: {stale}"


def test_the_database_layer_imports_only_the_kernel() -> None:
    importing = [
        describe(e)
        for e in _running()
        if is_under(e.source, "bast.database")
        and not is_under(e.target, "bast.database")
        and e.target not in KERNEL
    ]
    assert importing == []


def test_mail_storage_and_jobs_work_without_the_database() -> None:
    importing = [
        describe(e)
        for e in bast_imports()  # every import: these packages must not reach the extra at all
        if _internal(e)
        and is_under(e.source, "bast.mail", "bast.storage", "bast.jobs")
        and is_under(e.target, "bast.database", "bast.models")
    ]
    assert importing == []
