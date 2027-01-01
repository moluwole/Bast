"""Planted: read as `bast.search.results`, named on no list, importing SQLAlchemy, Alembic and the database layer."""


def engine() -> object:
    import alembic
    import sqlalchemy

    import bast.database

    return (alembic, sqlalchemy, bast.database)
