# Mail

The `mail` feature gives you **outgoing mail** through named mailers: Bast's own invitations and
password resets, and `bast.mail.send` for your own messages. Your code never names a provider;
configuration does. Use it when your app must email people. It cannot receive mail.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "mail"]
```

Needs: nothing to start. `MAIL_MAILER` defaults to `console`, which records messages and logs
their recipients and subject (never the body) and delivers nothing. Real delivery needs a mailer
([below](#mailers)) and a from address. With `jobs` on as well, it needs `APP_KEY` (at least 32 bytes):
queued mail is signed and encrypted with it (see [Retries](#retries-jobs-and-the-mail-queue)).

## A basic example

<!-- skip: next "needs a built app with the mail feature on" -->
```python
from bast.mail import send

await send("ada@example.com", "Welcome", "Hello Ada")
```

With the default console mailer this logs `Mail to ada@example.com: Welcome` at INFO on the
`bast.mail` logger (Bast installs no log handler, and Python's default shows only warnings: add
`logging.basicConfig(level=logging.INFO)` to see it), and on the first message a warning that mail is
not being delivered. To deliver, name a real mailer in the environment:

```sh
pip install -e ".[sqlite,auth]"          # SMTP needs no extra
export MAIL_MAILER=smtp
export MAIL_HOST=smtp.example.com
export MAIL_FROM_ADDRESS=shop@example.com
export MAIL_USERNAME=shop MAIL_PASSWORD=change-me
```

## Sending

```python
from bast.mail import Attachment, send

await send("ada@example.com", "Welcome", "Hello Ada")
await send(
    ["a@example.com", "b@example.com"],
    "Your receipt",
    "Thanks for your order.",             # the text body; html="<p>..</p>" for an HTML one, or both
    html="<p>Thanks for your order.</p>",
    cc=["accounts@example.com"], bcc=[], reply_to=["help@example.com"],
    attachments=[Attachment("receipt.pdf", pdf_bytes, "application/pdf")],
    headers={"X-Order": "1042"}, tags={"campaign": "receipts"},   # tags: provider metadata, may be ignored
    mailer="billing",                      # a named mailer; the default (MAIL_MAILER) without it
    sender="Shop <orders@example.com>",    # overrides the mailer's from address
)
```

A message needs a recipient and at least one body. `send` raises `InvalidInput` (naming the field,
never the value) for a bad address, a line break in a header or no body, and `ConfigurationError`
for an unknown mailer; both before anything is sent. Inside an action `send` returns at once and the
message goes out once the action commits: never for a rolled-back action, never while it holds a
database transaction. Outside an action it goes out now.

An attachment's content type is a media type such as `application/pdf` or `text/plain; charset=utf-8`.
Spaces or tabs around it or around a `;`, and one trailing `;`, are accepted, and the message keeps it in
one form (`" text/plain;\tcharset=utf-8;"` becomes `text/plain; charset=utf-8`), which every transport
sends. Its parameters (a `charset`, say) reach the attachment's part in SMTP and SES mail. Anything else
(a line break, no subtype, a parameter without a value, the same parameter twice, more than 1024
characters) is `InvalidInput`.

The errors, as raised: an unknown mailer is `ConfigurationError: Unknown mailer
'nope' (defined: memory)`; no body is `InvalidInput: A message needs a text or an html body`; a bad
address is `InvalidInput: A recipient is not a valid address`.

### Bodies from templates

With the [`views` feature](views.md) on, `send` can render its bodies from your templates:

```python
await send("ada@example.com", "Welcome", template="mail/welcome", context={"name": "Ada"})
```

`templates/mail/welcome.html` becomes the HTML body, escaped like every page (so a name with `<` in it shows
as text), and `templates/mail/welcome.txt`, if it exists, the text body, which is not escaped. Give a
`template` or a body and `html`, not both (`InvalidInput`). Without `views`, `template=` is a
`ConfigurationError`. The templates are rendered when `send` is called, inside the action, so a template
error fails the action.

## How it works

`send` builds a message and checks it. Inside an action it emits an internal [event](events.md) that
runs after the commit (that is why a rolled-back action never sends). What the handler does then
depends on `jobs`:

- **`jobs` off:** the message is delivered after the commit, in a background task, so the response
  does not wait on the provider. The memory and console transports, which wait on nothing, deliver
  before the action returns.
- **`jobs` on:** the message is sealed (encrypted) and queued as a `mail.send` job on the `mail`
  queue, and a worker delivers it ([Retries](#retries-jobs-and-the-mail-queue)).

A **mailer** is a transport (the thing that talks to a provider) plus its default from address.

## Mailers

A mailer is a transport plus its default from address. Without `config/mail.py`, `MAIL_MAILER`
names one built-in transport, configured from the environment:

| `MAIL_MAILER` | Needs | Optional |
|---|---|---|
| `console` (default) | nothing | |
| `memory` | nothing (keeps messages for tests) | |
| `smtp` | `MAIL_HOST`, `MAIL_FROM_ADDRESS` | `MAIL_PORT` (587), `MAIL_USERNAME`, `MAIL_PASSWORD` |
| `mailgun` | `MAILGUN_DOMAIN`, `MAILGUN_SECRET`, `MAIL_FROM_ADDRESS`; `pip install "Bast[mailgun]"` | `MAILGUN_ENDPOINT` (`https://api.mailgun.net`; the EU is `https://api.eu.mailgun.net`) |
| `resend` | `RESEND_KEY`, `MAIL_FROM_ADDRESS`; `pip install "Bast[resend]"` | |
| `ses` | `SES_REGION`, `MAIL_FROM_ADDRESS`; `pip install "Bast[ses]"`; credentials: `SES_KEY` + `SES_SECRET` (both), or AWS's credential chain (see below) | `SES_PROFILE` (an `~/.aws` profile for the chain) |

`MAIL_FROM_ADDRESS` is the default from address. A delivering mailer with no from address, a
from address that is not an address (`shop@example.com` or `Shop <shop@example.com>`; checked by
the same rule as every recipient), a missing credential or a missing extra stops startup with a
message naming what to set or install. An empty value counts as unset.

For several mailers, a custom one, or per-mailer options, add `config/mail.py`. It defines
`mailers`, a dict of name to options; `transport` is required, `from` is that mailer's from address
(else `MAIL_FROM_ADDRESS`), and the rest are the transport's options. `MAIL_MAILER` then names the
default among them.

```python
# config/mail.py
from bast.settings import get_settings

settings = get_settings()   # the environment and .env (os.environ alone would miss .env)

# Pass the SecretStr settings as they are: a missing required one is a startup error naming it.
mailers = {
    "console": {"transport": "console"},
    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": settings.mailgun_secret,
                "from": "Shop <shop@example.com>"},
    "smtp": {"transport": "smtp", "host": "smtp.example.com", "port": 587,
             "username": "shop", "password": settings.mail_password, "from": "shop@example.com"},
    "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},   # try mailgun, then smtp, each from its own address
}
```

Options by transport (each also takes `timeout`, in seconds, default 30, except `console`, `memory` and `failover`):

| Transport | Options |
|---|---|
| `console`, `memory` | none |
| `smtp` | `host` (required), `port` (587), `username`, `password` |
| `mailgun` | `domain`, `secret` (required), `endpoint` |
| `resend` | `key` (required), `endpoint` |
| `ses` | `region` (required); `key` and `secret` (both or neither), `token` (a session token), `profile` (with neither key nor secret), `endpoint` |
| `failover` | `mailers`: the list of mailer names to try, in order |

An `endpoint` (and `MAILGUN_ENDPOINT`) must be an `https://` URL; plain `http://` is accepted only
for this machine (`localhost`, `127.0.0.0/8`, `::1`: a local fake), and anything else stops startup,
since the API key or signature would travel in the clear.

SMTP uses implicit TLS on port 465, STARTTLS whenever the server offers it, and refuses to send
credentials over a connection without TLS. SES is called through the SES v2 API over `httpx`;
signing is Bast's own, and aiobotocore is used only to find AWS credentials (when no static keys are
given). Mailgun and Resend need only `httpx`.

SES credentials: with `SES_KEY` and `SES_SECRET` (a mailer's `key` and `secret`) Bast signs with
those. With neither, it reads AWS's standard credential chain through aiobotocore (installed by
`Bast[ses]`): the `AWS_ACCESS_KEY_ID` family of environment variables, the `~/.aws` profile named
by `SES_PROFILE` (a mailer's `profile`; else `AWS_PROFILE` or `default`), SSO, web-identity roles
(IRSA) and the EC2, ECS or Lambda role. Credentials that expire (roles, SSO) are re-read when they
near expiry, so a long-running app keeps signing with current ones; nothing is cached beyond what
aiobotocore itself refreshes. Precedence: static keys, then `SES_PROFILE` (botocore then ignores
the `AWS_*` key variables for that profile), then the default chain; a profile together with static
keys stops startup. Like the HTTP clients, the SES transport is used from one event loop at a time.
If the chain finds nothing at send time (a metadata lookup that failed quietly) the send is
retryable, not permanent. At startup Bast resolves the chain once and refuses to start,
naming `SES_KEY`/`SES_SECRET` or an AWS profile or role, if it finds nothing; that check gives up
after 10 seconds, so an instance-metadata lookup that stalls off AWS cannot hang startup. Secret
keys and session tokens never appear in an error, a log line or a `repr` (an access key ID may, when
SES quotes it: it identifies the key and is not a secret).

A `failover` mailer tries each
listed mailer in turn and moves on after any failure; if all fail, the error is retryable when any
failure was retryable, else permanent. Each member sends from its own mailer's address (its `from`,
else `MAIL_FROM_ADDRESS`), since a backup provider would refuse the first one's verified sender; a
message's own `sender` overrides that for every member. The failover's own `from` (else
`MAIL_FROM_ADDRESS`) is only a fallback for a member without one, so a failover whose members all
have a `from`, as in the example above, needs no `MAIL_FROM_ADDRESS`. A failover that names itself,
an unknown mailer or forms a cycle stops startup.

## Retries: jobs and the `mail` queue

Without the `jobs` feature, mail sent from an action is delivered after the commit in a background
task of the same process: the response does not wait on the provider, and a failed send is logged
(recipient count and subject, never the body), not raised. At most 256 deliveries run in the background
at once (`MAX_BACKGROUND_DELIVERIES`); past that a delivery waits inside its request (logged as a
warning), so none is dropped, but such a request is slow again, and its timing again tells a known reset
address from an unknown one. Each pending delivery holds its message, attachments included, in memory.
On shutdown the app waits up to 10 seconds for those still running; those it does not wait for, and those
of a process that is killed, are lost. `await bast.mail.flush()` waits for them (a test that sends through a transport of its own needs
it before it looks). `send` outside any action still delivers at once and raises a failure. With `jobs` on, every message is queued as a `mail.send` job on the `mail` queue and a
worker sends it, so the request never waits on a provider, and a failure is retried with backoff
(up to 5 retries, starting at 30 seconds). `panther worker` serves `default` and `mail` unless you
pass `--queue`, which replaces both: `panther worker --queue default` leaves mail unsent, and
`panther worker --queue mail` runs a worker for mail alone. Nothing sends queued mail but a worker.
In a test or script on `QUEUE_DRIVER=memory`, `run_pending()` runs only the `default` queue: pass
`run_pending(queues=("default", "mail"))` to send the mail too
([Tests and scripts](jobs.md#tests-and-scripts)).

A failure is either:

- **Retryable**: a network error, a timeout, HTTP 429 or 5xx, an SMTP 4xx reply (greylisting
  included). The job is tried again, and a failover mailer moves on to the next mailer.
- **Permanent**: a refused recipient or sender, bad credentials, any other HTTP 4xx, an SMTP 5xx
  reply. The job is parked at once, with no retries; `panther jobs:failed` lists it.

**Sent once, and not late.** Every attempt of one mail job carries the same idempotency key,
`bast-mail-<job id>` (`bast.mail.idempotency_key()`). Resend gets it as the `Idempotency-Key` header and keeps it
for 24 hours, so a retry after a timeout that Resend had in fact accepted does not send the mail twice.
A mail job that a worker takes more than `MAIL_JOB_MAX_AGE` seconds (a day by default) after it was
queued is not sent: it is parked as `failed`, error `MailExpired`, and logged. `panther jobs:retry`
does not revive it, since the time it was queued is signed and kept: send the mail again, or raise
`MAIL_JOB_MAX_AGE` above its age, then retry it. That covers a long
outage, a late `panther jobs:retry`, and a captured job pushed into Redis again by someone who can
write to it: the time it was queued is signed, so such a replay goes to the same recipients and only
within that window, and Resend, with the default window, drops it as a repeat.

A message whose attachments total more than 10 MiB (`MAX_QUEUED_ATTACHMENT_BYTES`) is refused with
`InvalidInput` when `jobs` is on, because it travels base64-encoded in the job. Sent directly, Bast
sets no cap (the provider has its own). If Redis is down at the moment a committed action queues
its mail, the failure is logged and the mail is lost, as for any job.

What is never logged: a body, an attachment, an API key, a password, a secret access key or
session token, a URL holding credentials, or a raw response body. An AWS access key ID can appear
when SES echoes it in an error: it is an identifier, not a secret. A log line holds at most the recipients and the subject, and an HTTP
provider's failure line names the provider, the HTTP status and the provider's error code. It can also carry a short excerpt
of the provider's own JSON error text, capped at 200 characters with known keys and secrets masked.

Three things to know about queued mail. Mail jobs are not audited (`mutates = False`): sending mail
changes no data, the action that sent it is audited, and an audit row would store reset tokens.
The queued message is encrypted: the job's inputs are the mailer's name and the message (body,
addresses, attachments) as AES-256-GCM ciphertext under a key derived from `APP_KEY`, so someone who
can read Redis cannot read a reset token or a body, and a parked mail job keeps only ciphertext. A
ciphertext that does not decrypt parks the job at once, with no retries. And so `mail` with `jobs`
needs `APP_KEY` (at least 32 bytes; `panther generate:key`) and `Bast[jobs]` (which installs
`cryptography`): startup stops without them. A planned rotation does not strand queued mail: a message sealed with a
previous or staged key still opens, and `panther key:reseal` seals waiting messages again with
`APP_KEY`. Only a leaked key leaves it unreadable, until you review the job with `panther jobs:reseal`
(which asks for the old key). See [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

## Writing a transport

A transport is one small class (`bast.mail.Transport`): `async send(message, *, sender) -> Sent`
and `async close()`. It returns `Sent(provider_id=...)` on success and raises
`RetryableMailError` or `PermanentMailError` for a failure, never a return value.

```sh
panther create:mailer Postmark
```

writes `mailers/postmark.py`, a `PostmarkTransport` and a `make_postmark_transport(options)`
factory, and `tests/test_postmark_mailer.py` (plus an empty `tests/__init__.py` when there is none,
so plain `pytest` can import `mailers`). The generated transport records messages in memory,
so its test passes as generated; replace the marked TODO in `send` with the provider calls and
keep the test passing. The generated test needs `pytest` and `pytest-asyncio` in the project. The test is a subclass of `bast.mail.testing.TransportContract`, the same
suite the built-in transports pass: it checks every part of a message is delivered, that the two
failure kinds raise the right errors, that the message is not mutated, that ten concurrent sends
work, and that `close` can be called twice. It needs a fake backend for your provider (the
`make_transport`, `make_failing_transport`, `delivered` and `delivered_senders` hooks).
`create:mailer` never overwrites a file, and refuses the built-in names.

To use it, make the name available and name it in `config/mail.py` (`"transport": "postmark"`):

- in your app: `register_transport("postmark", make_postmark_transport)`
  (`from bast.mail import register_transport`), before `Bast(...)` is created: the mailers are built,
  and their transports looked up by name, when the app is; or
- from a package: declare an entry point in the group `bast.mail.transports` in its
  `pyproject.toml`, and installing the package makes the name available with no change to the app:

  ```toml
  [project.entry-points."bast.mail.transports"]
  postmark = "bast_mail_postmark:make_postmark_transport"
  ```

Names resolve in that order: registered, built-in, entry point. An entry point never replaces a
built-in name (a package cannot take over `smtp`); `register_transport` can, since it is your own
code. A transport must work from any event loop, one after another (the app's, a worker's). A
provider that deduplicates requests can read `bast.mail.idempotency_key()` in `send`: the same key on
every attempt of one queued mail, `None` for mail sent directly. A failover passes it to each member
it tries: if a Resend member accepts a request that then times out and the next member (SMTP, say)
delivers, the recipient gets the mail twice; the key deduplicates per provider only.
The step-by-step version is [Write a mail transport](../how-to/mail-transport.md).

## Password reset and unmailable addresses

Mail checks every address by one rule, and the `Email` input type used by registration and
invitations uses it too, so every address Bast accepts can be mailed. See the password reset note
under [`auth`](auth.md#password-reset).

## Security considerations

- **Secrets stay out of logs and errors**: bodies, attachments, keys, passwords and URLs with
  credentials are never logged (see above). The console mailer logs only recipients and subject.
- **Queued mail is encrypted and signed** with a key derived from `APP_KEY`; keep Redis private
  anyway. A planned rotation keeps queued mail readable (the old key goes in `APP_KEY_PREVIOUS`); a leaked key does
  not: see [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).
- **Provider endpoints must be `https`**, so keys and signatures do not travel in the clear. Plain
  `http` is allowed only to this machine, for a local fake.
- **SMTP never sends credentials without TLS.**
- **Headers and addresses are checked.** A line break in a header or a malformed address is refused
  (`InvalidInput`), which stops header injection. Never build the `sender` or a header from
  client input without your own check.
- **Reset and invitation tokens travel by mail**, in the body. Anyone with the mailbox can use
  them: they last one hour and seven days, and are single use.
- **Password reset answers are identical** for a known and an unknown address, and the response does
  not wait on the provider, except past 256 deliveries running at once (see [auth](auth.md#password-reset)).
- **A captured mail job can be replayed** by someone who can write to Redis: to the same recipients,
  with the same content, within `MAIL_JOB_MAX_AGE` of when it was queued. SMTP, SES, Mailgun and your
  own transports deliver such a replay again. Resend drops it as a repeat for 24 hours after the first
  send, so with the default window it is never delivered twice; raise `MAIL_JOB_MAX_AGE` above `86400`
  and a replay after that day is delivered. The age is measured by the worker's clock against the web
  host's: keep their clocks in step (as jobs already need). Keep Redis private.
- **Attachment content types are checked**: a parameter holding an RFC 2047 encoded word (`=?`) is
  refused, since it would decode into a part header, and a `name` or `filename*` parameter is dropped,
  so the attachment's checked filename is the only name a recipient sees.

## Limitations

- Outgoing only: no receiving, no bounce or delivery tracking, no templates (build the body yourself),
  no unsubscribe handling.
- No batching or per-recipient personalization in `send`: one call, one message.
- Queued mail holds at most 10 MiB of attachments (`MAX_QUEUED_ATTACHMENT_BYTES`); sent directly there is
  no Bast cap.
- Without `jobs`, a failed send after the commit is only logged: nothing retries it, and a delivery
  still running when the process is killed (or 10 seconds into shutdown) is lost.
- With `jobs`, a mail not sent within `MAIL_JOB_MAX_AGE` of being queued is parked, not sent.
- A failover tries mailers in order and cannot spread load.
- `tags` are passed to providers that support them and ignored by the rest.
- The SES transport is used from one event loop at a time.

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `Mail is not enabled: add 'mail' to features in config/app.py` | `send` | `mail` is off |
| `Unknown mailer 'nope' (defined: memory)` | `send` | the `mailer=` name is not defined |
| `A message needs a text or an html body` | `send` (`InvalidInput`) | pass a body or `html=` |
| `A recipient is not a valid address` | `send` (`InvalidInput`) | fix the address |
| `send(template=...) needs the 'views' feature: add it to features in config/app.py` | `send` | turn `views` on, or pass the bodies |
| `Attachments total N bytes; a message queued as a job holds at most 10485760 (10 MiB)` | `send` with `jobs` | send fewer or smaller attachments |
| `MAIL_MAILER=smtp needs MAIL_HOST, MAIL_FROM_ADDRESS (set them in the environment or .env)` | start-up | set what it names |
| `MAIL_MAILER=NAME is not a built-in mailer (console, memory, smtp, mailgun, resend, ses): define it in config/mail.py` | start-up | define the mailer in `config/mail.py` |
| `MAIL_MAILER=NAME names no mailer in config/mail.py (defined: ...): set MAIL_MAILER to one of them` | start-up | `MAIL_MAILER` must name a mailer in the file |
| `config/mail.py: mailer 'NAME' needs a 'transport' name, such as "smtp"` | start-up | add `transport` |
| `config/mail.py: mailer 'NAME' has no sender: add 'from' to it, or set MAIL_FROM_ADDRESS` | start-up | give a from address |
| `The 'NAME' mailer has no from address: set MAIL_FROM_ADDRESS or 'from' in config/mail.py` | send | a delivering mailer without a sender |
| `MAILGUN_ENDPOINT must be an https URL (plain http only to localhost, 127.0.0.1 or ::1): the API key would travel in the clear` | start-up | use `https` |
| `'mail' with 'jobs' needs APP_KEY: queued mail is signed and encrypted with it ...` | start-up | `panther generate:key` |
| `'mail' with 'jobs' needs an APP_KEY of at least 32 bytes ...` | start-up | use a longer key |
| `'mail' with 'jobs' needs: pip install 'Bast[jobs]' (it encrypts queued mail with cryptography)` | start-up | install the extra |
| `Could not send mail 'SUBJECT' to N recipient(s)` (log, with traceback) | after the commit | delivery failed; with `jobs` off nothing retries it |
| `MailExpired` (parked job's error) | worker | the mail was queued more than `MAIL_JOB_MAX_AGE` seconds before a worker took it: not sent. Send it again if it is still wanted |
| queued mail never arrives | with `jobs` | no worker serves the `mail` queue: `panther worker` (no `--queue`) or `--queue mail` |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `MAIL_MAILER` | `console` | the default mailer |
| `MAIL_FROM_ADDRESS` | none | the default from address |
| `MAIL_HOST`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD` | none, `587`, none, none | SMTP |
| `MAILGUN_DOMAIN`, `MAILGUN_SECRET`, `MAILGUN_ENDPOINT` | none, none, `https://api.mailgun.net` | Mailgun |
| `RESEND_KEY` | none | Resend |
| `SES_REGION`, `SES_KEY`, `SES_SECRET`, `SES_PROFILE` | none | SES |
| `APP_KEY` | none | with `jobs`: signs and encrypts queued mail; at least 32 bytes |
| `MAIL_JOB_MAX_AGE` | `86400` | with `jobs`: seconds after it was queued that a mail may still be sent; at least `3600` |

## Related

- Reference: [`bast.mail`](../reference/mail.md), [settings](../reference/settings.md).
- Guides: [send an email](../how-to/send-email.md), [write a mail transport](../how-to/mail-transport.md),
  [test jobs, mail and storage](../testing/jobs-mail-storage.md).
- Concepts: [jobs](jobs.md), [events](events.md), [auth](auth.md) (password reset),
  [organizations](organizations.md) (invitations).
