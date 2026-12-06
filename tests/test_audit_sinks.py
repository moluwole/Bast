"""Name-pattern audit redaction as a kernel helper (`bast._redaction`), shared by every audit sink."""

import ast
import dataclasses
import sys
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Action, Bast, Context, Model, Settings, field, policy, run_action
from bast._context import Actor, context, system
from bast._redaction import audit_inputs, redact_names
from bast.actions import spec_for
from bast.audit import REDACTED, redact
from bast.auth import User, hash_password
from bast.crud import generate_crud
from bast.database import engine as bast_db
from bast.errors import PolicyDenied
from bast.hooks import AuditRecord, get_hooks, install
from bast.models import registry as models_registry

APP_MODULE = "tests.apps.vaultshop"


@pytest.fixture
def vault() -> Any:
    """A model with a hidden field named like nothing sensitive."""

    class SinkVault(Model):
        label: str
        pin_code: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create", "update"]

    try:
        yield SinkVault
    finally:
        models_registry.unregister("SinkVault")


def test_redact_names_redacts_every_pattern_at_any_depth() -> None:
    inputs = {
        "Password": "p",
        "x": {"api-key": "k", "list": [{"Session_id": "s"}, ("t", {"private_key": "z"})]},
        "note": "n",
    }
    assert redact_names(inputs) == {
        "Password": REDACTED,
        "x": {"api-key": REDACTED, "list": [{"Session_id": REDACTED}, ["t", {"private_key": REDACTED}]]},
        "note": "n",
    }


def test_redact_names_leaves_the_caller_inputs_alone() -> None:
    inputs = {"token": "t", "x": {"password": "p", "l": [{"secret": "s"}]}}
    redact_names(inputs)
    assert inputs == {"token": "t", "x": {"password": "p", "l": [{"secret": "s"}]}}


def test_redact_names_handles_cycles_and_non_string_keys() -> None:
    d: dict[Any, Any] = {1: "a"}
    d["self"] = d
    assert redact_names(d) == {1: "a", "self": "[circular]"}


def test_audit_inputs_applies_hidden_and_names(vault: Any) -> None:
    spec = {s.name: s for s in generate_crud(vault)}["create_sink_vault"]
    out = audit_inputs({"pin_code": "1", "token": "t", "label": "l"}, spec)
    assert out == {"pin_code": REDACTED, "token": REDACTED, "label": "l"}
    assert audit_inputs({"token": "t"}) == {"token": REDACTED}


def test_audit_redact_is_unchanged() -> None:
    out = redact({"password": "p", "amount": Decimal("1.5"), "Cookie": "c", "ok": 1})
    assert out == {"password": REDACTED, "amount": "1.5", "Cookie": REDACTED, "ok": 1}


# --- every audit sink sees the pattern-redacted entry ------------------------------------------------

SRC = Path(__file__).resolve().parent.parent / "src" / "bast"


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def test_every_audit_record_builder_redacts() -> None:
    found = 0
    unredacted: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        where = str(path.relative_to(SRC.parent.parent))
        builders = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n.func) == "AuditRecord"]
        if not builders:
            continue
        # `audit_inputs` must be the kernel helper itself: bound exactly once in the module, by an unaliased
        # module-level `from bast._redaction import audit_inputs`; any other binding of the name shadows it.
        kernel_import = [
            n
            for n in tree.body
            if isinstance(n, ast.ImportFrom)
            and n.module == "bast._redaction"
            and n.level == 0
            and any(a.name == "audit_inputs" and a.asname is None for a in n.names)
        ]
        bindings = 0
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and n.id == "audit_inputs" and isinstance(n.ctx, ast.Store | ast.Del):
                bindings += 1
            elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and n.name == "audit_inputs":
                bindings += 1
            elif isinstance(n, ast.arg) and n.arg == "audit_inputs":
                bindings += 1
            elif isinstance(n, ast.Import | ast.ImportFrom):
                bindings += sum(1 for a in n.names if (a.asname or a.name.split(".")[0]) == "audit_inputs")
        if len(kernel_import) != 1 or bindings != 1:
            unredacted.append(f"{where}: audit_inputs is not bound once, by a module-level import from bast._redaction")
        for node in builders:
            found += 1
            inputs = next((kw.value for kw in node.keywords if kw.arg == "inputs"), None)
            if not (
                isinstance(inputs, ast.Call) and isinstance(inputs.func, ast.Name) and inputs.func.id == "audit_inputs"
            ):
                unredacted.append(f"{where}:{node.lineno}")
    assert found >= 5, f"only {found} AuditRecord builders found: the guard is not looking in the right place"
    assert not unredacted, f"AuditRecord inputs must be built with audit_inputs(): {unredacted}"


class Recorder:
    def __init__(self) -> None:
        self.got: list[AuditRecord] = []

    async def record(self, entry: AuditRecord) -> None:
        self.got.append(entry)


@pytest.fixture
def recorder() -> Iterator[Recorder]:
    sink = Recorder()
    previous = get_hooks()
    install(dataclasses.replace(previous, audit=sink))
    try:
        yield sink
    finally:
        install(previous)


async def test_custom_sink_gets_pattern_redacted_inputs(recorder: Recorder) -> None:
    class KeepSecrets(Action):
        """Take secret-named inputs."""

        policy = "sinks.keep"

        async def handle(self, ctx: Context, api_token: str, nested: dict[str, Any], note: str) -> None:
            return None

    policy("sinks.keep")(lambda actor, record: True)
    inputs = {"api_token": "LEAK", "nested": {"password": "LEAK"}, "note": "n"}
    await run_action(spec_for(KeepSecrets), inputs, actor=Actor(type="user", id="1"), organization_id=None, via="internal")
    [entry] = recorder.got
    assert entry.outcome == "succeeded"
    assert "LEAK" not in repr(entry.inputs)
    assert entry.inputs == {"api_token": REDACTED, "nested": {"password": REDACTED}, "note": "n"}
    assert inputs == {"api_token": "LEAK", "nested": {"password": "LEAK"}, "note": "n"}  # the caller's dict is not touched


async def test_denied_action_entry_is_redacted(recorder: Recorder) -> None:
    class RefusedSinkAction(Action):
        """Refused by its policy."""

        policy = "sinks.refused"

        async def handle(self, ctx: Context, api_token: str, note: str) -> None:
            raise AssertionError("must not run")

    policy("sinks.refused")(lambda actor, record: False)
    with pytest.raises(PolicyDenied):
        await run_action(
            spec_for(RefusedSinkAction),
            {"api_token": "LEAK", "note": "n"},
            actor=Actor(type="user", id="1"),
            organization_id=None,
            via="internal",
        )
    [entry] = recorder.got
    assert entry.outcome == "denied"
    assert entry.inputs == {"api_token": REDACTED, "note": "n"}


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    built = Bast(
        modules=[APP_MODULE],
        features=("database", "auth", "audit", "jobs"),
        settings=Settings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/sinks.db",
            app_key=SecretStr("sink-tests-secret-key-at-least-32-bytes-long"),
            queue_driver="memory",
        ),
    )
    try:
        async with built.database.engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.create_all)
        yield built
    finally:
        from bast.jobs.runtime import runtime

        await runtime().close()
        await built.database.engine.dispose()
        bast_db.reset()


async def test_custom_sink_gets_redacted_inputs_from_a_job_run(app: Bast, recorder: Recorder) -> None:
    from bast.jobs import run_pending

    async with context(actor=system("test"), org=None):
        user = User(email="job@sinks.io", password_hash=hash_password("correct horse battery"), name="Job")
        await user.save()
    shop = sys.modules[APP_MODULE]
    await shop.RotateKey.dispatch(actor=Actor(type="user", id=str(user.id)), api_token="LEAK", note="n")
    assert await run_pending() == 1

    [entry] = [e for e in recorder.got if e.via == "job"]
    assert (entry.action, entry.outcome) == ("rotate_key", "succeeded")
    assert entry.inputs == {"api_token": REDACTED, "note": "n"}


# --- the database sink cleans to JSON but does not redact a second time ------------------------------


class NameSpy:
    """Stands in for `SENSITIVE_NAME` and records every `.search` call."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def search(self, text: str) -> None:
        self.calls.append(text)
        return None


async def _stored(action: str) -> list[Any]:
    from bast.audit import AuditEntry

    async with context(actor=system("test"), org=None):
        return await AuditEntry.where(action=action).get()


async def test_database_sink_does_not_redact_again(database: bast_db.Database, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.audit as audit_module

    spy = NameSpy()
    monkeypatch.setattr(audit_module, "SENSITIVE_NAME", spy)
    entry = AuditRecord(
        actor=Actor(type="user", id="1"),
        organization_id=None,
        action="sinks.twice",
        via="internal",
        record_id=None,
        inputs={"password": REDACTED, "amount": Decimal("1.5")},
        outcome="succeeded",
    )
    await audit_module.DatabaseAuditSink().record(entry)
    assert spy.calls == []
    [stored] = await _stored("sinks.twice")
    assert stored.inputs == {"password": REDACTED, "amount": "1.5"}


async def test_database_sink_gets_redacted_inputs_end_to_end(database: bast_db.Database) -> None:
    from bast.audit import DatabaseAuditSink

    class StoreToken(Action):
        """Take a secret-named input."""

        policy = "sinks.store"

        async def handle(self, ctx: Context, api_token: str, note: str) -> None:
            return None

    policy("sinks.store")(lambda actor, record: True)
    assert spec_for(StoreToken).name == "store_token"
    previous = get_hooks()
    install(dataclasses.replace(previous, audit=DatabaseAuditSink()))
    try:
        await run_action(
            spec_for(StoreToken),
            {"api_token": "LEAK", "note": "n"},
            actor=Actor(type="user", id="1"),
            organization_id=None,
            via="internal",
        )
    finally:
        install(previous)
    [stored] = await _stored(spec_for(StoreToken).name)
    assert stored.inputs == {"api_token": "[redacted]", "note": "n"}


async def test_record_still_redacts_for_direct_callers(database: bast_db.Database) -> None:
    from bast.audit import record

    await record(
        ctx_actor=Actor(type="user", id="1"),
        organization_id=None,
        action="sinks.direct",
        via="internal",
        record_id=None,
        inputs={"token": "t", "note": "n"},
        outcome="succeeded",
    )
    [stored] = await _stored("sinks.direct")
    assert stored.inputs == {"token": REDACTED, "note": "n"}
