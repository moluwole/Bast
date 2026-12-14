"""Planted: read as `bast.search.database`, which may import SQLAlchemy and the database layer."""


def engine() -> object:
    import sqlalchemy

    import bast.database

    return (sqlalchemy, bast.database)
