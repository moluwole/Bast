"""The notes app (examples/notes), the finished app of the tutorial, end to end through REST, GraphQL and the in-process pipeline.

The project is copied out of the checkout first and imported the way a reader's project is: its
packages are the top-level `app`, `config`, `models`, `actions`, `policies` and `mailers`. It must import
nothing under `examples.`. Registries are process-wide and the shop (this package's autouse fixture)
fills them, so the module fixture sets everything that is not Bast's aside, as the shop fixture does,
and puts it back afterwards.

Every call the tutorial shows is made here, through REST, GraphQL and the pipeline itself (the `door`
fixture), on `bast.testing`'s `TestClient`, with memory queue and mail. `run_pending` stands in for the worker.
"""

import importlib
import shutil
import subprocess
import sys
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bast import actions, events, policies
from bast import settings as settings_module
from bast._context import context, system
from bast.database import engine as bast_db
from bast.jobs import run_pending
from bast.models import registry as models_registry
from bast.organizations.models import Organization
from bast.testing import MailFake, TestClient, Via
from tests.e2e.conftest import SECRET, _framework_action, _framework_model, token_in  # pyright: ignore[reportPrivateUsage]
from bast import Settings

REPO = Path(__file__).resolve().parents[2]
PROJECT_MODULES = ("app", "config", "models", "actions", "policies", "mailers")
PASSWORD = "correct horse battery"

NO_TOOLS = ("rest", "graphql", "internal")
"""The notes app does not turn `mcp` on, so it has no tool door."""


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

        saved_settings = settings_module._settings  # pyright: ignore[reportPrivateUsage]
        settings_module.configure_settings(
            Settings(database_url="sqlite+aiosqlite://", app_key=SECRET, queue_driver="memory", mail_mailer="memory")
        )
        sys.path.insert(0, str(project))
        try:
            import app as notes_app  # pyright: ignore[reportMissingImports]

            yield notes_app
        finally:
            sys.path.remove(str(project))
            _forget_project_modules()
            settings_module._settings = saved_settings  # pyright: ignore[reportPrivateUsage]
            bast_db.reset()


@pytest.fixture
def bast_app_factory(notes: ModuleType) -> str:  # replaces the shop's
    """The plugin builds the notes project with its `create_app` factory."""
    return "app:create_app"


@pytest.fixture(params=NO_TOOLS)
def door(request: pytest.FixtureRequest) -> Via:  # replaces the shop's four-door `door`
    """The notes app through REST, GraphQL or the pipeline. It does not turn `mcp` on, so it has no tool door."""
    return request.param


async def sign_up(client: TestClient, email: str, organization: str) -> tuple[TestClient, Organization]:
    """A user who owns a new organization (seeded: the sign-up flow has its own test); a view calling as them."""
    org = await client.orgs.create(organization)
    user = await client.users.create(email=email, name=email.split("@")[0], password=PASSWORD, org=org, role="owner")
    return client.as_user(user, org), org


async def join(client: TestClient, org: Organization, email: str, role: str) -> TestClient:
    """A member of `org` with `role` (seeded: the invitation flow has its own test)."""
    user = await client.users.create(email=email, name=email.split("@")[0], password=PASSWORD, org=org, role=role)
    return client.as_user(user, org)


async def first_note(who: TestClient, door: Via, title: str = "Plan the week") -> tuple[int, int]:
    notebook = (await who.call("create_notebook", {"name": "Work"}, via=door)).ok()
    note = (
        await who.call("create_note", {"notebook_id": notebook["id"], "title": title, "body": "Mon: write docs"}, via=door)
    ).ok()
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


async def test_notes_end_to_end(client: TestClient, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    notebook_id, note_id = await first_note(ada, door, "  Plan the week  ")

    note = (await ada.call("get_note", {"note_id": note_id}, via=door)).ok()
    assert note["title"] == "Plan the week"  # chapter 6: surrounding spaces are removed
    assert note["author_id"] == "1" and note["pinned"] is False and note["notebook_id"] == notebook_id
    assert (await ada.call("list_notes", via=door)).ok()["items"][0]["id"] == note_id
    assert (await ada.call("count_notes", via=door)).ok() == {"notes": 1}

    pinned = (await ada.call("pin_note", {"note_id": note_id}, via=door)).ok()
    assert pinned["pinned"] is True
    assert (await ada.call("pin_note", {"note_id": note_id}, via=door)).ok()["pinned"] is True  # pinning twice is harmless

    locked = await ada.call("update_note", {"note_id": note_id, "title": "Plan next week"}, via=door)
    assert locked.failed_with("forbidden"), locked  # a pinned note is locked

    other = (await ada.call("create_note", {"notebook_id": notebook_id, "title": "Groceries"}, via=door)).ok()
    edited = (await ada.call("update_note", {"note_id": other["id"], "title": "Shopping"}, via=door)).ok()
    assert edited["title"] == "Shopping"


async def test_validation_errors_carry_details(client: TestClient, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    notebook_id, _note = await first_note(ada, door)

    blank = await ada.call("create_note", {"notebook_id": notebook_id, "title": "   "}, via=door)
    assert blank.failed_with("validation_error"), blank
    duplicate = await ada.call("create_note", {"notebook_id": notebook_id, "title": "Plan the week"}, via=door)
    assert duplicate.failed_with("validation_error"), duplicate
    assert duplicate.details == {"title": "Already used in this notebook"}
    missing = await ada.call("create_note", {"notebook_id": 999, "title": "x"}, via=door)
    assert missing.failed_with("not_found"), missing


async def test_a_notebook_holds_three_pinned_notes(client: TestClient, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    notebook_id, first = await first_note(ada, door, "One")
    ids = [first]
    for title in ("Two", "Three", "Four"):
        ids.append((await ada.call("create_note", {"notebook_id": notebook_id, "title": title}, via=door)).ok()["id"])

    for note_id in ids[:3]:
        assert (await ada.call("pin_note", {"note_id": note_id}, via=door)).ok()["pinned"] is True
    refused = await ada.call("pin_note", {"note_id": ids[3]}, via=door)
    assert refused.failed_with("validation_error"), refused
    assert refused.message == "A notebook can hold at most 3 pinned notes"
    assert refused.details == {"note_id": "Unpin another note in this notebook first"}
    assert (await ada.call("get_note", {"note_id": ids[3]}, via=door)).ok()["pinned"] is False  # nothing was written


# --- organizations (chapter 7) ------------------------------------------------------------------------------------


async def test_organizations_are_isolated(client: TestClient, door: Via) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    bob, _bob_co = await sign_up(client, "bob@example.com", "Bob Co")
    notebook_id, note_id = await first_note(ada, door)

    assert (await bob.call("get_notebook", {"notebook_id": notebook_id}, via=door)).failed_with("not_found")
    assert (await bob.call("get_note", {"note_id": note_id}, via=door)).failed_with("not_found")
    assert (await bob.call("list_notes", via=door)).ok()["items"] == []
    assert (await bob.call("list_notebooks", via=door)).ok()["items"] == []
    assert (await bob.call("count_notes", via=door)).ok() == {"notes": 0}
    assert (await bob.call("pin_note", {"note_id": note_id}, via=door)).failed_with("not_found")

    claimed = bob.in_org(acme)  # Bob names Ada's organization
    assert (await claimed.call("list_notebooks", via=door)).failed_with("forbidden")


async def test_a_member_shares_notebooks_but_not_notes(client: TestClient, door: Via) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    notebook_id, note_id = await first_note(ada, door)
    member = await join(client, acme, "mia@example.com", "member")

    assert (await member.call("get_notebook", {"notebook_id": notebook_id}, via=door)).ok()["name"] == "Work"
    assert (await member.call("get_note", {"note_id": note_id}, via=door)).failed_with("not_found")
    assert (await member.call("list_notes", via=door)).ok()["items"] == []
    mine = await member.call("create_note", {"notebook_id": notebook_id, "title": "Mine"}, via=door)
    assert mine.ok()["author_id"] == "2"
    refused = await member.call("create_notebook", {"name": "Mia's"}, via=door)
    assert refused.failed_with("forbidden"), refused  # only owners and admins create notebooks

    admin = await join(client, acme, "adi@example.com", "admin")
    assert (await admin.call("create_notebook", {"name": "Admin's"}, via=door)).ok()["name"] == "Admin's"


# --- accounts: sign-up and invitations (chapter 7) ----------------------------------------------------------------


async def test_sign_up_then_invite_accept_and_log_in(client: TestClient, mail: MailFake, door: Via) -> None:
    registered = (
        await client.anonymous().call(
            "register",
            {"email": "ada@example.com", "password": PASSWORD, "name": "ada", "organization_name": "Acme"},
            via=door,
        )
    ).ok()
    org = registered["organization_id"]
    assert registered["access_token"]
    ada = client.as_user(await _user("ada@example.com"), org)

    invited = (await ada.call("invite_member", {"email": "mia@example.com", "role": "member"}, via=door)).ok()
    assert invited["role"] == "member"
    assert await run_pending(queues=("mail",)) == 1  # `jobs` is on, so the invitation waits on the mail queue
    token = token_in(mail.last(to="mia@example.com").text or "")
    accepted = (
        await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD, "name": "Mia"}, via=door)
    ).ok()
    assert accepted["organization_id"] == org
    tokens = (await client.anonymous().call("login", {"email": "mia@example.com", "password": PASSWORD}, via=door)).ok()
    assert tokens["access_token"]

    # The tokens the auth actions return work as credentials through this door.
    organization_header = client.app.settings.organization_header
    for token in (registered["access_token"], tokens["access_token"]):
        bearer = client.with_headers({"Authorization": f"Bearer {token}", organization_header: str(org)})
        assert (await bearer.call("list_notebooks", via=door)).ok()["items"] == []


async def _user(email: str) -> Any:
    from bast.auth.models import User

    async with context(actor=system("e2e"), org=None):
        return await User.where(email=email).first()


# --- background work (chapter 8) --------------------------------------------------------------------------------------


async def test_pinning_queues_a_digest_that_is_mailed(client: TestClient, mail: MailFake, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(ada, door)
    assert (await ada.call("pin_note", {"note_id": note_id}, via=door)).ok()["pinned"] is True

    assert await run_pending() == 1  # MailDigest, queued by the note.pinned handler as Ada
    mail.assert_nothing_sent()  # it only queued the mail
    assert await run_pending(queues=("mail",)) == 1
    message = mail.assert_sent(to="ada@example.com", subject="Your pinned notes", count=1)
    assert "- Plan the week" in (message.text or "")


async def test_a_digest_can_be_requested_and_its_status_read(client: TestClient, mail: MailFake, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    queued = (await ada.call("request_digest", via=door)).ok()
    status = (await ada.call("job_status", {"job_id": queued["job_id"]}, via=door)).ok()
    assert status["state"] == "queued" and status["name"] == "mail_digest"

    assert await run_pending() == 1
    status = (await ada.call("job_status", {"job_id": queued["job_id"]}, via=door)).ok()
    assert status["state"] == "succeeded" and (status["done"], status["total"]) == (0, 0)
    assert await run_pending(queues=("mail",)) == 1
    assert "You have no pinned notes." in (mail.last().text or "")

    stranger, _bob_co = await sign_up(client, "bob@example.com", "Bob Co")
    assert (await stranger.call("job_status", {"job_id": queued["job_id"]}, via=door)).failed_with("not_found")


async def test_a_digest_is_only_for_people(client: TestClient, door: Via) -> None:
    _ada, acme = await sign_up(client, "ada@example.com", "Acme")
    robot = client.as_api_key(await client.api_keys.create(org=acme, role="member", name="robot"))
    refused = await robot.call("request_digest", via=door)
    assert refused.failed_with("forbidden"), refused


# --- attachments (chapter 9) ---------------------------------------------------------------------------------------------


async def test_attach_upload_and_download_a_file(client: TestClient, door: Via) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    bob, _bob_co = await sign_up(client, "bob@example.com", "Bob Co")
    _notebook, note_id = await first_note(ada, door)

    ticket = (
        await ada.call("attach_file", {"note_id": note_id, "filename": "agenda.txt", "content_type": "text/plain"}, via=door)
    ).ok()
    assert ticket["method"] == "PUT" and ticket["url"].startswith(f"{client.base_url}/storage/local/org-1/notes/")
    file_id = ticket["file_id"]

    early = await ada.call("download_file", {"note_file_id": file_id}, via=door)
    assert early.failed_with("not_found"), early  # nothing was uploaded yet

    wrong = await client.rest.put(ticket["url"], content=b"x", headers={"Content-Type": "image/png"})
    assert wrong.status_code == 400  # the link was made for text/plain
    uploaded = await client.rest.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])
    assert uploaded.status_code == 200

    link = (await ada.call("download_file", {"note_file_id": file_id}, via=door)).ok()
    assert link["expires_in"] == 300
    downloaded = await client.rest.get(link["url"])  # a signed link needs no sign-in
    assert downloaded.status_code == 200 and downloaded.content == b"Mon: write docs"
    assert "agenda.txt" in downloaded.headers["content-disposition"]

    files = (await ada.call("list_note_files", via=door)).ok()["items"]
    assert [(f["filename"], f["content_type"]) for f in files] == [("agenda.txt", "text/plain")]
    assert "path" not in files[0]  # the disk path is hidden
    assert (await bob.call("list_note_files", via=door)).ok()["items"] == []
    assert (await bob.call("download_file", {"note_file_id": file_id}, via=door)).failed_with("not_found")

    refused = await ada.call(
        "attach_file", {"note_id": note_id, "filename": "a.exe", "content_type": "application/x-msdownload"}, via=door
    )
    assert refused.failed_with("validation_error") or refused.failed_with("bad_request"), refused


async def test_only_the_author_attaches_files(client: TestClient, door: Via) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(ada, door)
    member = await join(client, acme, "mia@example.com", "member")
    refused = await member.call(
        "attach_file", {"note_id": note_id, "filename": "a.txt", "content_type": "text/plain"}, via=door
    )
    assert refused.failed_with("not_found"), refused  # the scope hides Ada's note from Mia


# --- shipping (chapter 11) ----------------------------------------------------------------------------------------------


async def test_the_scheduled_job_removes_records_of_files_never_uploaded(client: TestClient, door: Via) -> None:
    # The copied project's own modules: pyright cannot see them, so they are typed as Any.
    NoteFile: Any = importlib.import_module("models.files").NoteFile
    PruneUnuploadedFiles: Any = importlib.import_module("actions.prune").PruneUnuploadedFiles

    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    _notebook, note_id = await first_note(ada, door)
    pending = (
        await ada.call("attach_file", {"note_id": note_id, "filename": "a.txt", "content_type": "text/plain"}, via=door)
    ).ok()
    uploaded = (
        await ada.call("attach_file", {"note_id": note_id, "filename": "b.txt", "content_type": "text/plain"}, via=door)
    ).ok()
    await client.rest.put(uploaded["url"], content=b"b", headers=uploaded["headers"])

    async with context(actor=system("e2e"), org=acme.id):
        for ticket in (pending, uploaded):
            record = await NoteFile.find_or_fail(ticket["file_id"])
            record.created_at = datetime.now(UTC) - timedelta(days=2)
            await record.save()
        await PruneUnuploadedFiles.dispatch()
    assert await run_pending() == 1

    files = (await ada.call("list_note_files", via=door)).ok()["items"]
    assert [f["filename"] for f in files] == ["b.txt"]


def test_the_schedule_names_the_job(notes: ModuleType) -> None:
    from bast.config import load_schedule

    [entry] = load_schedule("config")
    assert entry.name == "prune-files" and entry.job.__name__ == "PruneUnuploadedFiles"
