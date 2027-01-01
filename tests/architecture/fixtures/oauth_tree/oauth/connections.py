"""Planted: read as `bast.oauth.connections`, importing SQLAlchemy and Starlette."""


def engines() -> object:
    import sqlalchemy
    import starlette

    return (sqlalchemy, starlette)
