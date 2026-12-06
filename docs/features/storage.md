# Storage

The `storage` feature gives you **files on named disks**. You put a file, read it, stream it, delete
it, and hand a client an expiring link to download a file or to upload one straight to the disk. There
are two kinds of disk: `local` (a directory, for development and small apps) and `s3` (AWS S3,
DigitalOcean Spaces, Cloudflare R2, MinIO). Your code asks for a disk by name and never cares which
kind it got. Inside an organization, a disk only sees that organization's files.

Use it for uploads, generated reports, invoices and anything else that is a file rather than a row.
Do not store files in database columns.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "storage"]
```

Needs: nothing in `features` beyond `"storage"` (add `organizations` and `auth` if you want
files kept apart per organization). A local disk needs `APP_KEY` (at least 32 bytes): its links are
signed with a key derived from it. An `s3` disk needs `pip install "Bast[s3]"`.

```sh
export APP_KEY=change-me-to-at-least-32-random-bytes
export APP_URL=https://shop.example.com      # where the app is reached: local links point here
```

Without `APP_URL` set, start-up logs a warning that local links point at `http://127.0.0.1:8000`.

## A basic example

The shop hands back a five-minute download link for an order's invoice, a file stored at
`invoices/order-<id>.pdf`:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:storage-invoice-link"
```

Put an invoice there by hand, then ask for the link. Both calls below were run against the shop: no
invoice is a `404`, and with the file in place the link downloads it:

=== "REST"

    ```sh
    curl -s -X POST localhost:8000/api/orders/1/invoice-link \
      -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1"
    # {"error":{"code":"not_found","message":"This order has no invoice","details":null}}

    mkdir -p storage/files/org-1/invoices
    printf '%s' '%PDF-1.4 test' > storage/files/org-1/invoices/order-1.pdf

    curl -s -X POST localhost:8000/api/orders/1/invoice-link \
      -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1"
    # {"url": "http://127.0.0.1:8000/storage/local/org-1/invoices/order-1.pdf?expires=...&signature=...", "expires_in": 300}
    ```

=== "GraphQL"

    ```graphql
    { orderInvoiceLink(orderId: 1) }
    ```

    The answer is one JSON value with `url` and `expires_in`. This is a query, not a mutation, because
    the action is `mutates = False`.

Fetching the `url` returns the file. A wrong signature is a `403` with `This link is invalid or has
expired`. In real code your billing code writes the file with `disk().put(...)`.

## Using a disk

```python
from datetime import timedelta

from bast.storage import disk

# in an action or a job, once the app is built (`data` is bytes); scripts and event handlers: see Organization scoping
stored = await disk().put("reports/q1.csv", data, content_type="text/csv")   # bytes, or an async iterator of bytes
stored.size, stored.content_type                                             # a StoredFile

body = await disk().read("reports/q1.csv")           # all of it; FileNotFoundError when there is none
async for chunk in disk().stream("reports/q1.csv"):  # in chunks of at most 64 KiB (chunk_size=...)
    ...
await disk().exists("reports/q1.csv")                # True or False
await disk().size("reports/q1.csv")                  # bytes
await disk().info("reports/q1.csv")                  # a StoredFile: size and content type
await disk().delete("reports/q1.csv")                # a missing file is not an error

url = await disk().download_link("reports/q1.csv", expires_in=timedelta(minutes=5), filename="q1.csv")
link = await disk().upload_link("avatars/ada.png", content_type="image/png", max_bytes=2_000_000)
```

`disk()` is the default disk (`STORAGE_DISK`). `disk("media")` is the disk named `media`. A put
replaces any file at the path, and a put that fails leaves no half-written file. A path is a
relative path like `reports/q1.csv`. Bast refuses `..`, a leading `/`, a backslash, an empty
segment, a control character, a percent-escape (`%2e`), `$`, `{` and `}` (S3 would read `${filename}`
in an upload link as "any key with this prefix"), and a path ending in `.bast-tmp` (the local disk's
in-progress writes), with `ValueError`, on every disk.

Run in organization 7 on the local disk, these calls gave
`StoredFile(disk='local', path='reports/q1.csv', size=8, content_type='text/csv')` for the put,
the content for `read`, `True`, `8`, the same `StoredFile` for `info`, and the stream came back as one
chunk. `disk().upload_link(...)` on a local disk returned a `PUT` link with `{'Content-Type':
'image/png'}` as its headers and no fields.

The interface every disk implements is the `Disk` protocol in `bast.storage.base`. `bast.storage.disk`
is the `disk()` function (so `from bast.storage import disk` gives you the function, and
`from bast.storage.base import Disk` the type). Your own disk can prove itself with
`bast.storage.testing.DiskContract`, the test suite the built-in disks pass.

## Errors in actions and jobs

A disk raises plain Python errors: `FileNotFoundError` for a missing file, `ValueError` for a path
(or content type, or limit) it refuses, `PermissionError` and `OSError` for a provider or disk that
fails. Left alone in an action they are a `500`, and in a job a retry. Say what they mean:

- `FileNotFoundError` is usually **`NotFound`** (`404`; a job that raises it is parked, not retried).
- `ValueError` from a path the caller gave is **`InvalidInput`** (`422`; also parked in a job).
- A job failure that will fail the same way every time (a file that will never be there, a format
  you cannot read) should be **`NotRetryable`**, so the job is parked at once instead of retried.
  `OSError` and `PermissionError` (a provider that is down or throttling) are worth retrying: let
  them through.

```python
from bast import Action, Context, Job
from bast.errors import InvalidInput, NotFound, NotRetryable
from bast.storage import disk


class ReportText(Action):
    policy = "reports.read"
    mutates = False

    async def handle(self, ctx: Context, name: str) -> str:
        try:
            return (await disk().read(f"reports/{name}")).decode()
        except FileNotFoundError:
            raise NotFound("No such report") from None
        except ValueError:
            raise InvalidInput("Not a report name", details={"name": "Not a valid file name"}) from None


class Unreadable(Exception, NotRetryable):
    """The file is not a CSV: no retry will change that."""


class ImportReport(Job):
    policy = "reports.import"

    async def handle(self, ctx: Context, name: str) -> None:
        data = await disk().read(f"imports/{name}")   # OSError: retried with backoff
        if not data.startswith(b"id,"):
            raise Unreadable(name)                     # parked at once as failed
```

## Disks and `config/storage.py`

Without `config/storage.py` you get the `local` disk, plus `spaces` when `STORAGE_DISK=spaces`.
For anything else, add `config/storage.py`. It defines `disks`, a dict of name to options:

```python
# config/storage.py
from bast.settings import get_settings

settings = get_settings()   # the app's settings: the environment and .env

disks = {
    "local": {"driver": "local", "root": "storage"},
    "media": {
        "driver": "s3",
        "bucket": "my-app-media",
        "region": "nyc3",
        "endpoint": "https://nyc3.digitaloceanspaces.com",
        "acl": "private",
        "key": settings.spaces_key,
        "secret": settings.spaces_secret,   # the SecretStr itself (None when unset)
    },
}
```

Read credentials through `get_settings()`, as above, and pass the `SecretStr` as it is: the disk
unwraps it, and a missing one (None) stops startup with a message naming the disk and `secret`
(`.get_secret_value()` on a missing one would fail with an unhelpful AttributeError instead). With
neither `key` nor `secret` set, the disk uses AWS's credential chain. A config file is plain Python
run at startup: `os.environ` there holds only real environment variables, not the values in `.env`,
which Bast's settings read for you.

`STORAGE_DISK` names the default (`STORAGE_DISK=media`). Every disk in the dict is built when the app
starts.

| Driver | Option | Meaning |
|---|---|---|
| `local` | `root` | required: the directory files live in (relative to the working directory at startup) |
| `local` | `url` | where its links point (`APP_URL` by default) |
| `s3` | `bucket` | required |
| `s3` | `region` | for example `nyc3`, or `us-east-1` |
| `s3` | `endpoint` | for a service that is not AWS. It must be `https` (plain `http` only to `localhost`, `127.0.0.1` or `::1`), so credentials never travel in the clear |
| `s3` | `key`, `secret`, `token` | credentials. Give `key` and `secret` together, or neither to use AWS's standard chain (environment, `~/.aws`, instance and container roles, IRSA, SSO). A `SecretStr` works too |
| `s3` | `profile` | an `~/.aws` profile for the chain |
| `s3` | `path_style` | `True` puts the bucket in the URL path (MinIO, SeaweedFS). Otherwise a custom `endpoint` gets the bucket as a host name prefix, as Spaces and R2 document |
| `s3` | `timeout` | seconds, for connecting and reading (default 30) |
| `s3` | `acl` | a canned ACL every upload link signs, such as `"private"` (Spaces, MinIO, Ceph). Unset by default: leave it unset on AWS and R2 |
| `s3` | `presigned_post` | `True` (default): upload links are presigned POSTs that cap the size. `False` for providers without POST Object (R2): upload links are PUTs of an exact `size` |

A disk name is part of every local link, so it is 1 to 64 ASCII letters, digits, `_` or `-`, starting
with a letter or digit. A bad name, a missing or unknown option, an option of the wrong type, an
unknown driver, a `STORAGE_DISK` that names no disk, the `s3` extra not installed, or a local disk
without a usable `APP_KEY` stops startup with a message naming what to fix. Nothing waits for the first
request.

Two things that surprise people. `STORAGE_DISK=spaces` still builds the `local` disk as well, so it
still needs an `APP_KEY` of at least 32 bytes. And an empty `STORAGE_ROOT` is refused (it would
otherwise mean the working directory).

## Local disk

Files live under `root/files/`, and each file's content type next to them in `root/meta/`. Writes
are atomic for anyone reading at the same time, but not crash-durable (no fsync). Keep `root`
somewhere only your app can write.

Bast serves local links itself, on `GET` and `PUT` `/storage/<disk>/<path>`. These routes need no
sign-in and no organization header: the signature in the link is the permission. Anything wrong with
a link (bad signature, expired, another path, another method, unknown disk, a path Bast refuses) is
one and the same `403`, whether or not the file exists. Every answer from these routes, errors
included, sends `X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`. A link
is signed with `APP_KEY`, and Bast also accepts one signed with `APP_KEY_NEXT` or a key in
`APP_KEY_PREVIOUS`, so a planned rotation keeps outstanding links working until you remove the old key
(links last up to 7 days). After a leaked key is replaced, every link it signed is refused: issue
new ones. See [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

## S3 and compatible services

```python
disks = {
    "files": {"driver": "s3", "bucket": "my-app", "region": "eu-west-1"},   # credentials from AWS's chain
}
```

Each file is one object, stored under its path as the key. A put is atomic per object, so a failed
put leaves the old object in place. A stream bigger than 8 MiB is sent as a multipart upload in
8 MiB parts, which is aborted if anything goes wrong. A process that dies in the middle leaves its
parts behind (and the provider bills for them), so give the bucket a lifecycle rule that aborts
incomplete multipart uploads after a few days.

Errors name only the storage path, never the provider's own message, URL or key: a missing object is
`FileNotFoundError`, a refusal by the provider (403, bad credentials) is `PermissionError`, and
anything else (throttling, a 5xx, a missing bucket, a timeout) is `OSError`.

The IAM permissions the disk uses, on `arn:aws:s3:::BUCKET/*` unless noted:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::BUCKET/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::BUCKET"
    }
  ]
}
```

- `s3:GetObject` is needed to read, and also on every download link: Bast makes a `HEAD` request
  (`head_object`) to learn the stored content type before it signs the link. Links are signed with
  these credentials, so a link can only do what they can.
- `s3:ListBucket` (on the bucket itself) is what makes a missing object a `404`. Without it S3
  answers `403` for a missing object, and Bast reports `PermissionError` instead of
  `FileNotFoundError`.
- `s3:PutObject` covers a put, an upload link (POST or PUT) and the multipart calls (create, upload
  part, complete). With an `acl` set, add `s3:PutObjectAcl`. `s3:AbortMultipartUpload` lets a failed streamed put clean up after itself.
- `s3:DeleteObject` is for `delete`.

The disk keeps one client per event loop and rebuilds it when the disk is used from another loop (a
worker, a test). The app closes its disks at shutdown: the ASGI lifespan does, and so do the
`panther` commands. A script that builds the app and uses its disks closes them itself when it is
done:

```python
import asyncio

import bast.storage
from myapp.app import app   # building the app builds its disks

async def main() -> None:
    try:
        await bast.storage.disk(unscoped=True).put("exports/all.csv", data, content_type="text/csv")
    finally:
        await bast.storage.close()   # every disk of the app, as the app's shutdown does

asyncio.run(main())
```

Close a disk only after every use of it has finished. A closed S3 disk stays closed: using it again
raises `RuntimeError` ("the s3 disk 'media' has been closed") rather than quietly opening a new
connection that nothing would close. If you build an `S3Disk` yourself, `await disk.close()` it
the same way.

## DigitalOcean Spaces

1. Create a Space in the region you want (say `nyc3`). Leave **File Listing** on *Restricted*.
2. Make an access key for Spaces in the control panel. Prefer a key limited to this one Space, with
   read, write and delete.
3. Install the extra: `pip install "Bast[s3]"`.
4. Set the environment (or `.env`):

   ```sh
   STORAGE_DISK=spaces
   SPACES_KEY=...
   SPACES_SECRET=...
   SPACES_REGION=nyc3
   SPACES_BUCKET=my-app-media
   # SPACES_ENDPOINT=https://nyc3.digitaloceanspaces.com    (this is the default for the region)
   APP_KEY=...          # still needed: the local disk is built as well
   ```

   Or use `config/storage.py` as above, which lets you have several disks.
5. Add a lifecycle rule on the Space that deletes incomplete multipart uploads after a few days.
6. If browsers will upload straight to the Space with an upload link, add a CORS rule on the Space (it is
   the provider's, not Bast's) that allows your site's origin and the `POST` method (upload links are
   presigned POSTs).

Keep the files private. The `spaces` disk signs `acl: private` into every upload link, so a client
cannot store a public file (see [Keeping a bucket private](#keeping-a-bucket-private)). Do not make
the Space or its files public: anyone who needs a file gets it through `download_link`.
The same steps for MinIO, R2 and AWS are in [Use S3, Spaces or MinIO](../how-to/s3.md).

## Links and lifetimes

A link is a URL that works without signing in, until it expires.

- A **download link** fetches one file. `disk().download_link(path, expires_in=..., filename=...)`.
- An **upload link** sends one file. `disk().upload_link(path, expires_in=..., content_type=...,
  max_bytes=...)` returns an `UploadLink`: the `url`, the `method` (`PUT` or `POST`), the `headers`
  the client must send, the form `fields` (for `POST`; empty for `PUT`), and `expires_at`. A local
  disk gives a `PUT` link; an S3 disk gives a `POST` link (a presigned POST) unless it is set up
  with `presigned_post=False` (see [Uploads](#uploads)).

`expires_in` is 15 minutes unless you say otherwise. It must be more than zero and at most 7 days
(S3's own limit): anything else is `ValueError` (`a link can last at most 7 days`). Make them as short as
the job allows: five minutes for a button the user is about to click, an hour for a large upload.

```python
from datetime import timedelta

link = await disk().upload_link(
    "avatars/ada.png", expires_in=timedelta(minutes=10), content_type="image/png", max_bytes=2_000_000
)
return {"url": link.url, "method": link.method, "headers": dict(link.headers), "fields": link.fields}
```

The client uses the link the way its `method` says.

```sh
# PUT (a local disk, or S3 with presigned_post=False): the file is the body, with every header in
# link.headers (x-amz-acl too, when the disk sets an acl)
curl -X PUT -H "Content-Type: image/png" -H "x-amz-acl: private" --data-binary @ada.png "<link.url>"

# POST (S3 by default): a multipart form with every field in link.fields, in order (acl included
# when the disk sets one), then the file last, as `file`
curl -X POST "<link.url>" -F "Content-Type=image/png" -F "acl=private" -F "key=<fields.key>" \
     -F "x-amz-algorithm=<...>" -F "x-amz-credential=<...>" -F "x-amz-date=<...>" \
     -F "policy=<fields.policy>" -F "x-amz-signature=<...>" -F "file=@ada.png"
```

Leave out the `acl` field and the `x-amz-acl` header when the link has none: a field or header the
link did not sign is refused.

In a browser, build a `FormData`, append every field of `link.fields` in order, append the file
last, and `fetch(link.url, {method: "POST", body: form})` without setting `Content-Type` yourself
(the browser adds the multipart boundary). The file must come last: the provider ignores fields
after it.

**From another origin.** A local disk's links point at your app, so a page on another origin needs its origin
in `CORS_ALLOWED_ORIGINS`: the upload is a `PUT` under `/storage`, which gets a preflight. To read the file name
of a download, add `Content-Disposition` to `CORS_EXPOSED_HEADERS`. An S3 or Spaces link points at the provider,
which needs its own CORS rule. See [Call Bast from a browser](../how-to/cors.md).

Links carry their signature in the URL, so treat them as secrets. Your web server, proxy and load
balancer access logs record the full URL, and so can browsers, referrers and chat tools. Keep
lifetimes short, do not paste links into tickets, and do not log them yourself. Bast never logs
one. Full walk-through: [Upload and download files](../how-to/files.md).

## Downloads

Every download, local or S3, is served so that a stored file cannot run script on your site.

- Local downloads always send `X-Content-Type-Options: nosniff`. (S3 cannot add that header to its
  response. Its links instead force a safe `Content-Type` and, for anything not on the inline list, an
  attachment, which is what stops a stored HTML or SVG file running on your origin.)
- The type sent is the stored type, tidied (lowercase `type/subtype`). A `text/*` type keeps its
  `charset` only if it is one of `utf-8`, `us-ascii`, `iso-8859-1`, `utf-16`, `utf-16le` or
  `utf-16be`; any other charset is dropped. A stored type that does not parse, or none, is sent as
  `application/octet-stream`. S3 links go one step further: a type that is not on the inline list
  below is sent as `application/octet-stream` whatever was stored (a `text/csv` file downloads as an
  octet-stream attachment), while a local download keeps the tidied type (and is still an attachment).
- A file is shown **inline** only if its type is on the allowlist: PNG, JPEG, GIF, WebP and AVIF
  images, PDF, `text/plain`, and any audio or video. Everything else (HTML, SVG, XML, JavaScript,
  an unknown type) is an **attachment**: the browser saves it.
- If the link was made with a `filename`, it is always an attachment, with that name (RFC 6266).
  Without one, an attachment is named after the last part of the path.
- Local downloads also send `Referrer-Policy: no-referrer` and `Cache-Control: private, no-store`,
  and every type except `application/pdf` gets `Content-Security-Policy: sandbox; default-src 'none'`
  (so even a file a browser does open runs no script and loads nothing; a PDF is left out because a
  browser's PDF viewer will not show a sandboxed document). A local download opens the file once,
  so a put that replaces it during the download does not change what is sent. S3 links also force
  `Cache-Control: private, no-store` and `Content-Encoding: identity`. A stored
  `Content-Encoding: gzip` not reaching the download has been checked on SeaweedFS (CI runs it) and
  earlier on MinIO, not yet on AWS, R2 or Spaces: if you use one of those, check that a stored
  `Content-Encoding` does not leak into your downloads.
- Local downloads do not support HTTP `Range` requests: a download is always the whole file.
- A link does not prove the file exists. A local link to a missing file is a `404` when used.

The shop's invoice download above showed this: a file written without a content type came back as
`content-type: application/octet-stream` with `content-disposition: attachment; filename="order-1.pdf"`,
plus `x-content-type-options: nosniff`, `referrer-policy: no-referrer`,
`cache-control: private, no-store` and `content-security-policy: sandbox; default-src 'none'`.

## Uploads

An upload link is for one path, one content type and one size limit.

- **Send exactly the type the link was made for.** The check compares the upload's `Content-Type`
  to the signed one as plain text. A browser or client that adds a charset
  (`text/plain; charset=utf-8` for a link made for `text/plain`) gets `400` from a local link. An S3
  link has the type signed into it, so S3 itself refuses a different one (`403` on SeaweedFS and MinIO). Either
  way, send exactly the type the link was signed for: set the header from `link.headers` (or the
  `Content-Type` form field from `link.fields`), and do not let the client choose.
- **No quoted parameters.** A content type may be `type/subtype` or `type/subtype; name=value`,
  each part a plain token. A quoted value (`text/plain; charset="utf-8"`), a comma, a space inside a
  part, a control character, or more than 255 characters is refused with `ValueError`. If you take a
  type from a client, normalise it first (strip what you do not want, then check it) before you
  pass it to `put` or `upload_link`.
- **Every upload link has a size limit.** `max_bytes` is required, and it may be at most
  `UPLOAD_MAX_BYTES` (10 MB by default) on every disk: above it, `upload_link` raises `ValueError`
  (`max_bytes must be from 1 to UPLOAD_MAX_BYTES (10485760 bytes)`).
- **Local links:** the body may not be larger than `max_bytes` (`413`, and nothing is stored; any
  earlier file stays). A folder in the way (the path is a folder, or sits under a file) is `409`,
  and so is a second upload to the same path while one is still in progress (each app process
  keeps its own list). The body must arrive before the link expires: an upload still sending at the
  expiry is ended with `408` (`request_timeout`), nothing is stored, and the path is free for a new
  link. A local upload link **can be used again** until it expires: it is not
  one-shot. Each upload replaces the file. Keep the lifetime short, or delete the file when you are
  done with it.
- **S3 links (default): a presigned POST.** Its signed policy allows from 1 to `max_bytes` bytes,
  exactly the content type, exactly the key, and exactly the ACL when the disk sets one; the
  provider itself refuses anything else (`400 EntityTooLarge` for a body that is too big, `403` for
  a changed field or a field the policy does not name). Allow `POST` in the bucket's CORS rule for
  browser uploads.
- **S3 links with `presigned_post=False`: a presigned PUT** of an exact size. Cloudflare R2 has no
  POST Object, so give an R2 disk `"presigned_post": False`. `upload_link` then needs the file's
  exact size, `size=` (at most `max_bytes`), and signs it as the `Content-Length` together with
  the content type (and the ACL as `x-amz-acl`, which is in `link.headers`): a body of any other
  size is refused by the provider. Other disks check `size` when you give it and otherwise go by
  `max_bytes`.

```python
link = await disk("r2").upload_link("avatars/ada.png", content_type="image/png", max_bytes=2_000_000, size=48_213)
```

### Keeping a bucket private

Every object should be private; files leave the bucket through `download_link`. Set the bucket up
so that an upload link cannot make a file public:

- **AWS S3:** keep **Block Public Access** on (all four settings) and set **Object Ownership** to
  *Bucket owner enforced*, which turns ACLs off. Leave the disk's `acl` unset.
- **Cloudflare R2:** do not enable public bucket access (no `r2.dev` URL, no custom public domain on
  this bucket). R2 has no ACLs: leave `acl` unset, and set `presigned_post` to `False`.
- **DigitalOcean Spaces:** keep **File Listing** *Restricted*. Spaces honours object ACLs, so the
  `spaces` disk built from the settings signs `acl: private` into every upload link, and a client
  that sends another ACL (`x-amz-acl: public-read`, or an `acl` form field) is refused. A Spaces disk
  in `config/storage.py` should set `"acl": "private"` too. "Another ACL is refused" holds for POST
  links (the default), whose policy names every field allowed. In PUT mode (`presigned_post=False`)
  the `x-amz-acl` header is signed, but whether Spaces refuses *unsigned* ACL grant headers
  (`x-amz-grant-read` and the like) added to a PUT is not verified: keep Spaces on POST links. The
  refusals above were checked on SeaweedFS (CI runs them) and earlier on MinIO; behaviour on Spaces
  itself is not yet verified.
- **MinIO, SeaweedFS, Ceph and others that honour ACLs:** set `"acl": "private"`.

## Organization scoping

With `organizations` on, `disk()` inside an action (or any context acting in an organization)
returns that organization's view of the disk. Every path is stored under `org-<id>/`, and links go
only to paths under it:

```python
# in organization 7
await disk().put("invoices/1.pdf", pdf)     # stored at org-7/invoices/1.pdf
await disk().read("org-8/invoices/1.pdf")   # reads org-7/org-8/invoices/1.pdf: not found, never organization 8's file
```

The second call raised `FileNotFoundError: [Errno 2] No such file or directory: 'org-7/org-8/invoices/1.pdf'`
when run, so the error text shows the prefixed path. The path is cleaned before the prefix is added, so
`..`, a leading `/`, backslashes, control characters and percent-escapes are refused (`ValueError: a
storage path cannot contain a '..' segment`), and no spelling reaches another organization. The
`StoredFile`s you get back, and the paths in them, are in the view's terms (without the prefix).
A local link's URL does contain the full stored path (`/storage/local/org-7/invoices/1.pdf`), which
is fine: it is signed.

A job runs in the organization it was queued in, so `disk()` in a job queued from an action in
organization 7 (or by a `per_organization` schedule entry) is organization 7's view too.

**With `organizations` on, `disk()` fails closed.** Where it cannot tell whose files are meant, it
raises `PolicyDenied` (a `403` in an action) instead of handing out the whole disk:

- with no context at all: an event handler (handlers run after the commit, with no context) or a
  bare script;
- in a context that came through a door (REST, GraphQL) without an organization, such as a
  public action or a request with no organization header;
- in any context acting as the anonymous actor without an organization: `bast.context(actor=ANONYMOUS)`,
  or a job queued anonymously (from a public action, say) with no organization.

With no context, the message is `disk() outside any context cannot tell which organization's files to
use: open a context (bast.context), or ask for disk(unscoped=True).for_organization(id)`.

A context your own code opens with `bast.context(...)` (usually with a system actor), and a job
queued with no organization by anyone but the anonymous actor, get the whole disk: paths as given,
every organization's files. Two rules follow:

- **Never take the organization from request input.** The id you pass to `for_organization(id)`, or
  the `org` of a context you open, must come from something your code trusts (a record loaded in
  the caller's organization, an event payload your code built), never from a field or header a
  client sent.
- **A job queued from a request without an organization runs unscoped** (when the caller is signed
  in, but has no organization: a user without one, an API key acting globally). Such a job reaches
  every organization's files, so it must not take paths from client input.

Code that means to reach past the scoping says so:

```python
disk(unscoped=True)                            # the whole disk, paths as given, anywhere
disk(unscoped=True).for_organization(7)        # organization 7's files, from anywhere

@on("order.paid")
async def store_receipt(order):                # an event handler has no context:
    await disk(unscoped=True).for_organization(order.organization_id).put(f"receipts/{order.id}.pdf", pdf)
```

An event handler can instead open a `bast.context(actor=..., org=...)` in the organization and call
`disk()` inside it. A view cannot be switched to another organization: `view.for_organization(7)`
returns itself, and `view.for_organization(8)` raises `ValueError`. `close()` on a view does nothing
(the disks belong to the app, which closes them at shutdown). Without `organizations`, nothing is
scoped and nothing is refused.

## What is never logged

- A key, secret or token, in any log line, error or `repr`. Config errors name the option and the
  disk, never the value. A disk name, driver or `STORAGE_DISK` value is repeated only when it looks
  like a name (letters, digits, `_`, `-`).
- A link's signature or URL. Bast writes neither into a log nor into an error.
- The provider's own error text, URLs or keys. S3 errors say the storage path and a short code,
  and the provider's exception is not chained.
- File contents. A line about a disk (a failed close, an abort that could not be done) names the
  disk or the storage path and the kind of error, nothing else. Local OS errors name the storage
  path, never the server's directory.

**Paths are logged, and they appear in errors.** A storage path is not a secret to Bast: it is in
error messages (`FileNotFoundError: ... 'invoices/order-12.pdf'`), in the lines above, in local link
URLs (and so in access logs), and in S3 keys. Keep personal data out of paths: name files by ids
(`avatars/user-812.png`, `invoices/order-12.pdf`), not by a person's name, email address or
anything else you would not want in a log.

Your own logs and your proxy's are another matter: see [Links and lifetimes](#links-and-lifetimes).

<a id="testing-against-minio"></a>

## Testing against SeaweedFS

SeaweedFS is S3 on your laptop, and it is the server Bast's own CI runs the S3 tests on. MinIO works
too (see [Use S3, Spaces or MinIO](../how-to/s3.md)), but its own images are archived, so these
steps use SeaweedFS, pinned by digest (the image is `chrislusf/seaweedfs:4.56`). The credentials are
throwaway values, never real ones:

```sh
docker run -d --rm --name bast-seaweedfs -p 127.0.0.1:8333:8333 \
  -e AWS_ACCESS_KEY_ID=bastadmin -e AWS_SECRET_ACCESS_KEY=bastadmin-secret \
  chrislusf/seaweedfs@sha256:01e431db4f26c46be5c9a038e52931e7a067066b4d1fa3cbf08f720481f8466d \
  server -s3 -dir=/data
```

The server can answer before it has loaded the credentials, and a request signed in those first
seconds fails with an access error. This command returns once they are loaded, or says so if the
container is gone (then see why with `docker run` without `-d`, as the port may be taken):

```sh
until docker logs bast-seaweedfs 2>&1 | grep -q "Added admin identity"; do
  docker container inspect bast-seaweedfs >/dev/null 2>&1 || { echo "bast-seaweedfs is not running"; break; }; sleep 1; done
```

The first upload after a start can take several seconds, while the server sets up its storage; later
ones are fast. Bast's disk waits up to 30 s by default (`timeout`), but a client with a shorter timeout
(httpx's default is 5 s) can give up on that first upload: retry it, or raise the timeout.

There is no bucket to create. With these flags SeaweedFS makes a bucket the first time something is
put in it, or posted to a link for it. (Bast's own tests turn that off with `-s3.autoCreateBucket=false`,
so that a missing bucket is an error, as on AWS. Do the same if you want your app to see that error.)

Point a disk at it in `config/storage.py`:

```python
disks = {
    "local": {"driver": "local", "root": "storage"},
    "local-s3": {
        "driver": "s3",
        "bucket": "bast-dev",
        "region": "us-east-1",
        "endpoint": "http://localhost:8333",   # plain http is allowed to localhost only
        "key": "bastadmin",
        "secret": "bastadmin-secret",
        "path_style": True,
    },
}
```

and set `STORAGE_DISK=local-s3`. Upload links are presigned POSTs, so `max_bytes` is enforced by the
server, as by S3. When you are done, `docker stop bast-seaweedfs` removes it (`--rm`), and the files
with it.

To try the settings-only `spaces` disk against it instead (no `config/storage.py`), point the
`SPACES_*` settings at it, in path style:

```sh
STORAGE_DISK=spaces
SPACES_KEY=bastadmin
SPACES_SECRET=bastadmin-secret
SPACES_REGION=us-east-1
SPACES_BUCKET=bast-dev
SPACES_ENDPOINT=http://localhost:8333     # plain http is allowed to localhost only
SPACES_PATH_STYLE=true
```

The `spaces` disk signs `acl: private` into upload links; SeaweedFS accepts it, and refuses a link
with another ACL.

To run Bast's own S3 tests (contributors), use the script CI uses; it starts the same image with the
bucket auto-create off and prints the `TEST_S3_URL` for the tests:

```sh
eval "$(scripts/test-s3 start)"
uv run --extra dev pytest -q -m s3
scripts/test-s3 stop
```

## Security considerations

- **Links are secrets.** A link works for anyone who holds it until it expires, and it sits in access
  logs. Keep lifetimes short and never log or paste one.
- **Stored files cannot run script on your site.** Downloads are served as attachments unless the
  type is on a short inline allowlist, with `nosniff` and, for local files, a sandboxing CSP.
- **Keep buckets private** ([above](#keeping-a-bucket-private)) and give the disk's credentials only
  the IAM permissions listed.
- **`APP_KEY` signs local links.** Keep it secret. A planned rotation keeps outstanding links valid; replacing a leaked key does not
  ([Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key)).
- **Organization scoping fails closed**, and `disk(unscoped=True)` is the only way past it. Never feed
  it an organization id, or a path, from client input.
- **Validate what clients upload.** Bast limits size and compares the content type exactly, but it does
  not scan or inspect file contents.
- **Paths appear in logs and URLs.** Name files by ids, not by personal data.

## Limits, in one place

- Paths are logged and appear in errors and link URLs: use ids, not personal data.
- A file and a folder of the same name (`a`, then `a/b`) depend on the disk: S3 keys are flat, so
  both exist; on a local disk the second put fails (`a` is a file, so it cannot be a folder), and an
  upload is a `409`. Do not rely on either.
- Links are secrets; access logs record them.
- Local upload links are reusable until they expire; a second upload to a path while one is in
  progress is a `409` (checked per app process).
- No `Range` requests on local downloads.
- Upload `Content-Type` is compared exactly; quoted parameters are refused.
- Every upload link is held to `max_bytes`, at most `UPLOAD_MAX_BYTES`; S3 enforces it at the provider.
- An ACL signed on Spaces has been checked on SeaweedFS and earlier on MinIO, not on Spaces itself.
- A stored `Content-Encoding` not reaching an S3 download has been checked on SeaweedFS and earlier on MinIO, not on AWS, R2 or Spaces.
- With `organizations` on, `disk()` without an organization is refused in event handlers, scripts and
  door contexts; system contexts and jobs without one get the whole disk.
- Bast does not resize, scan or transform files, and has no virus scanning or image processing.
- No listing of a disk's files: Bast has `exists`, `info` and `size` for a path you know, not a directory listing.

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `This app has no storage: add 'storage' to features in config/app.py` | `disk()` | `storage` is off |
| `UPLOAD_MAX_BYTES must be a positive number of bytes (the largest upload a link allows)` | start-up | set it above zero |
| `STORAGE_ROOT is empty: set it to the directory the local disk stores files in` | start-up | give `STORAGE_ROOT` a directory |
| `Unknown storage disk 'x' (defined: local)` | `disk("x")` | the name is not a defined disk |
| `config/storage.py: disk 'NAME' needs a 'driver': local or s3` | start-up | add `driver` |
| `config/storage.py: disk 'NAME' (driver local) needs 'root', the directory to store files in` | start-up | add `root` |
| a local disk without a usable `APP_KEY` | start-up | set `APP_KEY` (at least 32 bytes), even with `STORAGE_DISK=spaces` |
| `PolicyDenied`: `disk() outside any context cannot tell which organization's files to use: ...` | `disk()` with `organizations` on | open a context in the organization, or use `disk(unscoped=True).for_organization(id)` |
| `ValueError: a storage path cannot contain a '..' segment` (and the other path rules) | any disk call | send a clean relative path |
| `ValueError: a link can last at most 7 days` | `download_link`, `upload_link` | use an `expires_in` above zero and at most 7 days |
| `ValueError: max_bytes must be from 1 to UPLOAD_MAX_BYTES (N bytes)` | `upload_link` | lower `max_bytes`, or raise `UPLOAD_MAX_BYTES` |
| `FileNotFoundError` | `read`, `stream`, `size`, `info` | no file at the path; or, on S3 without `s3:ListBucket`, a `PermissionError` |
| `403`: "This link is invalid or has expired" | a local link | bad signature, expired, wrong path or method, or `APP_KEY` changed |
| `404` on a valid local link | a local link | the file does not exist |
| `400` on a local upload | a local upload link | the `Content-Type` is not exactly the signed one |
| `413`, `409`, `408` on a local upload | a local upload link | too big; a path in the way or an upload in progress; the body arrived too late |
| `RuntimeError`: "the s3 disk 'media' has been closed" | an S3 disk | it was used after `close()`; build the app again |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `STORAGE_DISK` | `local` | the default disk. Without `config/storage.py` it is `local` or `spaces`; with it, the name of one of its disks |
| `STORAGE_ROOT` | `storage` | the `local` disk's directory (without `config/storage.py`), relative to the working directory of each process when it starts. Empty is refused. Use an absolute path when a worker or scheduler may start somewhere else than the web app |
| `APP_URL` | `http://127.0.0.1:8000` | where the app is reached: local links point here. An absolute `http`/`https` URL with a host and no credentials (`user:pw@`), query or fragment, checked at startup. While it is still the default, startup logs a warning (set it in production, or every link points at 127.0.0.1) |
| `APP_KEY` | none | signs local links; at least 32 bytes |
| `SPACES_KEY`, `SPACES_SECRET`, `SPACES_REGION`, `SPACES_BUCKET` | none | the `spaces` disk (`STORAGE_DISK=spaces`, no `config/storage.py`). All four are required |
| `SPACES_ENDPOINT` | `https://<region>.digitaloceanspaces.com` | the Spaces endpoint, if it is not the usual one |
| `SPACES_PATH_STYLE` | `false` | put the bucket in the URL path instead of the host name (for MinIO standing in for Spaces, see [Testing against SeaweedFS](#testing-against-seaweedfs)) |
| `UPLOAD_MAX_BYTES` | `10485760` | the ceiling of every upload link, on every disk: `upload_link(max_bytes=...)` above it is `ValueError`. Must be above zero (checked at startup) |

## Related

- Reference: [`bast.storage`](../reference/storage.md), [settings](../reference/settings.md),
  [errors](../reference/errors.md).
- Guides: [upload and download files](../how-to/files.md), [use S3, Spaces or MinIO](../how-to/s3.md),
  [the attachments tutorial](../tutorial/attachments.md),
  [test jobs, mail and storage](../testing/jobs-mail-storage.md).
- Concepts: [organizations](organizations.md), [tenant isolation](../architecture/tenant-isolation.md),
  [jobs](jobs.md), [events](events.md).
