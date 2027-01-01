"""Planted: read as `bast.search.migration`, which may import Alembic, but not SQLAlchemy nor the database layer."""


def engine() -> object:
    import alembic
    import sqlalchemy

    import bast.database

    return (alembic, sqlalchemy, bast.database)
