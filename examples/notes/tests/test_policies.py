from bast import Actor

from models.notes import Note
from policies.notes import can_edit

ada = Actor("user", "1")
bob = Actor("user", "2")
key_1 = Actor("api_key", "1")  # same id as Ada, but an API key


def test_author_can_edit_unpinned_note() -> None:
    assert can_edit(ada, Note(notebook_id=1, title="Plan", author_id="1"))


def test_nobody_edits_a_pinned_note() -> None:
    note = Note(notebook_id=1, title="Plan", author_id="1")
    note.pinned = True
    assert not can_edit(ada, note)


def test_others_cannot_edit() -> None:
    assert not can_edit(bob, Note(notebook_id=1, title="Plan", author_id="1"))


def test_an_api_key_is_not_the_user_with_its_id() -> None:
    assert not can_edit(key_1, Note(notebook_id=1, title="Plan", author_id="1"))
