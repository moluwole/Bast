"""Imports d at module level (d imports e back only for type checking), and sqlalchemy lazily."""

from tests.architecture.fixtures.sample import d


class Marker:
    from tests.architecture.fixtures.sample import a as class_body  # runs at import: module level

    def engine(self) -> object:
        import sqlalchemy

        return (sqlalchemy, d)
