"""What the audit log masks stays masked when the same call holds a value JSON cannot (17tnw2bwj4f): a `SecretStr`, a
hidden field, a secret-named field and an upload are recorded as they are without that value, at any depth. Jobs too."""

import dataclasses
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING, Annotated, Any

import pytest
from pydantic import BaseModel, SecretStr, field_serializer

from bast import Action, Context, Job, Model, field, policy, run_action
from bast._context import Actor
from bast._redaction import UNREADABLE, dump_inputs, storable
from bast.actions import ActionSpec, spec_for
from bast.audit import REDACTED
from bast.jobs import run_pending
from bast.models import registry as models_registry
from bast.uploads import Upload
from bast.uploads.upload import PLACEHOLDER, Accept, SpooledPart
from tests.jobs.conftest import Build, audit_entries, build, clock, queue_driver
from tests.uploads.support import Sink, install, reference

__all__ = ["build", "clock", "queue_driver"]  # fixtures of the job tests, used by name
USER = Actor(type="user", id="7")
LEAK = "LEAK"
KEY = "LEAK-KEY"
ODD = [
    pytest.param({"k\ud800": 1}, {"k\\ud800": 1}, id="surrogate-key"),
    pytest.param({"in": {"k\ud800": "\ud800"}}, {"in": {"k\\ud800": "\\ud800"}}, id="nested-surrogate-key"),
    pytest.param({"n": float("nan")}, {"n": "nan"}, id="nan"),
    pytest.param({"k\x00": "\x00"}, {"k\\u0000": "\\u0000"}, id="nul"),
]


@pytest.fixture
def sink(tmp_path: Path) -> Sink:
    return install(tmp_path)[1]


@pytest.fixture
def spec() -> Any:
    class MaskedVault(Model):
        label: str
        pin_code: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create"]

    if TYPE_CHECKING:  # generated at runtime: the type checker sees a plain pydantic model
        VaultInput = BaseModel
    else:
        VaultInput = MaskedVault.input_model()

    class Login(BaseModel):
        password: str
        key: SecretStr
        extra: dict[str, Any]

    @policy("masked.keep")
    def can_keep(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class KeepMasked(Action):
        """Keep values the audit log masks, beside free-form data."""

        policy = "masked.keep"

        async def handle(
            self, ctx: Context, password: str, key: SecretStr, vault: VaultInput, vaults: dict[str, VaultInput],
            login: Login, data: dict[str, Any],
        ) -> None:  # fmt: skip
            return None

    try:
        yield spec_for(KeepMasked)
    finally:
        models_registry.unregister("MaskedVault")


@pytest.mark.parametrize(("odd", "stored"), ODD)
async def test_masked_values_are_recorded_as_without_the_odd_one(
    sink: Sink, spec: ActionSpec, odd: dict[str, Any], stored: dict[str, Any]
) -> None:
    def inputs(data: dict[str, Any]) -> dict[str, Any]:
        vault = {"label": "a", "pin_code": LEAK}
        return {
            "password": LEAK, "key": LEAK, "vault": vault, "vaults": {"one": vault},
            "login": {"password": LEAK, "key": LEAK, "extra": {"token": LEAK, "held": SecretStr(LEAK), **data}},
            "data": {"password": LEAK, "deep": [{"api_key": LEAK, "held": SecretStr(LEAK)}], **data},
        }  # fmt: skip

    await run_action(spec, inputs({}), actor=USER, organization_id=1, via="internal")
    await run_action(spec, inputs(odd), actor=USER, organization_id=1, via="internal")
    plain, beside = (entry.inputs for entry in sink.entries)
    assert plain["password"] == plain["vault"]["pin_code"] == plain["vaults"]["one"]["pin_code"] == REDACTED
    plain["login"]["extra"].update(stored)
    plain["data"].update(stored)
    assert storable(beside) == plain  # a sink of the app's own gets the values as sent; the database's, this form
    assert LEAK not in repr(beside)


@pytest.mark.parametrize(("odd", "stored"), ODD)
async def test_an_upload_is_recorded_as_without_the_odd_value(
    sink: Sink, odd: dict[str, Any], stored: dict[str, Any]
) -> None:
    @policy("masked.upload")
    def can_upload(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class TakeMaskedFile(Action):
        """Take a file beside free-form data."""

        policy = "masked.upload"

        async def handle(
            self, ctx: Context, file: Annotated[Upload, Accept("text/csv", max_bytes=100)], data: dict[str, Any]
        ) -> None:
            return None

    spec = spec_for(TakeMaskedFile)
    token = reference("org-1/missing.csv")
    dumped = dump_inputs(spec.input_model.model_validate({"file": token, "data": odd}))  # not resolved yet: the mark
    assert storable(dumped) == {"file": PLACEHOLDER, "data": stored}

    with SpooledTemporaryFile[bytes](max_size=1024) as spool:
        spool.write(LEAK.encode())
        part = SpooledPart(filename="a\x00.csv", content_type="text/csv", size=len(LEAK), file=spool)
        await run_action(spec, {"file": part, "data": odd}, actor=USER, organization_id=1, via="internal")
    [entry] = sink.entries
    metadata = {"filename": "a\\u0000.csv", "size": len(LEAK), "content_type": "text/csv"}
    assert storable(entry.inputs) == {"file": {"upload": metadata}, "data": stored}
    assert LEAK not in repr(entry)


async def test_what_cannot_be_dumped_is_recorded_as_a_mark_never_as_it_is(sink: Sink) -> None:
    class Opaque:
        def __repr__(self) -> str:
            return LEAK

        __str__ = __repr__

    @dataclasses.dataclass
    class Shown:
        value: str = LEAK

    class Strict(BaseModel):
        password: str

        @field_serializer("password")
        def _refuse(self, value: str) -> str:
            raise UnicodeError(value)

    @policy("masked.opaque")
    def can(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class TakeOpaque(Action):
        """Take what has no JSON form."""

        policy = "masked.opaque"

        async def handle(self, ctx: Context, thing: Any, strict: Strict, password: Any, name: str) -> None:
            return None

    given = {"thing": {"k\ud800": [Opaque(), Shown()]}, "strict": {"password": LEAK}, "password": Opaque(), "name": "a"}
    await run_action(spec_for(TakeOpaque), given, actor=USER, organization_id=1, via="internal")
    [entry] = sink.entries
    assert entry.inputs == {"thing": UNREADABLE, "strict": UNREADABLE, "password": REDACTED, "name": "a"}


@pytest.mark.parametrize("sealed", [False, True], ids=["plain", "sealed"])
async def test_a_job_whose_data_holds_a_nul_runs_and_leaves_an_entry(build: Build, sealed: bool) -> None:
    await build()
    seen: list[Any] = []

    class TakeMaskedData(Job):
        """Take free-form data, and a key when given one."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, data: dict[str, Any], key: SecretStr | None = None) -> None:
            seen.append(data)

    data = {"a\x00": {"a\x00": "\x00"}, "password": LEAK}
    key: dict[str, Any] = {"key": KEY} if sealed else {}
    await TakeMaskedData.dispatch(data=data, **key)
    assert await run_pending() == 1
    assert seen == [data]
    [entry] = await audit_entries(via="job")
    masked = {"a\\u0000": {"a\\u0000": "\\u0000"}, "password": REDACTED}
    assert (entry.outcome, entry.inputs) == ("succeeded", {"data": masked, "key": REDACTED})


async def test_a_job_with_a_lone_surrogate_in_a_key_leaves_an_entry_of_what_it_ran_with(build: Build) -> None:
    await build()
    seen: list[Any] = []

    class TakeOddKey(Job):
        """Take free-form data."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, data: dict[str, Any]) -> None:
            seen.append(data)

    await TakeOddKey.dispatch(data={"a\ud800": 1})
    assert await run_pending() == 1
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.inputs) == ("succeeded", {"data": seen[0]})
