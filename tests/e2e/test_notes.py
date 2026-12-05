"""The notes app (examples/notes), the finished app of the tutorial, end to end through both doors.

The project is copied out of the checkout first and imported the way a reader's project is: its
packages are the top-level `app`, `config`, `models`, `actions`, `policies` and `mailers`. It must import
nothing under `examples.`. Registries are process-wide and the shop (this package's autouse fixture)
fills them, so the module fixture sets everything that is not Bast's aside, as the shop fixture does,
and puts it back afterwards.

Every call the tutorial shows is made here, through REST and through GraphQL (the `door` fixture), on
SQLite with QUEUE_DRIVER=memory and the memory mail transport. `run_pending` stands in for the worker.
"""

import importlib
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from types import ModuleType

import httpx
import pytest

from bast import Bast, Settings, actions, events, policies
from bast import settings as bast_settings
from bast._context import context, system
from bast.database import engine as bast_db
from bast.jobs import run_pending
from bast.mail.transports.memory import MemoryTransport
from bast.models import registry as models_registry
from tests.e2e.conftest import SECRET, _framework_action, _framework_model, token_in  # pyright: ignore[reportPrivateUsage]
from tests.e2e.doors import OPS, Door, Op, bearer

REPO = Path(__file__).resolve().parents[2]
PROJECT_MODULES = ("app", "config", "models", "actions", "policies", "mailers")
PASSWORD = "correct horse battery"

NOTE = "id notebookId title body pinned authorId organizationId"
OPS.update(
    {
        "create_notebook": Op(
            "POST", "/api/notebooks", "mutation", "createNotebook", {"name": ("name", "String!")}, "id name organizationId"
        ),
        "list_notebooks": Op("GET", "/api/notebooks", "query", "notebooks", {}, "items { id name } nextCursor"),
        "get_notebook": Op("GET", "/api/notebooks/{id}", "query", "notebook", {"id": ("id", "Int!")}, "id name"),
        "create_note": Op(
            "POST",
            "/api/notes",
            "mutation",
            "createNote",
            {"notebook_id": ("notebookId", "Int!"), "title": ("title", "String!"), "body": ("body", "String")},
            NOTE,
        ),
        "get_note": Op("GET", "/api/notes/{id}", "query", "note", {"id": ("id", "Int!")}, NOTE),
        "list_notes": Op("GET", "/api/notes", "query", "notes", {}, f"items {{ {NOTE} }} nextCursor"),
        "update_note": Op(
            "PATCH",
            "/api/notes/{id}",
            "mutation",
            "updateNote",
            {"id": ("id", "Int!"), "title": ("title", "String"), "body": ("body", "String")},
            NOTE,
        ),
        "pin_note": Op("POST", "/api/notes/{id}/pin", "mutation", "pinNote", {"id": ("noteId", "Int!")}, NOTE),
        "count_notes": Op("POST", "/api/count-notes", "query", "countNotes", {}),
        "request_digest": Op("POST", "/api/notes/digest", "mutation", "requestDigest", {}),
        "attach_file": Op(
            "POST",
            "/api/notes/{id}/attach-file",
            "mutation",
            "attachFile",
            {"id": ("noteId", "Int!"), "filename": ("filename", "String!"), "content_type": ("contentType", "String!")},
        ),
        "download_file": Op(
            "POST", "/api/note-files/{id}/download-file", "query", "downloadFile", {"id": ("noteFileId", "Int!")}
        ),
        "list_files": Op(
            "GET", "/api/note-files", "query", "noteFiles", {}, "items { id noteId filename contentType } nextCursor"
        ),
    }
)


def _forget_project_modules() -> None:
    for name in [n for n in sys.modules if n in PROJECT_MODULES or n.split(".")[0] in PROJECT_MODULES]:
        del sys.modules[name]


@pytest.fixture(scope="module")
def notes(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ModuleType]:
    """The notes project, copied out of the checkout and imported as a reader's project is (`import app`)."""
    project = tmp_path_factory.mktemp("notes-project") / "notes"
    shutil.copytree(
        REPO / "examples" / "notes",
        project,
        ignore=shutil.ignore_patterns("__pycache__", "outbox", "storage", "*.db", ".env", "migrations"),
    )
    assert not any(name in sys.modules for name in PROJECT_MODULES), "a module of the notes project is already imported"
    with (
        models_registry._registry_snapshot(keep=_framework_model),  # pyright: ignore[reportPrivateUsage]
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        for name, spec in list(actions.registry.items()):
            if not _framework_action(spec):
                del actions.registry[name]
        for name in list(policies._policies):  # pyright: ignore[reportPrivateUsage]
            if name not in policies._BUILTINS:  # pyright: ignore[reportPrivateUsage]
                del policies._policies[name]  # pyright: ignore[reportPrivateUsage]
        policies._scopes.clear()  # pyright: ignore[reportPrivateUsage]
        events._handlers.clear()  # pyright: ignore[reportPrivateUsage]
        for event, handlers in events._builtin_handlers.items():  # pyright: ignore[reportPrivateUsage]
            events._handlers[event] = list(handlers)  # pyright: ignore[reportPrivateUsage]

        saved_settings = bast_settings._settings  # pyright: ignore[reportPrivateUsage]
        bast_settings.configure_settings(
            Settings(database_url="sqlite+aiosqlite://", app_key=SECRET, queue_driver="memory", mail_mailer="memory")
        )
        sys.path.insert(0, str(project))
        try:
            import app as notes_app  # pyright: ignore[reportMissingImports]

            yield notes_app
        finally:
            sys.path.remove(str(project))
            _forget_project_modules()
            bast_settings._settings = saved_settings  # pyright: ignore[reportPrivateUsage]
            bast_db.reset()


@pytest.fixture
async def app(notes: ModuleType, tmp_path: Path) -> AsyncIterator[Bast]:  # replaces the shop's `app` fixture
    """A fresh notes app on a fresh database file, with local storage in the test's directory."""
    built: Bast = notes.create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/notes.db",
            app_key=SECRET,
            queue_driver="memory",
            mail_mailer="memory",
            storage_root=str(tmp_path / "storage"),
            app_url="http://notes.test",
        )
    )
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture(params=["rest", "graphql"])
def door(request: pytest.FixtureRequest, client: httpx.AsyncClient) -> Door:  # replaces the shop's three-door `door`
    """The notes app through REST or GraphQL. It does not turn `mcp` on, so it has no tool door."""
    return Door(client, request.param)


async def sign_up(door: Door, email: str, organization: str) -> dict[str, str]:
    registered = (
        await door.call(
            "register", email=email, password=PASSWORD, name=email.split("@")[0], organization_name=organization
        )
    ).ok()
    return bearer(registered["access_token"], registered["organization_id"])


async def join(door: Door, outbox: MemoryTransport, inviter: dict[str, str], email: str, role: str) -> dict[str, str]:
    """Invite `email`, read the token from the mail the worker would send, accept it, and log in."""
    assert (await door.call("invite", inviter, email=email, role=role)).ok()["role"] == role
    assert await run_pending(queues=("mail",)) == 1
    token = token_in(outbox.sent[-1][0].text or "")
    accepted = (await door.call("accept", token=token, password=PASSWORD, name=email.split("@")[0])).ok()
    tokens = (await door.call("login", email=email, password=PASSWORD)).ok()
    return bearer(tokens["access_token"], accepted["organization_id"])


async def first_note(door: Door, who: dict[str, str], title: str = "Plan the week") -> tuple[int, int]:
    notebook = (await door.call("create_notebook", who, name="Work")).ok()
    note = (await door.call("create_note", who, notebook_id=notebook["id"], title=title, body="Mon: write docs")).ok()
    return notebook["id"], note["id"]


# --- the project ------------------------------------------------------------------------------------------


def test_the_project_is_self_contained(notes: ModuleType) -> None:
    assert not [m for m in sys.modules if m.startswith("examples.notes")]
    names = {spec.name for spec in notes.app.specs}
    assert {"create_note", "pin_note", "count_notes", "request_digest", "attach_file", "download_file"} <= names
    assert {"create_notebook", "list_notebooks", "get_note", "update_note", "list_note_files"} <= names
    assert not {"create_note_file", "delete_note", "update_notebook"} & names


def test_the_projects_own_tests_pass(tmp_path: Path) -> None:
    """Chapter 10's tests run as written, from a copy of the project, with `python -m pytest`."""
    project = tmp_path / "notes"
    shutil.copytree(
        REPO / "examples" / "notes", project, ignore=shutil.ignore_patterns("__pycache__", "outbox", "storage", "*.db")
    )
    environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "APP_KEY", "PYTEST_CURRENT_TEST")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        capture_output=True,
        text=True,
        cwd=project,
        env=environment,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- notes, validation and errors (chapters 3 to 6) -----------------------------------------------------------


async def test_notes_end_to_end(door: Door) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    notebook_id, note_id = await first_note(door, ada, "  Plan the week  ")

    note = (await door.call("get_note", ada, id=note_id)).ok()
    assert note["title"] == "Plan the week"  # chapter 6: surrounding spaces are removed
    assert note["author_id"] == "1" and note["pinned"] is False and note["notebook_id"] == notebook_id
    assert (await door.call("list_notes", ada)).ok()["items"][0]["id"] == note_id
    assert (await door.call("count_notes", ada)).ok() == {"notes": 1}

    pinned = (await door.call("pin_note", ada, id=note_id)).ok()
    assert pinned["pinned"] is True
    assert (await door.call("pin_note", ada, id=note_id)).ok()["pinned"] is True  # pinning twice is harmless

    locked = await door.call("update_note", ada, id=note_id, title="Plan next week")
    assert locked.failed_with("forbidden"), locked  # a pinned note is locked

    other = (await door.call("create_note", ada, notebook_id=notebook_id, title="Groceries")).ok()
    edited = (await door.call("update_note", ada, id=other["id"], title="Shopping")).ok()
    assert edited["title"] == "Shopping"


async def test_validation_errors_carry_details(door: Door) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    notebook_id, _note = await first_note(door, ada)

    blank = await door.call("create_note", ada, notebook_id=notebook_id, title="   ")
    assert blank.failed_with("validation_error"), blank
    duplicate = await door.call("create_note", ada, notebook_id=notebook_id, title="Plan the week")
    assert duplicate.failed_with("validation_error"), duplicate
    assert duplicate.details == {"title": "Already used in this notebook"}
    missing = await door.call("create_note", ada, notebook_id=999, title="x")
    assert missing.failed_with("not_found"), missing


async def test_a_notebook_holds_three_pinned_notes(door: Door) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    notebook_id, first = await first_note(door, ada, "One")
    ids = [first]
    for title in ("Two", "Three", "Four"):
        ids.append((await door.call("create_note", ada, notebook_id=notebook_id, title=title)).ok()["id"])

    for note_id in ids[:3]:
        assert (await door.call("pin_note", ada, id=note_id)).ok()["pinned"] is True
    refused = await door.call("pin_note", ada, id=ids[3])
    assert refused.failed_with("validation_error"), refused
    assert refused.message == "A notebook can hold at most 3 pinned notes"
    assert refused.details == {"note_id": "Unpin another note in this notebook first"}
    assert (await door.call("get_note", ada, id=ids[3])).ok()["pinned"] is False  # nothing was written


# --- organizations (chapter 7) ------------------------------------------------------------------------------------


async def test_organizations_are_isolated(door: Door) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    bob = await sign_up(door, "bob@example.com", "Bob Co")
    notebook_id, note_id = await first_note(door, ada)

    assert (await door.call("get_notebook", bob, id=notebook_id)).failed_with("not_found")
    assert (await door.call("get_note", bob, id=note_id)).failed_with("not_found")
    assert (await door.call("list_notes", bob)).ok()["items"] == []
    assert (await door.call("list_notebooks", bob)).ok()["items"] == []
    assert (await door.call("count_notes", bob)).ok() == {"notes": 0}
    assert (await door.call("pin_note", bob, id=note_id)).failed_with("not_found")

    claimed = {**bob, "X-Organization": ada["X-Organization"]}  # Bob names Ada's organization
    assert (await door.call("list_notebooks", claimed)).failed_with("forbidden")


async def test_a_member_shares_notebooks_but_not_notes(door: Door, outbox: MemoryTransport) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    notebook_id, note_id = await first_note(door, ada)
    member = await join(door, outbox, ada, "mia@example.com", "member")

    assert (await door.call("get_notebook", member, id=notebook_id)).ok()["name"] == "Work"
    assert (await door.call("get_note", member, id=note_id)).failed_with("not_found")
    assert (await door.call("list_notes", member)).ok()["items"] == []
    assert (await door.call("create_note", member, notebook_id=notebook_id, title="Mine")).ok()["author_id"] == "2"
    refused = await door.call("create_notebook", member, name="Mia's")
    assert refused.failed_with("forbidden"), refused  # only owners and admins create notebooks

    admin = await join(door, outbox, ada, "adi@example.com", "admin")
    assert (await door.call("create_notebook", admin, name="Admin's")).ok()["name"] == "Admin's"


# --- background work (chapter 8) --------------------------------------------------------------------------------------


async def test_pinning_queues_a_digest_that_is_mailed(door: Door, outbox: MemoryTransport) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(door, ada)
    assert (await door.call("pin_note", ada, id=note_id)).ok()["pinned"] is True

    assert await run_pending() == 1  # MailDigest, queued by the note.pinned handler as Ada
    assert outbox.sent == []  # it only queued the mail
    assert await run_pending(queues=("mail",)) == 1
    [(message, _sender)] = outbox.sent
    assert message.to == ("ada@example.com",) and message.subject == "Your pinned notes"
    assert "- Plan the week" in (message.text or "")


async def test_a_digest_can_be_requested_and_its_status_read(door: Door, outbox: MemoryTransport) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    queued = (await door.call("request_digest", ada)).ok()
    status = (await door.call("job_status", ada, job_id=queued["job_id"])).ok()
    assert status["state"] == "queued" and status["name"] == "mail_digest"

    assert await run_pending() == 1
    status = (await door.call("job_status", ada, job_id=queued["job_id"])).ok()
    assert status["state"] == "succeeded" and (status["done"], status["total"]) == (0, 0)
    assert await run_pending(queues=("mail",)) == 1
    assert "You have no pinned notes." in (outbox.sent[-1][0].text or "")

    stranger = await sign_up(door, "bob@example.com", "Bob Co")
    assert (await door.call("job_status", stranger, job_id=queued["job_id"])).failed_with("not_found")


async def test_a_digest_is_only_for_people(door: Door) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    key = (await door.call("create_api_key", ada, name="robot", role="member")).ok()["api_key"]
    refused = await door.call("request_digest", {"X-API-Key": key})
    assert refused.failed_with("forbidden"), refused


# --- attachments (chapter 9) ---------------------------------------------------------------------------------------------


async def test_attach_upload_and_download_a_file(door: Door, client: httpx.AsyncClient) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    bob = await sign_up(door, "bob@example.com", "Bob Co")
    _notebook, note_id = await first_note(door, ada)

    ticket = (await door.call("attach_file", ada, id=note_id, filename="agenda.txt", content_type="text/plain")).ok()
    assert ticket["method"] == "PUT" and ticket["url"].startswith("http://notes.test/storage/local/org-1/notes/")
    file_id = ticket["file_id"]

    early = await door.call("download_file", ada, id=file_id)
    assert early.failed_with("not_found"), early  # nothing was uploaded yet

    wrong = await client.put(ticket["url"], content=b"x", headers={"Content-Type": "image/png"})
    assert wrong.status_code == 400  # the link was made for text/plain
    uploaded = await client.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])
    assert uploaded.status_code == 200

    link = (await door.call("download_file", ada, id=file_id)).ok()
    assert link["expires_in"] == 300
    downloaded = await client.get(link["url"])  # a signed link needs no sign-in
    assert downloaded.status_code == 200 and downloaded.content == b"Mon: write docs"
    assert "agenda.txt" in downloaded.headers["content-disposition"]

    files = (await door.call("list_files", ada)).ok()["items"]
    assert [(f["filename"], f["content_type"]) for f in files] == [("agenda.txt", "text/plain")]
    assert "path" not in files[0]  # the disk path is hidden
    assert (await door.call("list_files", bob)).ok()["items"] == []
    assert (await door.call("download_file", bob, id=file_id)).failed_with("not_found")

    refused = await door.call("attach_file", ada, id=note_id, filename="a.exe", content_type="application/x-msdownload")
    assert refused.failed_with("validation_error") or refused.failed_with("bad_request"), refused


async def test_only_the_author_attaches_files(door: Door, outbox: MemoryTransport) -> None:
    ada = await sign_up(door, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(door, ada)
    member = await join(door, outbox, ada, "mia@example.com", "member")
    refused = await door.call("attach_file", member, id=note_id, filename="a.txt", content_type="text/plain")
    assert refused.failed_with("not_found"), refused  # the scope hides Ada's note from Mia


# --- shipping (chapter 11) ----------------------------------------------------------------------------------------------


async def test_the_scheduled_job_removes_records_of_files_never_uploaded(door: Door, app: Bast) -> None:
    # The copied project's own modules: pyright cannot see them, so they are typed as Any.
    NoteFile: Any = importlib.import_module("models.files").NoteFile
    PruneUnuploadedFiles: Any = importlib.import_module("actions.prune").PruneUnuploadedFiles

    ada = await sign_up(door, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(door, ada)
    pending = (await door.call("attach_file", ada, id=note_id, filename="a.txt", content_type="text/plain")).ok()
    uploaded = (await door.call("attach_file", ada, id=note_id, filename="b.txt", content_type="text/plain")).ok()
    await door.client.put(uploaded["url"], content=b"b", headers=uploaded["headers"])

    async with context(actor=system("e2e"), org=1):
        for ticket in (pending, uploaded):
            record = await NoteFile.find_or_fail(ticket["file_id"])
            record.created_at = datetime.now(UTC) - timedelta(days=2)
            await record.save()
        await PruneUnuploadedFiles.dispatch()
    assert await run_pending() == 1

    files = (await door.call("list_files", ada)).ok()["items"]
    assert [f["filename"] for f in files] == ["b.txt"]


def test_the_schedule_names_the_job(notes: ModuleType) -> None:
    from bast.config import load_schedule

    [entry] = load_schedule("config")
    assert entry.name == "prune-files" and entry.job.__name__ == "PruneUnuploadedFiles"

