"""The notes app's mailers. `MAIL_MAILER` names the default one."""

from typing import Any

from bast.settings import get_settings

settings = get_settings()

mailers: dict[str, dict[str, Any]] = {
    "console": {"transport": "console"},  # records messages and logs their recipients and subject
    "memory": {"transport": "memory"},  # keeps messages for tests
    # The development transport in mailers/outbox.py: one file per message in outbox/.
    "outbox": {"transport": "outbox", "directory": "outbox", "from": "Notes <notes@example.com>"},
}

# --8<-- [start:smtp]
if settings.mail_host:  # production: set MAIL_HOST, MAIL_FROM_ADDRESS and MAIL_MAILER=smtp
    mailers["smtp"] = {
        "transport": "smtp",
        "host": settings.mail_host,
        "port": settings.mail_port,
        "username": settings.mail_username,
        "password": settings.mail_password,
    }
# --8<-- [end:smtp]
