"""The shop's mailers (see docs/modules.md, "Mailers"). `MAIL_MAILER` names the default; it is
`console` unless set, so the shop sends nothing until you point it at a real provider.

To deliver, add a mailer with a `from` address, install its extra (`pip install "Bast[mailgun]"`)
and set `MAIL_MAILER` to its name. Failover tries the mailers in order, so a provider outage does not
lose mail; each sends from its own `from`, so this needs no `MAIL_FROM_ADDRESS`:

    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": os.environ["MAILGUN_SECRET"],
                "from": "Shop <shop@example.com>"},
    "smtp": {"transport": "smtp", "host": "smtp.example.com", "username": "shop",
             "password": os.environ["SMTP_PASSWORD"], "from": "shop@example.com"},
    "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},   # then MAIL_MAILER=main
"""

mailers = {
    "console": {"transport": "console"},
    "memory": {"transport": "memory"},  # the shop's tests set MAIL_MAILER=memory
}
