"""The process-wide model registry: table metadata, models by name, and mapping.

Declaring a model builds its table and registers it. `configure()` resolves
relations by name, adds foreign keys and maps every pending model onto its
table (imperatively, so instances stay plain Bast classes). The app and the
test fixture call `configure()` once all models are imported; it is
idempotent and only maps models declared since the last call.
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.orm import registry as _OrmRegistry
from sqlalchemy.orm import relationship

from bast.errors import ConfigurationError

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
                lazy="raise",
            )
        else:
            assert relation.remote_column is not None
            properties[relation.name] = relationship(
                target,
                foreign_keys=[target.__table__.c[relation.remote_column]],
                viewonly=True,
                lazy="raise",
            )
    _orm.map_imperatively(model, table, properties=properties, eager_defaults=True)
    info.mapped = True
