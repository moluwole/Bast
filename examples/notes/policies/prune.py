from bast import Actor, policy

from models.files import NoteFile


@policy("note_files.prune")
def only_the_system(actor: Actor, record: NoteFile | None = None) -> bool:
    """The recurring job runs as a system actor; nobody else may run it."""
    return actor.type == "system"
