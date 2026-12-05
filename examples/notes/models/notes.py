from bast import HasMany, Model, field


class Notebook(Model):
    name: str
    notes: HasMany["Note"]

    class Meta:
        expose = ["list", "get", "create"]


class Note(Model):
    notebook: Notebook
    notebook_id: int  # the generated foreign key, declared so the type checker knows it
    title: str
    body: str = ""
    pinned: bool = field(read_only=True, default=False)
    author_id: str | None = field(read_only=True, default=None)
    organization_id: int  # Teams: added by the organizations feature; declared so code can read it

    class Meta:
        expose = ["list", "get", "update"]  # notes are created by the CreateNote action (Actions guide)
