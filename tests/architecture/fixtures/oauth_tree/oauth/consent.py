"""Planted: read as `bast.oauth.consent`, importing SQLAlchemy and Starlette."""


def engines() -> object:
    import sqlalchemy
    import starlette

    return (sqlalchemy, starlette)
