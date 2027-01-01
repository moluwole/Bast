"""Planted: read as `bast.oauth.accounts`, importing SQLAlchemy and Starlette."""


def engines() -> object:
    import sqlalchemy
    import starlette

    return (sqlalchemy, starlette)
