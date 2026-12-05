from collections.abc import Mapping
from typing import Any

from bast.testing import Factory, Sequence, SubFactory, TestClient

from models.notes import Note, Notebook


# --8<-- [start:factories]
def about(fields: Mapping[str, Any]) -> str:
    """A computed default: it sees the fields resolved so far, in the order the factory declares them."""
    return f"About {fields['title'].lower()}"


class NotebookFactory(Factory[Notebook]):
    name = Sequence(lambda n: f"Notebook {n}")


class NoteFactory(Factory[Note]):
    notebook = SubFactory(NotebookFactory)
    title = Sequence(lambda n: f"Note {n}")
    body = about
# --8<-- [end:factories]


# --8<-- [start:build]
def test_build_makes_an_unsaved_record() -> None:
    note = NoteFactory.build(title="Plan the week")

    assert note.title == "Plan the week"
    assert note.body == "About plan the week"
    assert note.pinned is False  # a model default; nothing was saved, so no database was needed
# --8<-- [end:build]


# --8<-- [start:create]
async def test_a_note_to_read_back(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.com", org=acme)
    note = await NoteFactory.create(org=acme, author_id=str(ada.id))  # its notebook is created in `acme` too

    found = (await client.as_user(ada, acme).call("get_note", {"note_id": note.id})).ok()

    assert found["title"] == "Note 1" and found["notebook_id"] == note.notebook_id
# --8<-- [end:create]


# --8<-- [start:batch]
async def test_a_list_of_notes(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.com", org=acme)
    notebook = await NotebookFactory.create(org=acme)
    await NoteFactory.create_batch(3, org=acme, notebook=notebook, author_id=str(ada.id))

    page = (await client.as_user(ada, acme).call("list_notes")).ok()

    assert [note["title"] for note in page["items"]] == ["Note 1", "Note 2", "Note 3"]
# --8<-- [end:batch]
