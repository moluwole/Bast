"""Planted: read as `bast.search.indexing`, which may import SQLAlchemy and the database layer."""


def engine() -> object:
    import sqlalchemy

    import bast.database

    return (sqlalchemy, bast.database)
