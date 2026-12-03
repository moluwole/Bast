"""The process-wide model registry: table metadata, models by name, and mapping.

Declaring a model builds its table and registers it. `configure()` resolves
relations by name, adds foreign keys and maps every pending model onto its
table (imperatively, so instances stay plain Bast classes). The app and the
test fixture call `configure()` once all models are imported; it is
idempotent and only maps models declared since the last call.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, NoReturn

from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.orm import registry as _OrmRegistry
from sqlalchemy.orm import relationship, strategies
from sqlalchemy.orm.relationships import RelationshipProperty

from bast.errors import ConfigurationError, RelationNotLoaded

if TYPE_CHECKING:
    from bast.models.base import Model, Relation

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)
models: dict[str, type["Model"]] = {}

_orm = _OrmRegistry(metadata=metadata)

# Relations never load implicitly: reading `order.customer` raises a Bast error pointing at
# `await order.related("customer")`, which goes through the scoped query API. This is SQLAlchemy's
# lazy="raise" with our own error instead of SQLAlchemy's.
_LAZY: Final = "bast_explicit"
_LazyLoader: Any = getattr(strategies, "_LazyLoader", None) or getattr(strategies, "LazyLoader")


class _ExplicitOnlyLoader(_LazyLoader):  # pyright: ignore[reportUntypedBaseClass]
    __slots__ = ()

    def __init__(self, parent: Any, strategy_key: Any) -> None:
        super().__init__(parent, strategy_key)  # pyright: ignore[reportUnknownMemberType]
        self._raise_always = True

    def _invoke_raise_load(self, state: Any, passive: Any, lazy: Any) -> NoReturn:
        owner: str = self.parent_property.parent.class_.__name__  # pyright: ignore[reportUnknownMemberType]
        key: str = self.key  # pyright: ignore[reportUnknownMemberType]
        raise RelationNotLoaded(
            f"{owner}.{key} is not loaded; relations load explicitly with `await obj.related(\"{key}\")`"
        )


RelationshipProperty.strategy_for(lazy=_LAZY)(_ExplicitOnlyLoader)  # pyright: ignore[reportUnknownMemberType]


def register(model: type["Model"]) -> None:
    """Add a declared model. Called by `Model.__init_subclass__`."""
    name = model.__name__
    if name in models:
        raise ConfigurationError(f"A model named {name!r} is already declared")
    models[name] = model


def unregister(name: str) -> None:
    """Forget a model and drop its table from the metadata (for tests).

    A model that was already mapped stays mapped; only unmapped models are
    fully forgotten.
    """
    model = models.pop(name, None)
    if model is not None and model.__table__.name in metadata.tables:
        metadata.remove(model.__table__)


@contextmanager
def _registry_snapshot(*, keep: "Callable[[type[Model]], bool] | None" = None) -> Generator[None]:
    """Restore the declared models and their tables on exit (test isolation).

    With `keep`, every model it rejects is set aside, with its table, until exit: a second set of
    models reusing those names and table names (another app's) can then be declared and mapped in
    between. Models declared inside are forgotten on exit, like `unregister`: one that was mapped
    stays mapped (SQLAlchemy cannot unmap a class), but its name and table name are free again.
    """
    saved_models = dict(models)
    saved_tables = dict(metadata.tables)
    if keep is not None:
        for name, model in saved_models.items():
            if not keep(model):
                unregister(name)
    try:
        yield
    finally:
        for table in [table for key, table in metadata.tables.items() if saved_tables.get(key) is not table]:
            metadata.remove(table)
        for key, table in saved_tables.items():
            if key not in metadata.tables:
                metadata._add_table(table.name, table.schema, table)  # pyright: ignore[reportPrivateUsage]
        models.clear()
        models.update(saved_models)


def resolve(name: str) -> type["Model"]:
    try:
        return models[name]
    except KeyError:
        raise ConfigurationError(f"No model named {name!r} is declared") from None


def configure() -> None:
    """Resolve relations and map every model declared since the last call."""
    pending = [model for model in models.values() if not model.__bast__.mapped]
    resolved = [(model, _resolve_relations(model)) for model in pending]  # validates; no side effects

    for model, relations in resolved:
        for relation, target, remote_column in relations:
            relation.target = target
            relation.remote_column = remote_column
            if relation.kind == "belongs_to":
                assert relation.column is not None
                model.__table__.append_constraint(
                    ForeignKeyConstraint([relation.column], [f"{target.__table__.name}.id"])
                )

    for model, _ in resolved:
        _map(model)
    _orm.configure()


def _resolve_relations(model: type["Model"]) -> list[tuple["Relation", type["Model"], str | None]]:
    out: list[tuple[Relation, type[Model], str | None]] = []
    for relation in model.__bast__.relations.values():
        where = f"{model.__name__}.{relation.name}"
        if relation.target_name not in models:
            raise ConfigurationError(f"{where}: no model named {relation.target_name!r} is declared")
        target = models[relation.target_name]
        remote_column: str | None = None
        if relation.kind == "has_many":
            back = [
                other
                for other in target.__bast__.relations.values()
                if other.kind == "belongs_to" and other.target_name == model.__name__
            ]
            if len(back) != 1:
                found = "none" if not back else ", ".join(other.name for other in back)
                raise ConfigurationError(
                    f"{where}: HasMany[{target.__name__!r}] needs exactly one belongs-to "
                    f"{model.__name__} on {target.__name__} (found {found})"
                )
            remote_column = back[0].column
        out.append((relation, target, remote_column))
    return out


def _map(model: type["Model"]) -> None:
    info = model.__bast__
    table = model.__table__
    properties: dict[str, Any] = {}
    for relation in info.relations.values():
        target = relation.target
        assert target is not None
        if relation.kind == "belongs_to":
            assert relation.column is not None
            properties[relation.name] = relationship(
                target,
                foreign_keys=[table.c[relation.column]],
                remote_side=[target.__table__.c["id"]],  # many-to-one, also for self-references
                lazy=_LAZY,  # pyright: ignore[reportArgumentType]
            )
        else:
            assert relation.remote_column is not None
            properties[relation.name] = relationship(
                target,
                foreign_keys=[target.__table__.c[relation.remote_column]],
                viewonly=True,
                lazy=_LAZY,  # pyright: ignore[reportArgumentType]
            )
    _orm.map_imperatively(model, table, properties=properties, eager_defaults=True)
    info.mapped = True
