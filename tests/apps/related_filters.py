"""A small app (`database`, `auth`, `organizations`, `mcp`, `realtime`) for tests/test_related_filters_doors.py
(17tnw2bvq8w): `Folder` has `Paper`s, which have `Remark`s, all an organization's, and actions that filter through those
relations with the caller's own text. A policy scope hides private folders and private papers from anyone but a manager.
`Paper` has a generated list too. Every policy lets a user in.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Context, HasMany, Model, field, policy
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope


class Folder(Model):
    name: str = field(max_length=40)
    private: bool = False
    papers: HasMany["Paper"]


class Paper(Model):
    folder: Folder
    folder_id: int
    title: str = field(max_length=40)
    private: bool = False
    remarks: HasMany["Remark"]

    class Meta:
        expose = ["list"]
        tools = ["list"]


class Remark(Model):
    paper: Paper
    paper_id: int
    text: str = field(max_length=40)


class PapersInFolder(Action):
    """The titles of the papers whose folder has this text in its name, and how many there are."""

    policy = "papers.list"
    tool = True

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        query = Paper.where(folder=Folder.where(name__contains=text))
        return {"found": [paper.title for paper in await query.get()], "count": await query.count()}


class FoldersWithRemark(Action):
    """The names of the folders holding a paper with this remark: two relations away."""

    policy = "papers.list"
    tool = True

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        query = Folder.where(papers=Paper.where(remarks=Remark.where(text=text)))
        return {"found": [folder.name for folder in await query.get()], "count": await query.count()}


@scope(Folder)
def private_folders_for_managers(actor: Actor, query: Query[Folder]) -> Query[Folder]:
    return query if actor.has_role("manager") else query.where(private=False)


@scope(Paper)
def private_papers_for_managers(actor: Actor, query: Query[Paper]) -> Query[Paper]:
    return query if actor.has_role("manager") else query.where(private=False)


def _users(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


policy("papers.list")(_users)
