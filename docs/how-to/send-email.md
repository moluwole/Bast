# Send an email

Your code calls `bast.mail.send`. Configuration decides which provider delivers it. This page sends a
message from an action, points the app at an SMTP server, and checks that the message went out. It
covers outgoing mail only: Bast cannot receive mail.

## Before you start

- An app with the `mail` feature on:

    ```python
    # config/app.py
    features = ["database", "auth", "mail"]
    ```

- For real delivery, an SMTP server or an account with Mailgun, Resend or SES, and a from address that
  provider accepts.

## Steps

1. **Send from an action:**

    ```python
    # actions/share.py
    from bast import Action, Context
    from bast.mail import send

    from models.notes import Note


    class ShareNote(Action):
        """Email a note to someone."""

        policy = "notes.share"

        async def handle(self, ctx: Context, note: Note, email: str) -> dict[str, bool]:
            await send(email, f"Note: {note.title}", note.body or "(empty)")
            return {"sent": True}
    ```

    `send(to, subject, text)` takes one address or a list. Add `html="<p>..</p>"` for an HTML body (a
    message needs a text body, an HTML body or both), and `cc`, `bcc`, `reply_to`, `attachments`,
    `headers`, `mailer` and `sender` as needed. [The mail feature](../features/mail.md#sending) lists
    each.

    Inside an action, `send` returns at once and the message goes out after the action commits: never
    for an action that rolled back, and never while it holds a database transaction. Outside an action
    it goes out immediately.

2. **See it without a provider.** The default mailer is `console`. It delivers nothing: it records the
   message and logs the recipient and subject, never the body. Bast installs no log handler, so turn on
   INFO logging to see it: put `import logging` and `logging.basicConfig(level=logging.INFO)` at the top
   of `app.py`, before `Bast(...)` is built (a full setup is in
   [Logging and health checks](../deployment/observability.md#configure-logging)). Then:

    ```text
    WARNING:bast.mail:Mail is not being delivered: the console mail transport only records messages (configure a real transport, e.g. MAIL_MAILER=smtp, to send them)
    INFO:bast.mail:Mail to ada@example.com: Welcome
    ```

3. **Choose a real mailer** in `.env` (or the environment). For SMTP:

    ```sh
    # .env
    MAIL_MAILER=smtp
    MAIL_HOST=smtp.example.com
    MAIL_PORT=587
    MAIL_USERNAME=shop
    MAIL_PASSWORD=change-me
    MAIL_FROM_ADDRESS=Shop <shop@example.com>
    ```

    `MAIL_PORT` defaults to 587. SMTP uses implicit TLS on port 465, STARTTLS whenever the server
    offers it, and refuses to send credentials over a connection with no TLS. For Mailgun, Resend and
    SES, set `MAIL_MAILER` to `mailgun`, `resend` or `ses` with their settings, and install the extra
    (`pip install "Bast[mailgun]"`, `[resend]`, `[ses]`); the settings are in
    [the mail feature](../features/mail.md#mailers). For several mailers or a failover, use
    `config/mail.py`.

4. **Start the app.** A missing setting stops it, naming what to add:

    ```text
    MAIL_MAILER=smtp needs MAIL_HOST (set it in the environment or .env)
    MAIL_MAILER=smtp needs MAIL_FROM_ADDRESS (set it in the environment or .env)
    ```

5. **Decide how delivery runs.** With `jobs` off, the message is delivered inside the request, after
   the commit. With `jobs` on, it is encrypted with `APP_KEY` (at least 32 bytes), queued on the
   `mail` queue, and a worker delivers and retries it. `panther worker` serves the `default` and `mail` queues. Passing `--queue` replaces both, so
   `--queue default` alone leaves mail unsent. See [Run a background job](background-job.md).

## Verify

Call the action and read what arrives. To check delivery without a provider, point the app at a local
catcher. This was run against a small SMTP server on `127.0.0.1:1025`, with `MAIL_MAILER=smtp`,
`MAIL_HOST=127.0.0.1`, `MAIL_PORT=1025` and a from address; it received:

```text
mail from:<shop@example.com>
rcpt to:<ada@example.com>
From: Shop <shop@example.com>
To: ada@example.com
Subject: Welcome
Content-Type: text/plain; charset="utf-8"

Hello Ada
```

With a real provider, send to yourself and check the inbox and spam folder.

## What happens when delivery fails

- **Without `jobs`:** the failure is logged after the commit and the request still succeeds, because the
  action already committed. For example, `RetryableMailError: SMTP connection failed: ConnectionRefusedError`.
  Nothing retries. Turn on `jobs` if mail must survive an outage.
- **With `jobs`:** a retryable failure (a network error, a timeout, HTTP 429 or 5xx, an SMTP 4xx reply) is
  retried with backoff, up to 5 retries starting at 30 seconds. A permanent failure (a refused
  recipient, bad credentials) is parked at once; `panther jobs:failed` lists it.
- A bad address, a line break in a header or no body raises `InvalidInput` at `send`, before anything is
  sent. An unknown mailer name raises `ConfigurationError`.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| Nothing is delivered and the log says `Mail is not being delivered` | `MAIL_MAILER` is still `console`. Set it |
| `MAIL_MAILER=smtp needs MAIL_HOST` or `needs MAIL_FROM_ADDRESS` | Set the named variable |
| `SMTP connection failed: ConnectionRefusedError` | Wrong host or port, or a firewall |
| `Unknown mailer 'x' (defined: ...)` | `send(..., mailer="x")` names a mailer that is not configured |
| Mail never leaves with `jobs` on | No worker is running, or it does not read the `mail` queue |
| The provider refuses the sender | The from address is not one the provider has verified |

## Related

- [The mail feature](../features/mail.md)
- [Write a mail transport](mail-transport.md), for a provider Bast does not support
- [Testing jobs, mail and storage](../testing/jobs-mail-storage.md#mail)
- [Run a background job](background-job.md)
