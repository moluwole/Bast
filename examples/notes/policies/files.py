from bast import Actor, Query, policy, scope

from models.files import NoteFile
from policies.notes import is_user, signed_in

policy("note_files.list")(signed_in)


def owns_file(actor: Actor, note_file: NoteFile | None) -> bool:
    """The user who attached the file."""
    return is_user(actor) and note_file is not None and note_file.author_id == actor.id


policy("note_files.get")(owns_file)
policy("note_files.download")(owns_file)


@scope(NoteFile)
def own_files_only(actor: Actor, query: Query[NoteFile]) -> Query[NoteFile]:
    """People see only the files they attached; API keys and anonymous callers see none."""
    if not is_user(actor):
        return query.where(id__in=[])
    return query.where(author_id=actor.id)
