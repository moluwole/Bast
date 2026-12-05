"""The shop's mailers (see docs/features/mail.md, "Mailers"). `MAIL_MAILER` names the default; it is
`console` unless set, so the shop sends nothing until you point it at a real provider.

To deliver, add a mailer with a `from` address, install its extra (`pip install "Bast[mailgun]"`)
and set `MAIL_MAILER` to its name. Failover tries the mailers in order, so a provider outage does not
lose mail; each sends from its own `from`, so this needs no `MAIL_FROM_ADDRESS`. Read credentials
with `settings = bast.settings.get_settings()` (the environment and `.env`; `os.environ` alone
would miss `.env`), and pass the `SecretStr` settings as they are (a missing one is a startup error
naming it):

    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": settings.mailgun_secret,
                "from": "Shop <shop@example.com>"},
    "smtp": {"transport": "smtp", "host": "smtp.example.com", "username": "shop",
             "password": settings.mail_password, "from": "shop@example.com"},
    "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},   # then MAIL_MAILER=main
"""

mailers = {
    "console": {"transport": "console"},
    "memory": {"transport": "memory"},  # the shop's tests set MAIL_MAILER=memory
}
