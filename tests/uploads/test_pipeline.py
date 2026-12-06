"""Upload resolution in `run_action`: references checked in the action's context before the policy,
spooled parts checked against `Accept`, and the metadata-only audit form."""

import base64
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any

import pytest

from bast import Action, Context
from bast._context import Actor
from bast.actions import ActionSpec, spec_for
from bast.errors import InvalidInput
from bast.pipeline import run_action
from bast.policies import policy
from bast.storage.disks import Disks
from bast.uploads import Upload
from bast.uploads.upload import Accept, SpooledPart
from tests.uploads.support import Sink, install, reference

USER = Actor(type="user", id="7")
INVALID = "The upload reference is not valid"
NOT_ARRIVED = "The upload has not arrived"
DATA = b"name,email\nAda,ada@example.com\n"


@dataclass
class Seen:
    policy_calls: int = 0
    uploads: list[Upload] = field(default_factory=lambda: [])
    read: list[bytes] = field(default_factory=lambda: [])


@pytest.fixture
def seen() -> Seen:
    return Seen()


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Disks, Sink]:
    return install(tmp_path)


@pytest.fixture
def spec(seen: Seen) -> ActionSpec:
    @policy("uploads.import")
    def can_import(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        seen.policy_calls += 1
        return True

    class ImportPeople(Action):
        """Import a CSV file."""

        policy = "uploads.import"

        async def handle(self, ctx: Context, file: Annotated[Upload, Accept("text/csv", max_bytes=100)]) -> int:
            seen.uploads.append(file)
            seen.read.append(await file.read())
            return file.size

    return spec_for(ImportPeople)


async def put(disks: Disks, path: str = "org-1/uploads/a.csv", data: bytes = DATA, content_type: str = "text/csv") -> None:
    await disks.get().put(path, data, content_type=content_type)


async def refused(spec: ActionSpec, value: Any, *, org: int | None = 1, via: Any = "internal") -> InvalidInput:
    with pytest.raises(InvalidInput) as caught:
        await run_action(spec, {"file": value}, actor=USER, organization_id=org, via=via)
    return caught.value


async def test_reference_resolves_before_policy(setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen) -> None:
    disks, _ = setup
    await put(disks)
    result = await run_action(spec, {"file": reference()}, actor=USER, organization_id=1, via="internal")
    assert result == len(DATA)
    [upload] = seen.uploads
    assert isinstance(upload, Upload)
    assert (upload.filename, upload.content_type, upload.size) == (None, "text/csv", len(DATA))
    assert upload.stored == ("local", "org-1/uploads/a.csv")
    assert seen.read == [DATA]
    assert seen.policy_calls == 1
    # A bad reference is refused before the policy is asked.
    await refused(spec, reference(actor_id="8"))
    assert seen.policy_calls == 1


def _forged() -> str:
    version, payload, _ = reference().split(".")
    return f"{version}.{payload}.{base64.urlsafe_b64encode(b'x' * 32).rstrip(b'=').decode()}"


@pytest.mark.parametrize(
    ("value", "org"),
    [
        pytest.param(lambda: reference(), 2, id="other organization"),
        pytest.param(lambda: reference(actor_id="8"), 1, id="other actor"),
        pytest.param(lambda: reference(actor_type="system"), 1, id="other actor type"),
        pytest.param(_forged, 1, id="forged"),
        pytest.param(lambda: "v1.nonsense", 1, id="malformed"),
        pytest.param(lambda: reference(disk="elsewhere"), 1, id="unknown disk"),
    ],
)
async def test_bad_references_refused_alike(
    setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen, value: Any, org: int
) -> None:
    disks, _ = setup
    await put(disks)
    await put(disks, "org-2/uploads/a.csv")
    error = await refused(spec, value(), org=org)
    assert (str(error), error.details) == (INVALID, {"file": INVALID})
    assert seen.uploads == []


async def test_other_org_reference_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks)
    error = await refused(spec, reference(), org=2)
    assert (str(error), error.details) == (INVALID, {"file": INVALID})


async def test_other_actor_reference_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks)
    error = await refused(spec, reference(actor_id="8"))
    assert (str(error), error.details) == (INVALID, {"file": INVALID})


async def test_forged_reference_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks)
    error = await refused(spec, _forged())
    assert (str(error), error.details) == (INVALID, {"file": INVALID})


async def test_missing_file_message(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    error = await refused(spec, reference())
    assert (str(error), error.details) == (NOT_ARRIVED, {"file": NOT_ARRIVED})


async def test_content_type_mismatch_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks, content_type="text/plain")
    error = await refused(spec, reference())
    assert (str(error), error.details) == (INVALID, {"file": INVALID})


async def test_over_signed_max_bytes_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks)
    error = await refused(spec, reference(max_bytes=len(DATA) - 1))
    assert (str(error), error.details) == (INVALID, {"file": INVALID})


async def test_accept_max_bytes_refused(setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen) -> None:
    disks, _ = setup
    await put(disks, data=b"x" * 101)
    error = await refused(spec, reference())
    assert error.details == {"file": str(error)}
    assert "too large" in str(error)
    assert seen.uploads == []


async def test_accept_content_type_refused(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks, content_type="image/png")
    error = await refused(spec, reference(content_type="image/png"))
    assert error.details == {"file": str(error)}
    assert "content type" in str(error)


async def test_stored_form_refused_outside_jobs(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, _ = setup
    await put(disks)
    with pytest.raises(InvalidInput):
        await run_action(
            spec,
            {"file": {"disk": "local", "path": "org-1/uploads/a.csv", "organization_id": 1}},
            actor=USER,
            organization_id=1,
            via="rest",
        )


@pytest.fixture
def spools() -> Iterator[list[SpooledTemporaryFile[bytes]]]:
    made: list[SpooledTemporaryFile[bytes]] = []
    yield made
    for spool in made:
        spool.close()


def part(spools: list[SpooledTemporaryFile[bytes]], data: bytes, content_type: str = "text/csv") -> SpooledPart:
    spool: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024)
    spool.write(data)
    spool.seek(0)
    spools.append(spool)
    return SpooledPart(filename="people.csv", content_type=content_type, size=len(data), file=spool)


async def test_spooled_part_resolves(
    setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    await run_action(spec, {"file": part(spools, DATA)}, actor=USER, organization_id=1, via="rest")
    [upload] = seen.uploads
    assert (upload.filename, upload.size, upload.stored) == ("people.csv", len(DATA), None)
    assert seen.read == [DATA]


async def test_spooled_part_checked_against_accept(
    setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    too_big = await refused(spec, part(spools, b"x" * 101), via="rest")
    assert "too large" in str(too_big)
    wrong_type = await refused(spec, part(spools, DATA, "image/png"), via="rest")
    assert "content type" in str(wrong_type)
    assert seen.uploads == [] and seen.policy_calls == 0


async def test_bad_reference_not_audited_from_rest(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, sink = setup
    await put(disks)
    await refused(spec, reference(actor_id="8"), via="rest")
    await refused(spec, reference("org-1/missing.csv"), via="graphql")
    assert sink.entries == []


async def test_audit_entry_has_metadata_only(setup: tuple[Disks, Sink], spec: ActionSpec) -> None:
    disks, sink = setup
    await put(disks)
    token = reference()
    await run_action(spec, {"file": token}, actor=USER, organization_id=1, via="rest")
    [entry] = sink.entries
    assert entry.outcome == "succeeded"
    assert entry.inputs == {
        "file": {
            "upload": {
                "disk": "local",
                "path": "org-1/uploads/a.csv",
                "filename": None,
                "size": len(DATA),
                "content_type": "text/csv",
            }
        }
    }
    assert token not in repr(entry)
    assert DATA.decode() not in repr(entry)


async def test_spooled_part_audit_form(
    setup: tuple[Disks, Sink], spec: ActionSpec, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    _, sink = setup
    await run_action(spec, {"file": part(spools, DATA)}, actor=USER, organization_id=1, via="rest")
    [entry] = sink.entries
    assert entry.inputs == {"file": {"upload": {"filename": "people.csv", "size": len(DATA), "content_type": "text/csv"}}}
    assert DATA.decode() not in repr(entry)


async def test_failed_after_resolution_audits_metadata(setup: tuple[Disks, Sink]) -> None:
    disks, sink = setup
    await put(disks)

    class Explode(Action):
        """Fail after receiving the file."""

        policy = "public"

        async def handle(self, ctx: Context, file: Upload) -> None:
            raise RuntimeError("boom")

    token = reference()
    with pytest.raises(RuntimeError):
        await run_action(spec_for(Explode), {"file": token}, actor=USER, organization_id=1, via="rest")
    [entry] = sink.entries
    assert entry.outcome == "failed"
    assert entry.inputs["file"]["upload"]["path"] == "org-1/uploads/a.csv"
    assert token not in repr(entry)


async def test_list_and_optional_uploads(setup: tuple[Disks, Sink]) -> None:
    disks, sink = setup
    await put(disks)
    await put(disks, "org-1/uploads/b.csv", b"b")
    got: list[Any] = []

    class Many(Action):
        """Take several files."""

        policy = "public"

        async def handle(self, ctx: Context, files: list[Upload], extra: Upload | None = None) -> None:
            got.append((files, extra))

    spec = spec_for(Many)
    await run_action(
        spec, {"files": [reference(), reference("org-1/uploads/b.csv")]}, actor=USER, organization_id=1, via="rest"
    )
    [(files, extra)] = got
    assert [f.size for f in files] == [len(DATA), 1]
    assert extra is None
    [entry] = sink.entries
    assert [item["upload"]["path"] for item in entry.inputs["files"]] == ["org-1/uploads/a.csv", "org-1/uploads/b.csv"]
    assert entry.inputs["extra"] is None
    error = await refused_many(spec, [reference(), reference(actor_id="8")])
    assert error.details == {"files": INVALID}


async def refused_many(spec: ActionSpec, value: Any) -> InvalidInput:
    with pytest.raises(InvalidInput) as caught:
        await run_action(spec, {"files": value}, actor=USER, organization_id=1, via="rest")
    return caught.value


@pytest.mark.parametrize("content_type", ["text/csv; charset=utf-8", "Text/CSV", "text/csv;charset=UTF-8"])
async def test_accept_matches_media_type_only(
    setup: tuple[Disks, Sink], spec: ActionSpec, seen: Seen, spools: list[SpooledTemporaryFile[bytes]], content_type: str
) -> None:
    await run_action(spec, {"file": part(spools, DATA, content_type)}, actor=USER, organization_id=1, via="rest")
    [upload] = seen.uploads
    assert upload.content_type == content_type  # kept as sent


async def test_accept_other_media_type_refused(
    setup: tuple[Disks, Sink], spec: ActionSpec, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    error = await refused(spec, part(spools, DATA, "text/plain"), via="rest")
    assert "content type" in str(error)
