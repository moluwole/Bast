from bast.organizations.models import Organization
from bast.testing import JobsFake, MailFake, TestClient

PASSWORD = "correct horse battery"


async def sign_up(client: TestClient, email: str, organization: str) -> tuple[TestClient, Organization]:
    """A user who owns a new organization, and a view of the client that calls as them."""
    org = await client.orgs.create(organization)
    user = await client.users.create(email=email, name=email.split("@")[0], password=PASSWORD, org=org, role="owner")
    return client.as_user(user, org), org


async def make_note(who: TestClient, title: str = "Plan the week") -> int:
    notebook = (await who.call("create_notebook", {"name": "Work"})).ok()
    note = (await who.call("create_note", {"notebook_id": notebook["id"], "title": title, "body": "Mon: write docs"})).ok()
    return note["id"]


async def test_create_a_note_over_rest(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada, "  Plan the week  ")

    note = (await ada.call("get_note", {"note_id": note_id}, via="rest")).ok()
    assert note["title"] == "Plan the week"  # the spaces around it were removed
    assert note["author_id"] == "1" and note["pinned"] is False


async def test_the_same_note_over_graphql(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)

    pinned = (await ada.call("pin_note", {"note_id": note_id}, via="graphql")).ok()
    assert pinned["id"] == note_id and pinned["pinned"] is True


async def test_every_door_gives_the_same_answer(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)

    answers = [(await ada.call("get_note", {"note_id": note_id}, via=door)).ok() for door in ("rest", "graphql", "internal")]
    assert answers[0] == answers[1] == answers[2]


async def test_invalid_input_is_refused_with_details(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    await make_note(ada)

    blank = await ada.call("create_note", {"notebook_id": 1, "title": "   "}, via="rest")
    assert blank.failed_with("validation_error")
    assert blank.details[0]["loc"] == ["title"]

    duplicate = await ada.call("create_note", {"notebook_id": 1, "title": "Plan the week"}, via="rest")
    assert duplicate.failed_with("validation_error")
    assert duplicate.details == {"title": "Already used in this notebook"}


async def test_a_notebook_holds_three_pinned_notes(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    first = await make_note(ada, "One")
    ids = [first]
    for title in ("Two", "Three", "Four"):
        ids.append((await ada.call("create_note", {"notebook_id": 1, "title": title})).ok()["id"])

    for note_id in ids[:3]:
        (await ada.call("pin_note", {"note_id": note_id})).ok()
    fourth = await ada.call("pin_note", {"note_id": ids[3]})
    assert fourth.failed_with("validation_error")
    assert fourth.message == "A notebook can hold at most 3 pinned notes"


async def test_one_organization_never_sees_another(client: TestClient) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    bob, _bob_co = await sign_up(client, "bob@example.com", "Bob Co")
    note_id = await make_note(ada)

    assert (await bob.call("get_notebook", {"notebook_id": 1})).failed_with("not_found")
    assert (await bob.call("get_note", {"note_id": note_id})).failed_with("not_found")
    assert (await bob.call("list_notes")).ok() == {"items": [], "next_cursor": None}

    # Bob cannot act in Ada's organization by naming it
    assert (await bob.in_org(acme).call("list_notebooks")).failed_with("forbidden")


async def test_a_member_shares_notebooks_but_not_notes(client: TestClient) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)
    bob = client.as_user(await client.users.create(email="bob@example.com", org=acme, role="member"), acme)

    assert (await bob.call("get_notebook", {"notebook_id": 1})).ok()["name"] == "Work"  # notebooks are shared
    assert (await bob.call("get_note", {"note_id": note_id})).failed_with("not_found")  # notes are not
    refused = await bob.call("create_notebook", {"name": "Mine"})
    assert refused.failed_with("forbidden")  # only owners and admins create notebooks


async def test_an_invitation_is_mailed_and_accepted(client: TestClient, jobs: JobsFake, mail: MailFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")

    invited = await ada.call("invite_member", {"email": "bob@example.com", "role": "member"})
    assert invited.ok()["role"] == "member"
    await jobs.run_all()  # `jobs` is on, so the invitation waits on the mail queue
    token = (mail.assert_sent(to="bob@example.com").text or "").split("token: ")[1].split()[0]

    accepted = await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD, "name": "Bob"})
    assert accepted.ok() == {"ok": True, "organization_id": 1}
    login = await client.anonymous().call("login", {"email": "bob@example.com", "password": PASSWORD})
    assert login.ok()["access_token"]


async def test_pinning_mails_a_digest(client: TestClient, jobs: JobsFake, mail: MailFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)

    await ada.call("pin_note", {"note_id": note_id})
    jobs.assert_queued("mail_digest")  # queued by the note.pinned handler
    mail.assert_nothing_sent()  # nothing runs until the test says so
    await jobs.run_all()

    message = mail.assert_sent(to="ada@example.com", subject="Your pinned notes", count=1)
    assert "- Plan the week" in (message.text or "")


async def test_request_a_digest_and_read_its_status(client: TestClient, jobs: JobsFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")

    queued = (await ada.call("request_digest")).ok()
    assert (await ada.call("job_status", {"job_id": queued["job_id"]})).ok()["state"] == "queued"

    await jobs.run_all()
    assert (await ada.call("job_status", {"job_id": queued["job_id"]})).ok()["state"] == "succeeded"


async def test_attach_upload_and_download_a_file(client: TestClient) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    bob, _bob_co = await sign_up(client, "bob@example.com", "Bob Co")
    note_id = await make_note(ada)

    ticket = (await ada.call("attach_file", {"note_id": note_id, "filename": "agenda.txt", "content_type": "text/plain"})).ok()
    file_id = ticket["file_id"]

    # Nothing has been uploaded yet
    assert (await ada.call("download_file", {"note_file_id": file_id})).failed_with("not_found")

    uploaded = await client.rest.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])
    assert uploaded.status_code == 200

    link = (await ada.call("download_file", {"note_file_id": file_id})).ok()
    downloaded = await client.rest.get(link["url"])  # a signed link needs no token
    assert downloaded.content == b"Mon: write docs"
    assert "agenda.txt" in downloaded.headers["content-disposition"]

    # Another organization cannot reach the file
    assert (await bob.call("download_file", {"note_file_id": file_id})).failed_with("not_found")
