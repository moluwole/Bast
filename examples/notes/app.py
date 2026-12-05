"""The application: `panther run` serves `app`.

Features (database, auth, ...) are chosen in config/app.py. Every .py file in the packages listed
below is imported at start-up, so models, policies and actions you add there need no registration.
"""

from bast import Bast, Settings
from bast.mail import register_transport

from mailers.outbox import make_file_transport

# The mailers are built when the app is, so register the transport first.
register_transport("outbox", make_file_transport)


def create_app(settings: Settings | None = None) -> Bast:
    """The app. `settings` default to the environment and .env; tests pass their own."""
    return Bast(modules=["models", "policies", "actions"], settings=settings)


app = create_app()
