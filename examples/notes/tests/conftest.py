"""Test setup. The `bast.testing.pytest` plugin gives each test a fresh app built by `create_app` in
app.py, with a throwaway database, memory queue and mail, and these fixtures: `client`, `mail`,
`jobs`, `storage` and `events`. It does not read your .env.

The variables below are set before anything is imported, because app.py builds `app = create_app()`
when it is imported and that must not need your real .env. They are assigned, not defaulted, so one
exported in your shell cannot point the tests at a real database.
"""

import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["APP_KEY"] = "test-key-for-the-notes-tests-at-least-32-bytes"
os.environ["QUEUE_DRIVER"] = "memory"
os.environ["MAIL_MAILER"] = "memory"
os.environ["APP_ENV"] = "test"  # a test suite: the sign-in protections check is for deployed apps

pytest_plugins = ["bast.testing.pytest"]
