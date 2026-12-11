"""The realtime shop as a real server would load it: `create_app()` builds it from the environment
(DATABASE_URL, APP_KEY, REALTIME_BROKER, ...). Used by tests/realtime/test_granian.py, which runs it under Granian."""

from bast import Bast, Settings

FEATURES = ("database", "auth", "organizations", "audit", "realtime")


def create_app() -> Bast:
    return Bast(modules=["tests.apps.realtimeshop"], features=FEATURES, settings=Settings())
