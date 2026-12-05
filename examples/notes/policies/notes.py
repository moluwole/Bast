from typing import Any

from bast import Actor, Query, policy, scope

from models.notes import Note


def signed_in(actor: Actor, record: Any | None = None) -> bool:
    """Anyone who is signed in: a user or an API key."""
    return actor.type != "anonymous"


def is_user(actor: Actor, record: Any | None = None) -> bool:
    """A person signed in with a token (not an API key, a system actor or an anonymous caller)."""
    return actor.type == "user"


for name in ["notebooks.list", "notebooks.get", "notes.list", "notes.count"]:
    policy(name)(signed_in)

policy("notes.create")(is_user)
policy("notes.digest")(is_user)  # Background work: the digest goes to the person who asked


# --8<-- [start:managers]
def is_manager(actor: Actor, record: Any | None = None) -> bool:
    """Owners and admins of the organization the request acts in."""
    return actor.has_role("owner") or actor.has_role("admin")


policy("notebooks.create")(is_manager)
# --8<-- [end:managers]


def owns(actor: Actor, note: Note | None) -> bool:
    """The note's author: a user whose id is the note's author_id."""
    return is_user(actor) and note is not None and note.author_id == actor.id


policy("notes.get")(owns)
policy("notes.pin")(owns)
policy("notes.attach")(owns)  # Attachments: only the author attaches files


@policy("notes.update")
def can_edit(actor: Actor, note: Note | None) -> bool:
    """The author, while the note is not pinned."""
    return owns(actor, note) and note is not None and not note.pinned


@scope(Note)
def own_notes_only(actor: Actor, query: Query[Note]) -> Query[Note]:
    """People see only the notes they wrote; API keys and anonymous callers see none."""
    if not is_user(actor):
        return query.where(id__in=[])
    return query.where(author_id=actor.id)
