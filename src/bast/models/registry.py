"""The process-wide model registry: table metadata, models by name, and mapping.

Declaring a model only registers it. `configure(features=...)` builds the tables of the models that
exist with those features (`Meta.requires` / `Meta.excluded_by`), with the columns those features
give them (the tenant `organization_id` only with `organizations`, fields declared
`field(requires=...)`), resolves relations by name, adds foreign keys and maps each model onto its
table (imperatively, so instances stay plain Bast classes). `metadata` then holds exactly those
tables: what migrations autogenerate against.

The app calls `configure()` once all models are imported. Called again with the same features it
only builds and maps models declared since the last call. Called with other features it starts
over: every mapping is disposed (SQLAlchemy can unmap all of a registry's classes at once), the
metadata is emptied, and every enabled model is built and mapped again. A model that is not
enabled has no table and is not mapped.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, NoReturn

from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.orm import registry as _OrmRegistry
from sqlalchemy.orm import column_property, relationship, strategies
from sqlalchemy.orm.relationships import RelationshipProperty

from bast._redaction import forget_all
from bast.errors import ConfigurationError, RelationNotLoaded
from bast.models.on_delete import SQL_ON_DELETE, Blocker, Referrer  # also registers the foreign key DDL hooks
from bast.models.related_load import is_forgotten, watch_links

if TYPE_CHECKING:
    from bast.models.base import Model, Relation
    from bast.models.extensions import Extensions, ParsedExtension

ORGANIZATIONS_TABLE: Final = "organizations"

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

_configured: "tuple[frozenset[str], str | None, dict[type[Model], tuple[type[Model], ...]], str] | None" = None
"""The features, public ids and extensions of the last successful `configure()`; None: start over at the next one."""
_extensions: "dict[type[Model], tuple[type[Model], ...]]" = {}
"""The extensions of the last successful `configure()` (`configured_extensions`); emptied when it starts over."""
_own_bases: "dict[type[Model], tuple[type, ...]]" = {}
"""The bases each model with an extension attached had before (`bast.models.extensions.attach`): put back when it starts
over."""
_built: list[type["Model"]] = []
"""Every model given a table and mapped since the last start-over (registered or not)."""
_generation = 0
"""Counts start-overs, so a registry snapshot can tell whether one happened inside it."""
_change_logged = False
"""Whether a model mapped since the last start-over records its changes (`bast.ChangeLogged`): until one does, the
flush does not look for changes to record (`has_change_logged`)."""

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
        how = f"`await obj.related(\"{key}\")`, or for a whole list with `.with_related(\"{key}\")` on the query"
        if is_forgotten(state, key):
            why = "its link was changed, or the record was used in a later context"
            raise RelationNotLoaded(f"{owner}.{key} is no longer loaded: {why}. Load it again with {how}")
        raise RelationNotLoaded(f"{owner}.{key} is not loaded; relations load explicitly with {how}")


RelationshipProperty.strategy_for(lazy=_LAZY)(_ExplicitOnlyLoader)  # pyright: ignore[reportUnknownMemberType]


def register(model: type["Model"]) -> None:
    """Add a declared model. Called by `Model.__init_subclass__`."""
    name = model.__name__
    if name in models:
        raise ConfigurationError(f"A model named {name!r} is already declared")
    models[name] = model


def unregister(name: str) -> None:
    """Forget a model and drop its table from the metadata (for tests).

    A model that was already mapped stays mapped until the next start-over; only unmapped models
    are fully forgotten.
    """
    model = models.pop(name, None)
    table = None if model is None else model.__dict__.get("__table__")
    if table is not None and metadata.tables.get(table.name) is table:
        metadata.remove(table)


@contextmanager
def _registry_snapshot(*, keep: "Callable[[type[Model]], bool] | None" = None) -> Generator[None]:
    """Restore the declared models and their tables on exit (test isolation).

    With `keep`, every model it rejects is set aside, with its table, until exit: a second set of
    models reusing those names and table names (another app's) can then be declared and mapped in
    between. Models declared inside are forgotten on exit, like `unregister`: one that was mapped
    stays mapped (until the next start-over), but its name and table name are free again.

    If `configure()` started over inside (another app's features), the tables and mappings saved
    no longer match: on exit everything is unmapped and the next `configure()` builds afresh.
    """
    saved_models = dict(models)
    saved_tables = dict(metadata.tables)
    saved_generation = _generation
    if keep is not None:
        for name, model in saved_models.items():
            if not keep(model):
                unregister(name)
    try:
        yield
    finally:
        models.clear()
        models.update(saved_models)
        if _generation != saved_generation:
            _start_over()
        else:
            for table in [table for key, table in metadata.tables.items() if saved_tables.get(key) is not table]:
                metadata.remove(table)
            for key, table in saved_tables.items():
                if key not in metadata.tables:
                    metadata._add_table(table.name, table.schema, table)  # pyright: ignore[reportPrivateUsage]


def resolve(name: str) -> type["Model"]:
    try:
        return models[name]
    except KeyError:
        raise ConfigurationError(f"No model named {name!r} is declared") from None


def has_tenants() -> bool:
    """Could any mapped model be scoped to an organization? Only with the `organizations` feature
    (`ModelInfo.tenant`); before `configure`, assume so."""
    return _configured is None or "organizations" in _configured[0]


def has_change_logged() -> bool:
    """Could a flush write a row of a model that records its changes (`bast.ChangeLogged`, `bast.models.changes`)?
    False until `configure()` maps one, so an app with none pays nothing at the flush."""
    return _change_logged


def configured_public_ids() -> str | None:
    """The app-wide public id field name of the last `configure()` (None: none, or not configured)."""
    return None if _configured is None else _configured[1]


def configured_organization_owners() -> str:
    """The `organization_owners` of the last `configure()` ("many" when not configured)."""
    return "many" if _configured is None else _configured[3]


def configured_extensions() -> "Extensions":
    """The extensions of the last successful `configure()`: the abstract models attached to each built-in model,
    in order (empty when none). A refused `configure()` never leaves its own here."""
    return _extensions


def configure(
    *,
    features: frozenset[str],
    public_ids: str | None = None,
    extensions: "Extensions | None" = None,
    organization_owners: str = "many",
) -> None:
    """Build the tables of the models enabled by `features`, resolve their relations and map them.

    `public_ids` is the app's public id field name (`config/app.py`'s `public_ids`): every model without its
    own `Meta.public_id` has that field as its public id, generated when it declares none. See
    `bast.models.ids`. Another value than the last call's starts over, as other features do.

    `extensions` attaches an app's abstract models to models it does not declare (`bast.models.extensions`):
    their fields, relations, indexes and checks join each target's own table, after its own, and they become base classes of
    the target, so their methods and properties work on it. A target that is not enabled is skipped. Other extensions
    than the last call's start over too, so a later call without them builds plain tables again.

    `organization_owners` is the app's `ORGANIZATION_OWNERS`: with "one", the memberships table gets the unique
    index that allows one live owner per organization (`bast.organizations.models.ONE_OWNER_INDEX`); "many" (the
    default) adds nothing. Another value than the last call's starts over.

    See the module docstring. A ConfigurationError (an unknown relation target, one that needs a
    feature that is off, a has-many with no single back reference, a public id model whose belongs-to
    target has none, a refused extension) leaves nothing half-built: the built-in models have their own bases and fields
    again, and the configuration of the call before is built again. When that one cannot be either, every model stays
    unmapped and the error says so after its own message.

    Configure one app at a time: this changes the built-in classes themselves.
    """
    features = frozenset(features)
    if public_ids is not None and (not isinstance(public_ids, str) or not public_ids.isidentifier()):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"public_ids must be the name of a field, got {public_ids!r}")
    if organization_owners not in ("one", "many"):
        raise ConfigurationError(f"organization_owners must be 'one' or 'many', got {organization_owners!r}")
    attached = {target: tuple(added) for target, added in (extensions or {}).items() if added}
    wanted = (features, public_ids, attached, organization_owners)
    earlier = _configured
    if wanted != earlier:
        _start_over()
    try:
        _build(*wanted)
    except Exception as refused:
        if wanted == earlier:  # what was mapped stays: only the models declared since are refused
            for model in models.values():
                if not model.__bast__.mapped:
                    _take_out_extensions(model)
            raise
        _start_over()
        if earlier is None:
            raise
        try:
            _build(*earlier)
        except Exception as second:  # noqa: BLE001  # the first error is the one to fix
            _start_over()
            note = f"The app configured before could not be put back either ({type(second).__name__}: {second})"
            if type(refused) is ConfigurationError:
                raise ConfigurationError(f"{refused}. {note}") from refused
            refused.add_note(note)
        raise


def _build(
    features: frozenset[str],
    public_ids: str | None,
    attached: "dict[type[Model], tuple[type[Model], ...]]",
    organization_owners: str,
) -> None:
    """The work of `configure`, on every enabled model that is not mapped yet. One that raises may leave it half done."""
    global _configured, _extensions, _change_logged
    pending = [model for model in models.values() if not model.__bast__.mapped and model.__bast__.enabled(features)]
    if "organizations" in features and any(not model.__bast__.global_model for model in pending):
        organization = models.get("Organization")
        if organization is None or organization.__bast__.table_name != ORGANIZATIONS_TABLE:
            raise ConfigurationError(
                "The 'organizations' feature is on but its models are not loaded: import bast.organizations"
            )
    if "audit" not in features:
        for model in pending:
            if getattr(model, "_bast_change_logged", False):
                raise ConfigurationError(f"{model.__name__} is ChangeLogged, which needs the audit feature")
    from bast.models.extensions import attach, check_extension_targets, parse_extension

    parsed = {model: parse_extension(model, attached[model], public_ids) for model in pending if model in attached}
    for model in parsed:
        _own_bases[model] = model.__bases__  # noted first, so that they come back after any error
        attach(model, attached[model])
    for model in pending:
        _set_extensions(model, parsed.get(model))
        model.__bast__.apply_features(features, public_ids)
    resolved = [(model, _resolve_relations(model, features)) for model in pending]  # validates; no side effects
    for model, relations in resolved:
        _check_public_references(model, relations)
        _check_cross_organization_cascade(model, relations, features)
        if model in parsed:
            check_extension_targets(model, parsed[model])

    from bast.models.base import build_table

    for model in pending:
        stale = metadata.tables.get(model.__bast__.table_name)
        if stale is not None:  # a table a snapshot restored for a model no longer registered
            metadata.remove(stale)
        model.__table__ = build_table(model, metadata, organization_owners=organization_owners)
    for model, relations in resolved:
        for relation, target, remote_column in relations:
            relation.target = target
            relation.remote_column = remote_column
            if relation.kind == "belongs_to":
                assert relation.column is not None
                ondelete = None if relation.on_delete is None else SQL_ON_DELETE[relation.on_delete]
                model.__table__.append_constraint(
                    ForeignKeyConstraint([relation.column], [f"{target.__table__.name}.id"], ondelete=ondelete)
                )

    for model, _ in resolved:
        _map(model)
    _orm.configure()
    for model in pending:
        watch_links(model)
    _index_referrers()
    _configured = (features, public_ids, attached, organization_owners)
    _extensions = attached
    _change_logged = _change_logged or any(getattr(model, "_bast_change_logged", False) for model in pending)


def _set_extensions(model: type["Model"], parsed: "ParsedExtension | None") -> None:
    """Set (or, with None, clear) what an app's extensions add to `model`, before `apply_features` reads it."""
    from bast.models.table_schema import TableSchema

    info = model.__bast__
    info.extension_fields = {} if parsed is None else dict(parsed.fields)
    info.extension_relations = {} if parsed is None else dict(parsed.relations)
    info.extension_schema = TableSchema() if parsed is None else parsed.schema
    info.extension_server_defaults = {} if parsed is None else dict(parsed.server_defaults)


def _check_cross_organization_cascade(
    model: type["Model"], relations: list[tuple["Relation", type["Model"], str | None]], features: frozenset[str]
) -> None:
    """A tenant model's belongs-to to a global model may not cascade: deleting the global record would delete
    every organization's rows that point at it, whoever deletes, with no trace in their audit logs."""
    if "organizations" not in features or not model.__bast__.tenant:
        return
    for relation, target, _ in relations:
        if relation.kind == "belongs_to" and relation.on_delete == "cascade" and not target.__bast__.tenant:
            raise ConfigurationError(
                f"{model.__name__}.{relation.name}: on_delete='cascade' to the global model {target.__name__} would "
                f"delete other organizations' rows when a {target.__name__} is deleted; use on_delete='set_null' "
                "or 'restrict' instead"
            )


def _index_referrers() -> None:
    """Set every mapped model's `ModelInfo.referrers` and `blockers`, over all mapped models (a target configured
    earlier gains those declared since). The blockers come from the tables' foreign keys: `organization_id` is one
    without a relation."""
    sources = sorted((model for model in models.values() if model.__bast__.mapped), key=lambda model: model.__name__)
    found: dict[type[Model], list[Referrer]] = {}
    for model in sources:
        for relation in sorted(model.__bast__.relations.values(), key=lambda relation: relation.column or ""):
            if relation.kind != "belongs_to" or relation.on_delete is None:
                continue
            assert relation.target is not None and relation.column is not None
            found.setdefault(relation.target, []).append(
                Referrer(model=model, column=relation.column, action=relation.on_delete)
            )
    blockers: dict[str, list[Blocker]] = {}
    for model in sources:
        for key in sorted(model.__table__.foreign_key_constraints, key=lambda key: tuple(key.column_keys)):
            if key.ondelete is None or key.ondelete.upper() in ("RESTRICT", "NO ACTION"):
                blockers.setdefault(key.referred_table.name, []).append(Blocker(model=model, column=key.column_keys[0]))
    for model in _built:
        model.__bast__.referrers = tuple(found.get(model, ()))
        model.__bast__.blockers = tuple(blockers.get(model.__table__.name, ()))


def _start_over() -> None:
    """Unmap every model, forget the extensions and empty the metadata; the next `configure()` builds everything
    again."""
    global _configured, _generation, _extensions, _change_logged
    _change_logged = False
    _orm.dispose()
    for model in {*models.values(), *_built, *_own_bases}:
        _take_out_extensions(model)
    for model in _built:
        model.__bast__.mapped = False
        model.__bast__.schemas.clear()
        model.__bast__.adapters.clear()
        model.__bast__.referrers = ()
        model.__bast__.blockers = ()
        if "__table__" in model.__dict__:
            delattr(model, "__table__")
    _built.clear()
    metadata.clear()
    _configured = None
    _extensions = {}
    _generation += 1
    forget_all()  # an action's hidden names follow its models' fields, which the next configure() may extend


def _take_out_extensions(model: type["Model"]) -> None:
    """Give `model` its own bases again, and take the extensions' fields and relations out of what it has now."""
    bases = _own_bases.pop(model, None)
    if bases is not None:
        model.__bases__ = bases
    info = model.__bast__
    if info.extension_fields or info.extension_relations:
        info.fields = {name: spec for name, spec in info.fields.items() if name not in info.extension_fields}
        info.relations = {name: rel for name, rel in info.relations.items() if name not in info.extension_relations}
        _set_extensions(model, None)


def _resolve_relations(
    model: type["Model"], features: frozenset[str]
) -> list[tuple["Relation", type["Model"], str | None]]:
    out: list[tuple[Relation, type[Model], str | None]] = []
    for relation in model.__bast__.relations.values():
        where = f"{model.__name__}.{relation.name}"
        if relation.target_name not in models:
            raise ConfigurationError(f"{where}: no model named {relation.target_name!r} is declared")
        target = models[relation.target_name]
        if not target.__bast__.enabled(features):
            needs = ", ".join(repr(name) for name in target.__bast__.requires if name not in features)
            reason = f"needs the {needs} feature" if needs else "is excluded by this app's features"
            raise ConfigurationError(
                f"{where}: {relation.target_name} {reason}; add it to features in config/app.py, "
                f"or declare the relation with field(requires=...)"
            )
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


def _check_public_references(model: type["Model"], relations: list[tuple["Relation", type["Model"], str | None]]) -> None:
    """A public id model's belongs-to targets have public ids too: its output shows each `<name>_id` as the
    target's public id, never the target's primary key."""
    if model.__bast__.public_id is None:
        return
    for relation, target, _ in relations:
        if relation.kind == "belongs_to" and target.__bast__.public_id is None:
            raise ConfigurationError(
                f"{model.__name__}.{relation.name}: {model.__name__} has a public id but {target.__name__} has no public id, "
                f"so its output would show {target.__name__}'s primary key: give {target.__name__} one "
                "(Meta.public_id), or set public_ids for the whole app in config/app.py"
            )


def _public_reference(table: Any, column: str, target_table: Any, public_column: str) -> Any:
    """The target's public id for `table.<column>`, read with the row (a correlated scalar subquery on the
    target's primary key: one index lookup per row, no extra round trip). When both rows belong to an
    organization, only a target in the row's own organization is shown: a reference written past the save
    check (raw SQL, a system job) shows none rather than another organization's public id."""
    from sqlalchemy import select

    target = target_table.alias()
    found = target.c.id == table.c[column]
    if column != "organization_id" and "organization_id" in target.c and "organization_id" in table.c:
        found = found & (target.c.organization_id == table.c.organization_id)
    return column_property(select(target.c[public_column]).where(found).correlate_except(target).scalar_subquery())


def _map(model: type["Model"]) -> None:
    from bast.models.ids import reference_attribute

    info = model.__bast__
    table = model.__table__
    properties: dict[str, Any] = {}
    # Each reference to a model with a public id is output as that public id, whether or not this model has one
    # (a model without one still never shows another model's primary key).
    references: dict[str, tuple[Any, str]] = {}
    for relation in info.relations.values():
        target = relation.target
        if relation.kind == "belongs_to" and target is not None and target.__bast__.public_id is not None:
            assert relation.column is not None
            references[relation.column] = (target.__table__, target.__bast__.public_id)
    organization = models.get("Organization")
    if info.tenant and organization is not None and organization.__bast__.public_id is not None:
        references["organization_id"] = (organization.__table__, organization.__bast__.public_id)
    for column, (target_table, public_column) in references.items():
        attribute = reference_attribute(column)
        properties[attribute] = _public_reference(table, column, target_table, public_column)
        info.public_references[column] = attribute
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
    _built.append(model)
