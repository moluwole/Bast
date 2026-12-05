import httpx
from bast.jobs import run_pending
from bast.mail.transports.memory import MemoryTransport

from tests.helpers import PASSWORD, register


async def make_note(client: httpx.AsyncClient, who: dict[str, str], title: str = "Plan the week") -> int:
    notebook = await client.post("/api/notebooks", headers=who, json={"name": "Work"})
    assert notebook.status_code == 201, notebook.text
    note = await client.post(
        "/api/notes", headers=who, json={"notebook_id": notebook.json()["id"], "title": title, "body": "Mon: write docs"}
    )
    assert note.status_code == 200, note.text
    return note.json()["id"]


async def test_create_a_note_over_rest(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    note_id = await make_note(client, ada, "  Plan the week  ")

    note = (await client.get(f"/api/notes/{note_id}", headers=ada)).json()
    assert note["title"] == "Plan the week"  # the spaces around it were removed
    assert note["author_id"] == "1" and note["pinned"] is False


async def test_the_same_note_over_graphql(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    note_id = await make_note(client, ada)

    response = await client.post(
        "/graphql", headers=ada, json={"query": f"mutation {{ pinNote(noteId: {note_id}) {{ id pinned }} }}"}
    )
    assert response.json() == {"data": {"pinNote": {"id": note_id, "pinned": True}}}


async def test_invalid_input_is_refused_with_details(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    await make_note(client, ada)

    blank = await client.post("/api/notes", headers=ada, json={"notebook_id": 1, "title": "   "})
    assert blank.status_code == 422
    assert blank.json()["error"]["details"][0]["loc"] == ["title"]

    duplicate = await client.post("/api/notes", headers=ada, json={"notebook_id": 1, "title": "Plan the week"})
    assert duplicate.status_code == 422
    assert duplicate.json()["error"]["details"] == {"title": "Already used in this notebook"}


async def test_a_notebook_holds_three_pinned_notes(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    first = await make_note(client, ada, "One")
    ids = [first]
    for title in ("Two", "Three", "Four"):
        response = await client.post("/api/notes", headers=ada, json={"notebook_id": 1, "title": title})
        ids.append(response.json()["id"])

    for note_id in ids[:3]:
        assert (await client.post(f"/api/notes/{note_id}/pin", headers=ada)).status_code == 200
    fourth = await client.post(f"/api/notes/{ids[3]}/pin", headers=ada)
    assert fourth.status_code == 422
    assert fourth.json()["error"]["message"] == "A notebook can hold at most 3 pinned notes"


async def test_one_organization_never_sees_another(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    bob = await register(client, "bob@example.com", "Bob Co")
    note_id = await make_note(client, ada)

    assert (await client.get("/api/notebooks/1", headers=bob)).status_code == 404
    assert (await client.get(f"/api/notes/{note_id}", headers=bob)).status_code == 404
    assert (await client.get("/api/notes", headers=bob)).json() == {"items": [], "next_cursor": None}

    # Bob cannot act in Ada's organization by naming it
    sneaky = {**bob, "X-Organization": ada["X-Organization"]}
    assert (await client.get("/api/notebooks", headers=sneaky)).status_code == 403


async def test_an_invited_member_shares_notebooks_but_not_notes(
    client: httpx.AsyncClient, outbox: MemoryTransport
) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    note_id = await make_note(client, ada)

    invited = await client.post("/api/auth/invitations", headers=ada, json={"email": "bob@example.com", "role": "member"})
    assert invited.status_code == 200
    assert await run_pending(queues=("mail",)) == 1  # `jobs` is on, so the invitation waits on the mail queue
    [(message, _sender)] = outbox.sent
    assert message.to == ("bob@example.com",)
    token = (message.text or "").split("token: ")[1].split()[0]

    accepted = await client.post(
        "/api/auth/invitations/accept", json={"token": token, "password": PASSWORD, "name": "Bob"}
    )
    assert accepted.json() == {"ok": True, "organization_id": 1}
    login = await client.post("/api/auth/login", json={"email": "bob@example.com", "password": PASSWORD})
    bob = {"Authorization": f"Bearer {login.json()['access_token']}", "X-Organization": "1"}

    assert (await client.get("/api/notebooks/1", headers=bob)).status_code == 200  # notebooks are shared
    assert (await client.get(f"/api/notes/{note_id}", headers=bob)).status_code == 404  # notes are not
    refused = await client.post("/api/notebooks", headers=bob, json={"name": "Mine"})
    assert refused.status_code == 403  # only owners and admins create notebooks


async def test_pinning_mails_a_digest(client: httpx.AsyncClient, outbox: MemoryTransport) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    note_id = await make_note(client, ada)

    await client.post(f"/api/notes/{note_id}/pin", headers=ada)
    assert await run_pending() == 1  # the MailDigest job, queued by the note.pinned handler
    assert outbox.sent == []  # it queued the mail, which waits on the mail queue
    assert await run_pending(queues=("mail",)) == 1

    [(message, _sender)] = outbox.sent
    assert message.to == ("ada@example.com",)
    assert message.subject == "Your pinned notes"
    assert "- Plan the week" in (message.text or "")


async def test_request_a_digest_and_read_its_status(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")

    queued = (await client.post("/api/notes/digest", headers=ada)).json()
    status = await client.post("/api/jobs/status", headers=ada, json={"job_id": queued["job_id"]})
    assert status.json()["state"] == "queued"

    await run_pending()
    status = await client.post("/api/jobs/status", headers=ada, json={"job_id": queued["job_id"]})
    assert status.json()["state"] == "succeeded"


async def test_attach_upload_and_download_a_file(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    bob = await register(client, "bob@example.com", "Bob Co")
    note_id = await make_note(client, ada)

    ticket = (
        await client.post(
            f"/api/notes/{note_id}/attach-file", headers=ada, json={"filename": "agenda.txt", "content_type": "text/plain"}
        )
    ).json()
    file_id = ticket["file_id"]

    # Nothing has been uploaded yet
    early = await client.post(f"/api/note-files/{file_id}/download-file", headers=ada)
    assert early.status_code == 404

    uploaded = await client.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])
    assert uploaded.status_code == 200

    link = (await client.post(f"/api/note-files/{file_id}/download-file", headers=ada)).json()
    downloaded = await client.get(link["url"])  # a signed link needs no token
    assert downloaded.content == b"Mon: write docs"
    assert "agenda.txt" in downloaded.headers["content-disposition"]

    # Another organization cannot reach the file
    assert (await client.post(f"/api/note-files/{file_id}/download-file", headers=bob)).status_code == 404
