"""The application: `panther run` serves `app`. Every .py file in the packages listed below is
imported at start-up, so models, policies and actions need no registration."""

from bast import Bast, Settings


def create_app(settings: Settings | None = None) -> Bast:
    """The app. `settings` default to the environment and .env; tests pass their own."""
    return Bast(modules=["models", "policies", "actions"], settings=settings)


app = create_app()
