"""Loading related records with a query (17tnw2bvq8w): what `Query.with_related("notebook", "tag_links.tag")` does.

    notes = await Note.query().with_related("notebook").get()
    notes[0].notebook.name

Each relation named is read for all the records at once by `persistence.load_related`, as GraphQL reads one: a query of the
related model, scoped as it is on its own (`relations.scoped_rows`), so a parent the caller could not read is None and a
has-many holds only what they could, at most `MAX_PAGE_SIZE` for each record. What it gives is put on the records as if
the database had loaded it (`set_committed_value`), so a save sees no change in it.

As in a filter or a sort through a relation, rows of a global model that belong to an organization (`Membership`) are held
to the context's organization from an organization's model, which `Model.related()` and GraphQL do not check, and are refused
from another global model, where nothing holds them (`relations.refuse_unheld`).

A loaded belongs-to must never answer for a link that has changed, and a value assigned over it must always be written, though
SQLAlchemy writes only what differs from what was loaded. So `watch_links` listens to both attributes of each belongs-to:

- the id is set to another one: the loaded record is forgotten, and reading it raises `RelationNotLoaded`;
- an id is set after the relation was set to None or deleted: that is forgotten too, so the id is what a save writes;
- the relation is set to None, or deleted, where None was loaded, for a record the caller may not read: the id is set to None.

`Query.update()` writes past the attributes, so it forgets the records itself (`changing_links`). A record that joins a later
context forgets all that was loaded with it (`_joining`).

Framework-internal: apps call `Query.with_related`.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import InstanceState, Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.base import PASSIVE_NO_RESULT

from bast.database.engine import BastSession
from bast.errors import ConfigurationError, FieldError, InvalidInput
from bast.models.relations import refuse_unheld, target_of

if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.base import Model

_LOADED: Final = "bast_loaded"
"""The key of `InstanceState.info` for what `load_tree` put on a record of this context: a dict, by relation."""
_FORGOTTEN: Final = "bast_forgotten"
"""The key of `InstanceState.info` for the names of the relations that `forget` took away: only the error text reads it."""


type Tree = Mapping[str, Tree]
"""The relations to load from a model, by name, each with those to load from what it leads to."""


def add_paths(model: "type[Model]", tree: Tree, paths: Sequence[str]) -> Tree:
    """`tree` and the relations of `paths`, each checked against `model`: an unknown name is `InvalidInput`, as for
    `related()`; one whose records nothing holds to an organization is `ConfigurationError`."""
    if not paths:
        raise ConfigurationError("with_related() needs the name of a relation")
    for path in paths:
        if not isinstance(path, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"with_related takes the names of relations, not {path!r}")
        tree = _with_path(model, tree, path.split("."))
    return tree


def _with_path(model: "type[Model]", tree: Tree, names: Sequence[str]) -> Tree:
    if not names:
        return tree
    name = names[0]
    relation = model.__bast__.relations.get(name)
    if relation is None:
        raise InvalidInput(
            f"{model.__name__} has no relation {name!r}", details={name: FieldError(code="unknown_relation", message="Unknown relation")}
        )
    target = target_of(relation)
    refuse_unheld(f"{model.__name__}.{name}", model, relation, target.query(), "cannot be loaded with with_related")
    return {**tree, name: _with_path(target, tree.get(name, {}), names[1:])}


def refuse_no_organization(ctx: "Context", model: "type[Model]", tree: Tree) -> None:
    """Refuse a door's call that names no organization when a relation to load leads to an organization's model. Before
    any row is read: whether there is one is not told."""
    from bast._missing_organization import refuse

    if ctx.organization_id is not None:
        return
    for name, deeper in tree.items():
        target = target_of(model.__bast__.relations[name])
        if target.__bast__.tenant:
            refuse(ctx)
        refuse_no_organization(ctx, target, deeper)


async def load_tree(records: "Iterable[Model]", tree: Tree) -> None:
    """Put the relations of `tree` on `records`, all of one model: one `load_related` for each relation named."""
    from bast.models.persistence import load_related

    distinct = list({id(record): record for record in records}.values())
    if not distinct:
        return
    for name, deeper in tree.items():
        found = await load_related(distinct, name, held=True)
        for record, value in zip(distinct, found, strict=True):
            set_committed_value(record, name, value)
            state: InstanceState[Any] = sa_inspect(record)
            state.info.setdefault(_LOADED, {})[name] = state.dict[name]
            state.info.get(_FORGOTTEN, set()).discard(name)
        if deeper:
            many = type(distinct[0]).__bast__.relations[name].kind == "has_many"
            await load_tree([each for value in found for each in value] if many else [each for each in found if each is not None], deeper)


# --- changing a loaded link ---------------------------------------------------------------------


def watch_links(model: "type[Model]") -> None:
    """Listen to the links of a mapped `model`, so that a loaded record follows its id (see the module docstring)."""
    for relation in model.__bast__.relations.values():
        if relation.kind == "belongs_to":
            assert relation.column is not None
            event.listen(getattr(model, relation.column), "set", _on_id(relation.name))
            event.listen(getattr(model, relation.name), "set", _on_record(relation.name, relation.column))
            event.listen(getattr(model, relation.name), "remove", _on_deletion(relation.name, relation.column))


def _on_id(name: str) -> Callable[..., None]:
    def changed(record: Any, value: Any, before: Any, _initiator: Any) -> None:
        state: InstanceState[Any] = sa_inspect(record)
        if value is not None and name in state.committed_state and state.dict.get(name) is None:
            _drop(state, name)  # set to None or deleted before, and not saved: the last assignment wins
        elif name in state.dict and value != before:
            forget(state, name)

    return changed


def _on_record(name: str, column: str) -> Callable[..., None]:
    def assigned(record: Any, value: Any, _before: Any, _initiator: Any) -> None:
        state: InstanceState[Any] = sa_inspect(record)
        marks = state.info.get(_LOADED, {})
        if name in marks and marks[name] is value:
            del marks[name]  # what was loaded, or None, assigned by the app: its own from here on
        if value is None:
            _empty_id(record, name, column)

    return assigned


def _on_deletion(name: str, column: str) -> Callable[..., None]:
    def deleted(record: Any, _value: Any, _initiator: Any) -> None:
        _empty_id(record, name, column)

    return deleted


def _empty_id(record: Any, name: str, column: str) -> None:
    """For `record.name = None` and `del record.name`: empty the id too when None was loaded, as for a record the caller may
    not see. SQLAlchemy sees no change to write then."""
    if name not in record.__dict__:
        return
    loaded = sa_inspect(record).committed_state.get(name, record.__dict__[name])
    if loaded is None and record.__dict__.get(column) is not None:
        setattr(record, column, None)


def forget(state: "InstanceState[Any]", name: str) -> None:
    """Make relation `name` one that is not loaded, unless it holds a record assigned and not saved yet: that is a change
    of its own, and `persistence` refuses it when it disagrees with the id. The record it held, assigned again, is none."""
    if name not in state.dict or state.committed_state.get(name, state.dict[name]) is not state.dict[name]:
        return
    _drop(state, name)


def _drop(state: "InstanceState[Any]", name: str) -> None:
    state.dict.pop(name, None)
    state.committed_state.pop(name, None)
    state.info.get(_LOADED, {}).pop(name, None)
    state.info.setdefault(_FORGOTTEN, set()).add(name)


def is_forgotten(state: "InstanceState[Any]", name: str) -> bool:
    """Whether relation `name` was loaded, or assigned and saved, and then forgotten: the error for reading it says so."""
    return name in state.info.get(_FORGOTTEN, ())


def changing_links(session: Session, model: "type[Model]", columns: Iterable[str]) -> Callable[[], None]:
    """Call before a statement that writes `columns` of `model` past its attributes. The function returned, called after
    it, forgets the loaded record of each link that the statement changed on a record of the session."""
    names = {relation.column: relation.name for relation in model.__bast__.relations.values() if relation.kind == "belongs_to"}
    links = [(column, names[column]) for column in columns if column in names]
    held = [
        (sa_inspect(record), column, name, record.__dict__.get(column))
        for record in (session.identity_map.values() if links else ())
        if type(record) is model
        for column, name in links
        if name in record.__dict__
    ]

    def forget_changed() -> None:
        for state, column, name, before in held:
            now, loaded = state.dict.get(column), state.dict.get(name)
            if now != before and (loaded is None or sa_inspect(loaded).identity != (now,)):  # not `.id`: it may be expired
                forget(state, name)

    return forget_changed


def _joining(_session: Session, record: Any) -> None:
    """Forget what `load_tree` put on a record of an earlier context as it joins another, before SQLAlchemy adds all it holds:
    the new session may have its own of each, which SQLAlchemy refuses beside another; changes made to them were never saved;
    and the context may be another organization's. What the app assigned goes along, as it does without `with_related`."""
    state: InstanceState[Any] = sa_inspect(record)
    for name, loaded in state.info.pop(_LOADED, {}).items():
        if name not in state.dict:
            continue
        if state.dict[name] is loaded:
            forget(state, name)
        elif name in state.committed_state and state.committed_state[name] is loaded:
            # Another record is assigned over it and not saved yet. SQLAlchemy adds the replaced one too, so leave what an
            # assignment over a relation that was not loaded leaves.
            state.committed_state[name] = PASSIVE_NO_RESULT


event.listen(BastSession, "before_attach", _joining)
