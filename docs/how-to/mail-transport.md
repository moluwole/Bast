# Write a mail transport

Bast sends mail through SMTP, Mailgun, Resend and SES. For another provider, you write a transport: one
small class that turns a message into a call to that provider. This page writes one for Postmark,
tests it with Bast's own transport test suite, and wires it into an app.

## Before you start

- An app with the `mail` feature on.
- The provider's API documentation: its endpoint, authentication and how it reports errors. The Postmark
  calls below follow Postmark's documented `POST /email` API. They were run against a stand-in
  server and a mock, not against Postmark itself, so check them against the provider's current
  documentation.
- `pytest` and `pytest-asyncio` in the project, for the test.

## The contract

A transport has two methods:

- `async send(message, *, sender) -> Sent` delivers one `Message` from the already resolved `sender`
  address. It returns `Sent(provider_id=...)` on success.
- `async close()` releases connections. It must be safe to call twice.

A failure is an exception, never a return value:

- `RetryableMailError`: it may pass on a retry (a network error, a timeout, HTTP 429 or 5xx). A queued
  mail job retries, and a `failover` mailer tries its next mailer.
- `PermanentMailError`: a retry cannot help (a refused recipient, bad credentials, any other 4xx). A
  queued mail job is parked at once.

Never put a message body, an attachment, an API key or a URL with credentials in an error message or a
log line.

## Steps

1. **Generate the starting files:**

    ```sh
    panther create:mailer Postmark
    ```

    This writes `mailers/postmark.py`, with a `PostmarkTransport` that records messages in memory and a
    `make_postmark_transport(options)` factory, and `tests/test_postmark_mailer.py`, which runs the
    transport test suite against it. It also writes an empty `tests/__init__.py` if there is none. It
    never overwrites a file, and refuses the built-in names. The generated test passes as generated.

2. **Write the transport.** Replace the in-memory record with the provider call:

    ```python
    # mailers/postmark.py
    import base64
    from collections.abc import Mapping
    from typing import Any

    import httpx

    from bast.errors import ConfigurationError
    from bast.mail import Message, PermanentMailError, RetryableMailError, Sent, Transport

    ENDPOINT = "https://api.postmarkapp.com"


    class PostmarkTransport:
        def __init__(self, api_key: str, endpoint: str = ENDPOINT, timeout: float = 30.0, *, client: httpx.AsyncClient | None = None) -> None:
            self._client = client or httpx.AsyncClient(base_url=endpoint, timeout=timeout)
            self._headers = {"X-Postmark-Server-Token": api_key, "Accept": "application/json"}

        async def send(self, message: Message, *, sender: str) -> Sent:
            body: dict[str, Any] = {"From": sender, "To": ",".join(message.to), "Subject": message.subject}
            if message.text is not None:
                body["TextBody"] = message.text
            if message.html is not None:
                body["HtmlBody"] = message.html
            if message.cc:
                body["Cc"] = ",".join(message.cc)
            if message.bcc:
                body["Bcc"] = ",".join(message.bcc)
            if message.reply_to:
                body["ReplyTo"] = ",".join(message.reply_to)
            if message.headers:
                body["Headers"] = [{"Name": name, "Value": value} for name, value in message.headers.items()]
            if message.tags:
                body["Metadata"] = dict(message.tags)
            if message.attachments:
                body["Attachments"] = [
                    {"Name": a.filename, "Content": base64.b64encode(a.content).decode("ascii"), "ContentType": a.content_type}
                    for a in message.attachments
                ]
            try:
                response = await self._client.post("/email", json=body, headers=self._headers)
            except httpx.HTTPError as error:  # network errors and timeouts: a retry may pass
                raise RetryableMailError(f"Postmark could not be reached: {type(error).__name__}") from None
            if response.status_code == 429 or response.status_code >= 500:
                raise RetryableMailError(f"Postmark answered HTTP {response.status_code}")
            if response.status_code >= 400:  # a refused recipient, a bad token: retrying cannot help
                raise PermanentMailError(f"Postmark answered HTTP {response.status_code}")
            return Sent(provider_id=response.json().get("MessageID"))

        async def close(self) -> None:
            await self._client.aclose()


    def make_postmark_transport(options: Mapping[str, Any]) -> Transport:
        api_key = options.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise ConfigurationError("The postmark mailer needs the option 'api_key'")
        return PostmarkTransport(api_key, endpoint=str(options.get("endpoint", ENDPOINT)), timeout=float(options.get("timeout", 30)))
    ```

    Rules the code follows: it does not change `message`; it sends from `sender`, never from its own
    default; it raises `ConfigurationError` from the factory for a missing option, so the app stops at
    start-up; and its errors carry the status, not the response, the request or the key. `raise ... from None`
    keeps an `httpx` exception, which holds the request and its headers, out of the error chain.

3. **Test it with the contract suite.** `bast.mail.testing.TransportContract` is the suite the built-in
   transports pass. It checks that every part of a message is delivered (unicode, attachments, headers,
   tags), that the two failure kinds raise the right errors, that the sender reaches the backend, that
   the message is not mutated, that ten concurrent sends work, and that `close` can be called twice. You
   give it a fake backend through five hooks:

    ```python
    # tests/test_postmark_mailer.py
    import base64
    import json
    from typing import Literal

    import httpx
    import pytest

    from bast.mail import Attachment, Message, Transport
    from bast.mail.testing import TransportContract

    from mailers.postmark import PostmarkTransport


    class FakePostmark:
        """Stands in for Postmark: records each request and answers like the API."""

        def __init__(self, fail: Literal["retryable", "permanent"] | None = None) -> None:
            self.requests: list[httpx.Request] = []
            self.fail = fail

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if self.fail == "retryable":
                return httpx.Response(503, json={"Message": "unavailable"})
            if self.fail == "permanent":
                return httpx.Response(422, json={"ErrorCode": 300, "Message": "Invalid email request"})
            self.requests.append(request)
            return httpx.Response(200, json={"MessageID": "b7bc2f4a-e38e-4336-af7d-e6c392c2f817", "ErrorCode": 0})

        def client(self) -> httpx.AsyncClient:
            return httpx.AsyncClient(base_url="https://api.postmarkapp.com", transport=httpx.MockTransport(self))


    def to_message(request: httpx.Request) -> Message:
        """Read a request back into the Message that produced it."""
        body = json.loads(request.content)
        return Message(
            to=tuple(body["To"].split(",")),
            subject=body["Subject"],
            text=body.get("TextBody"),
            html=body.get("HtmlBody"),
            cc=tuple(body["Cc"].split(",")) if "Cc" in body else (),
            bcc=tuple(body["Bcc"].split(",")) if "Bcc" in body else (),
            reply_to=tuple(body["ReplyTo"].split(",")) if "ReplyTo" in body else (),
            attachments=tuple(
                Attachment(a["Name"], base64.b64decode(a["Content"]), a["ContentType"]) for a in body.get("Attachments", [])
            ),
            headers={h["Name"]: h["Value"] for h in body.get("Headers", [])},
            tags=body.get("Metadata", {}),
        )


    class TestPostmark(TransportContract):
        def setup_method(self) -> None:
            self.fakes: dict[int, FakePostmark] = {}

        def _build(self, fake: FakePostmark) -> Transport:
            transport = PostmarkTransport("test-token", client=fake.client())
            self.fakes[id(transport)] = fake
            return transport

        def make_transport(self) -> Transport:
            return self._build(FakePostmark())

        def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
            return self._build(FakePostmark(fail=kind))

        def delivered(self, transport: Transport) -> list[Message]:
            return [to_message(r) for r in self.fakes[id(transport)].requests]

        def delivered_senders(self, transport: Transport) -> list[str]:
            return [json.loads(r.content)["From"] for r in self.fakes[id(transport)].requests]


    @pytest.mark.asyncio
    async def test_token_header_and_provider_id() -> None:
        fake = FakePostmark()
        transport = PostmarkTransport("test-token", client=fake.client())
        sent = await transport.send(Message(to=("a@example.com",), subject="Hi", text="Body"), sender="shop@example.com")
        await transport.close()
        assert sent.provider_id == "b7bc2f4a-e38e-4336-af7d-e6c392c2f817"
        assert fake.requests[0].headers["x-postmark-server-token"] == "test-token"
        assert str(fake.requests[0].url) == "https://api.postmarkapp.com/email"
    ```

    ```sh
    pytest tests/test_postmark_mailer.py -q
    ```

    ```text
    .........                                                                [100%]
    9 passed
    ```

    The fake must read the request back into a `Message`, because the suite compares what went in with
    what the backend saw. That is why tags go to Postmark's `Metadata`, which can carry all of them.
    A provider that drops some fields cannot pass an equality check on them: say so in the transport's
    docstring and compare what it keeps in your own `delivered`.

4. **Make the name available.** Two ways. In your app, register it before `Bast(...)` is created,
   because transports are looked up by name when the app is built:

    ```python
    # app.py
    from bast import Bast
    from bast.mail import register_transport

    from mailers.postmark import make_postmark_transport

    register_transport("postmark", make_postmark_transport)  # before Bast(...) is created
    app = Bast(modules=["models", "policies", "actions"])
    ```

    Or ship it as a package, and installing the package makes the name available with no change to
    the app. Declare an entry point in the group `bast.mail.transports`:

    ```toml
    # pyproject.toml of the package
    [project.entry-points."bast.mail.transports"]
    postmark = "bast_mail_postmark:make_postmark_transport"
    ```

    Names resolve in the order: registered, built-in, entry point. An entry point never replaces a
    built-in name (a package cannot take over `smtp`); `register_transport` can, because it is your own
    code. A transport must work from any event loop, one after another: the app's and a worker's.

5. **Name it in `config/mail.py`:**

    ```python
    # config/mail.py
    mailers = {
        "main": {
            "transport": "postmark",
            "from": "Shop <shop@example.com>",
            "api_key": "change-me",
        },
    }
    ```

    `transport` is required, `from` is the mailer's from address, and every other key is an option
    passed to your factory. Read secrets from the settings or the environment, not a literal, in a real
    project (see [Send an email](send-email.md)). `MAIL_MAILER` names the default mailer if you
    define several.

## Verify

Send a message through the app and check what the provider received. With a local stand-in for
Postmark on `127.0.0.1:8025` (add `"endpoint": "http://127.0.0.1:8025"` to the mailer while you test),
`await send("ada@example.com", "Welcome", "Hello Ada")` inside a `bast.context` arrived as:

```text
/email change-me {'From': 'Shop <shop@example.com>', 'To': 'ada@example.com', 'Subject': 'Welcome', 'TextBody': 'Hello Ada'}
```

(the path, the token header, then the JSON body). Remove the `endpoint` option to use the real service.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Mailer 'main': Unknown mail transport 'postmark' (available: console, mailgun, memory, resend, ses, smtp)` | The transport was not registered before the app was built, or the package is not installed. Call `register_transport` above `Bast(...)` |
| `Mailer 'main': The postmark mailer needs the option 'api_key'` | The factory refused the options. Add the option to the mailer |
| A contract test fails on `test_every_part_of_the_message_is_delivered` | The fake does not read back something the transport sent (headers, tags, an attachment's bytes or content type) |
| A failure shows up only in the log | Without `jobs`, a failed send is logged after the commit, not raised. With `jobs` it retries if retryable |
| A rejected recipient is retried forever | The transport raised `RetryableMailError` for a 4xx. Raise `PermanentMailError` |

## Related

- [The mail feature: writing a transport](../features/mail.md#writing-a-transport)
- [Send an email](send-email.md)
- [Testing jobs, mail and storage](../testing/jobs-mail-storage.md#contract-suites)
- [Mail reference](../reference/mail.md)
