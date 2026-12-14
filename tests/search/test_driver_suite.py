"""The driver test suite (`bast.testing.search.DriverSuite`) run against both of Bast's own backends."""

from bast.testing.search import DriverSuite


class TestDatabaseDriver(DriverSuite):
    backend = "database"


class TestMemoryDriver(DriverSuite):
    backend = "memory"
