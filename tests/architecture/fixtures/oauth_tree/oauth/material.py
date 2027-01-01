"""Planted: read as `bast.oauth.material`, importing SQLAlchemy and Starlette."""


def engines() -> object:
    import sqlalchemy
    import starlette

    return (sqlalchemy, starlette)
