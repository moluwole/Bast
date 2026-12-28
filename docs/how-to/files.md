# Upload and download files

Bast stores files on a **disk**. The usual way to move a file is a **link**: your app hands the client a
signed URL, and the client sends or fetches the file directly, without signing in. The bytes never pass
through an action. This page lets a user upload a PDF to a note and download it again, on the local disk.
For S3 and compatible services, see [Use S3, Spaces or MinIO](s3.md).

## Before you start

- An app with the `storage` feature on. With `database` and `auth` you can tie a link to a caller:

    ```python
    # config/app.py
    features = ["database", "auth", "storage"]
    ```

- `APP_KEY`, at least 32 bytes. Local links are signed with a key derived from it.
- `APP_URL`, where the app is reached. Local links point there. Unset, start-up logs a warning that
  links point at `http://127.0.0.1:8000`.

    ```sh
    # .env
    APP_KEY=change-me-to-at-least-32-random-bytes
    APP_URL=https://notes.example.com
    ```

Files go to `storage/files` under the project (`STORAGE_ROOT` changes it) until you configure another
disk.

## Steps

1. **Write an action that hands out an upload link:**

    ```python
    # actions/attachments.py
    from datetime import timedelta

    from pydantic import BaseModel

    from bast import Action, Context
    from bast.errors import NotFound
    from bast.storage import disk

    from models.notes import Note


    class UploadTicket(BaseModel):
        url: str
        method: str
        headers: dict[str, str]
        fields: dict[str, str]


    class DownloadTicket(BaseModel):
        url: str
        expires_in: int


    def path_for(note: Note) -> str:
        return f"uploads/note-{note.id}.pdf"  # name files by id, never by a person's data


    class StartAttachmentUpload(Action):
        """Get a link to upload a note's PDF attachment straight to the disk."""

        policy = "notes.update"

        async def handle(self, ctx: Context, note: Note) -> UploadTicket:
            link = await disk().upload_link(
                path_for(note),
                expires_in=timedelta(minutes=10),
                content_type="application/pdf",
                max_bytes=2_000_000,
            )
            return UploadTicket(url=link.url, method=link.method, headers=dict(link.headers), fields=dict(link.fields))
    ```

    The action's policy decides who may get a link, which is where access is checked: a link works for
    anyone who holds it, until it expires. `max_bytes` is required and may be at most `UPLOAD_MAX_BYTES`
    (10 MB by default). `expires_in` defaults to 15 minutes and may be up to 7 days.

2. **Write one that hands out a download link:**

    ```python
    # actions/attachments.py
    class AttachmentLink(Action):
        """Get a five-minute link to download a note's attachment."""

        policy = "notes.get"
        mutates = False

        async def handle(self, ctx: Context, note: Note) -> DownloadTicket:
            path = path_for(note)
            if not await disk().exists(path):
                raise NotFound("This note has no attachment")
            url = await disk().download_link(path, expires_in=timedelta(minutes=5), filename=f"note-{note.id}.pdf")
            return DownloadTicket(url=url, expires_in=300)
    ```

3. **Ask for an upload link, then send the file to it.** With a token for a user who owns note 2:

    ```sh
    curl -s -X POST localhost:8000/api/notes/2/start-attachment-upload -H "Authorization: Bearer $TOKEN"
    ```

    ```json
    {"url":"http://127.0.0.1:8000/storage/local/uploads/note-2.pdf?expires=1796430351&content_type=application%2Fpdf&max_bytes=2000000&signature=...","method":"PUT","headers":{"Content-Type":"application/pdf"},"fields":{}}
    ```

    A local link is a `PUT`: the file is the body, and the client sends every header in `headers`.

    ```sh
    curl -i -X PUT -H "Content-Type: application/pdf" --data-binary @note.pdf "<url>"
    ```

    ```text
    HTTP/1.1 200 OK
    ```

4. **Ask for a download link and fetch it.** Every action is a `POST` over REST, including one that
   only reads:

    ```sh
    curl -s -X POST localhost:8000/api/notes/2/attachment-link -H "Authorization: Bearer $TOKEN"
    ```

    ```json
    {"url":"http://127.0.0.1:8000/storage/local/uploads/note-2.pdf?expires=1796430051&filename=note-2.pdf&signature=...","expires_in":300}
    ```

    ```sh
    curl -s -D - "<url>"
    ```

    ```text
    HTTP/1.1 200 OK
    content-type: application/pdf
    content-length: 13
    x-content-type-options: nosniff
    referrer-policy: no-referrer
    cache-control: private, no-store
    content-disposition: attachment; filename="note-2.pdf"; filename*=UTF-8''note-2.pdf

    %PDF-1.4 demo
    ```

    Over GraphQL, `AttachmentLink` is a query, because it sets `mutates = False`:
    `{ attachmentLink(noteId: 2) }`.

5. **From a browser or a mobile client**, use the link the way its `method` says. For a local disk it is
   a `PUT` of the raw file with the headers from the ticket. For an S3 disk it is a `POST` of a
   multipart form; see [Use S3, Spaces or MinIO](s3.md).

## Take the file in an action

The steps above leave the file at a path your app chose, and your app finds it there by itself. When an
action needs the file as **input** (attach it, import it, check it), give `handle` an `Upload`
parameter. The client can then send the file two ways: upload it by link and pass the link's
`reference`, or send it inside the request. Both reach `handle` as the same `Upload`. The calls below
ran against the notes app, signed in as a member of organization 1, so each carries `X-Organization`;
without `organizations`, leave that header out.

1. **Write an action that takes the file:**

    ```python
    # actions/pdf.py
    import secrets
    from datetime import timedelta
    from typing import Annotated

    from pydantic import BaseModel

    from bast import Action, Context
    from bast.storage import Accept, Upload, disk

    from models.notes import Note


    class PdfTicket(BaseModel):
        url: str
        method: str
        headers: dict[str, str]
        reference: str | None


    class Attached(BaseModel):
        path: str
        size: int


    class StartPdfUpload(Action):
        """Get a link to upload a PDF, and the reference to hand to AttachPdf once it is uploaded."""

        policy = "notes.create"

        async def handle(self, ctx: Context) -> PdfTicket:
            link = await disk().upload_link(
                f"incoming/{secrets.token_hex(8)}.pdf",  # a path the app chooses, never the client
                expires_in=timedelta(minutes=10),
                content_type="application/pdf",
                max_bytes=2_000_000,
            )
            return PdfTicket(url=link.url, method=link.method, headers=dict(link.headers), reference=link.reference)


    class AttachPdf(Action):
        """Attach an uploaded PDF to a note."""

        policy = "notes.update"

        async def handle(
            self, ctx: Context, note: Note, file: Annotated[Upload, Accept("application/pdf", max_bytes=2_000_000)]
        ) -> Attached:
            stored = await file.save(f"attachments/note-{note.id}.pdf")
            return Attached(path=stored.path, size=stored.size)
    ```

    `Accept` sets the content types and the size the parameter takes. `file.save(path)` copies the file
    to a path your code names; the client's filename never becomes a path. `AttachmentLink` above serves
    `uploads/`, not these files: to give them out, make a download link for `attachments/` the same way.

2. **Upload by link, then call the action with the reference.** Ask for a ticket:

    ```sh
    curl -s -X POST localhost:8000/api/start-pdf-upload -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1"
    ```

    ```json
    {"url":"http://127.0.0.1:8000/storage/local/org-1/incoming/97dcb8ef2633113f.pdf?expires=...&signature=...","method":"PUT","headers":{"Content-Type":"application/pdf"},"reference":"v1.WyJsb2NhbCIs..."}
    ```

    Upload the file to `url` as in step 3 above, then pass `reference` as the `file` input:

    ```sh
    curl -s -X PUT -H "Content-Type: application/pdf" --data-binary @note.pdf "<url>"
    curl -s localhost:8000/api/notes/1/attach-pdf -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' -d '{"file":"<reference>"}'
    ```

    ```json
    {"path":"attachments/note-1.pdf","size":13}
    ```

    Calling before the upload is done answers `The upload has not arrived`; call again once it is. The
    reference works only for the user who asked for the link, in the same organization, and can be used
    again until it expires, 24 hours later by default (`UPLOAD_REFERENCE_LIFETIME`). Over GraphQL it is a
    plain string argument: `mutation { attachPdf(noteId: 1, file: "<reference>") }`.

3. **Or send the file inside the request.** Over REST, send `multipart/form-data`, with the file in a
   part named after the input. This needs `pip install "Bast[storage]"`:

    ```sh
    curl -s localhost:8000/api/notes/1/attach-pdf -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -F 'file=@note.pdf;type=application/pdf'
    ```

    ```json
    {"path":"attachments/note-1.pdf","size":13}
    ```

    Other inputs go in form fields, or as a JSON object in a part named `_json`. Over GraphQL, send the
    [GraphQL multipart request spec](https://github.com/jaydenseric/graphql-multipart-request-spec):
    the request in `operations` with `null` for the file, a `map` from each file part to one
    `variables.` path, and the file:

    ```sh
    curl -s localhost:8000/graphql -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -F operations='{"query":"mutation ($file: Upload!) { attachPdf(noteId: 1, file: $file) }","variables":{"file":null}}' \
      -F map='{"0":["variables.file"]}' \
      -F '0=@note.pdf;type=application/pdf'
    ```

    ```json
    {"data":{"attachPdf":{"path":"attachments/note-1.pdf","size":13}}}
    ```

    The whole request is capped at `REQUEST_UPLOAD_MAX_BYTES` (10 MB by default). Send larger files by
    link. MCP tools take references only.

[Uploads in actions](../features/storage.md#uploads-in-actions) covers the rules in full: references,
form fields, audit entries and jobs.

## Check a file, then keep it

An upload link works until it expires, and each upload to it replaces the file. So a file you have checked can still be
swapped for another. To keep the one you checked, copy it to a path no link was made for, and name the version you
checked:

```python
# actions/checked.py
from datetime import timedelta

from pydantic import BaseModel

from bast import Action, Context
from bast.errors import InvalidInput, NotFound
from bast.storage import FileChanged, disk

from models.notes import Note


class Kept(BaseModel):
    path: str
    size: int


class CheckedLink(BaseModel):
    url: str
    expires_in: int


def checked_path(note: Note) -> str:
    return f"checked/note-{note.id}.pdf"  # never make an upload link for this path


class KeepAttachment(Action):
    """Check a note's uploaded PDF, then keep it."""

    policy = "notes.update"

    async def handle(self, ctx: Context, note: Note) -> Kept:
        incoming = f"uploads/note-{note.id}.pdf"  # the path StartAttachmentUpload makes links for
        try:
            info = await disk().info(incoming)
            data = await disk().read(incoming, version=info.version)
            if not data.startswith(b"%PDF-"):
                raise InvalidInput("This is not a PDF")
            kept = await disk().copy(incoming, checked_path(note), version=info.version)
        except FileNotFoundError:
            raise NotFound("This note has no attachment") from None
        except FileChanged:
            raise InvalidInput("The file was replaced while it was being checked. Try again") from None
        await disk().delete(incoming)
        return Kept(path=kept.path, size=kept.size)


class CheckedAttachmentLink(Action):
    """Get a five-minute link to download a note's checked attachment."""

    policy = "notes.get"
    mutates = False

    async def handle(self, ctx: Context, note: Note) -> CheckedLink:
        path = checked_path(note)
        if not await disk().exists(path):
            raise NotFound("This note has no checked attachment")
        url = await disk().download_link(path, expires_in=timedelta(minutes=5), filename=f"note-{note.id}.pdf")
        return CheckedLink(url=url, expires_in=300)
```

- **Only `KeepAttachment` writes under `checked/`**, so `CheckedAttachmentLink` gives out only files that passed the check.
  `AttachmentLink` gives out the upload as it came.
- **Pass `info.version` to the read and to the copy.** Then all three calls are about one file, or raise `FileChanged`.
- On S3 the provider does the copying: only the check reads the bytes. A check that needs no bytes (the size, the content
  type) can use `info` alone.
- A job can do the check. Give it the path, and let it call `info()` itself: a retry then checks the file that is there
  now. A job given an old `version` fails with `FileChanged` on every retry.
- After `delete`, the link can still put a new file at the upload path. The kept file stays as it is.

### What a version can miss on S3

On a local disk, every replacement is a new version. On S3 a version is the object's ETag, its last-modified time and its
content type.
An ETag is usually an MD5 of the content, and MD5 is not safe against someone who sets out to make two different files
match. The time closes most of that gap, but S3 gives it in whole seconds. So a replacement built to match is missed if S3 gives
it the same second as the upload you checked, or if it lands in the moment while the copy starts. (This was run on SeaweedFS,
which gives the time an upload finished. A service that gives the time it started leaves more room.)

If your uploaders may go to that length, copy first and check the copy. No link writes to the new path, so what you check
is what you keep:

<!-- skip: next "the body of an action's handle: needs a built app" -->
```python
kept = f"copies/{secrets.token_hex(16)}.pdf"    # a new path each time, so an unchecked file replaces nothing
try:
    await disk().copy(incoming, kept)
except FileNotFoundError:
    raise NotFound("This note has no attachment") from None
except FileChanged:  # replaced again and again while it was being copied
    raise InvalidInput("The file keeps being replaced. Try again") from None
if not (await disk().read(kept)).startswith(b"%PDF-"):
    await disk().delete(kept)
    raise InvalidInput("This is not a PDF")
```

Save the new path in your records only once the check has passed, and make download links only for saved paths. If the
process dies during the check, an unchecked file stays at that path, with nothing pointing to it.

## Reading and writing files from your own code

Inside an action or a job, `disk()` is the default disk:

```python
from bast.storage import disk

stored = await disk().put("reports/q1.csv", data, content_type="text/csv")  # bytes, or an async iterator
body = await disk().read("reports/q1.csv")           # FileNotFoundError when there is none
await disk().exists("reports/q1.csv")                # True or False
await disk().copy("reports/q1.csv", "kept/q1.csv")   # on the same disk; replaces any file there
await disk().delete("reports/q1.csv")                # a missing file is not an error
```

`disk("media")` is the disk named `media`. A path is relative, like `reports/q1.csv`. Bast refuses `..`,
a leading `/`, a backslash, an empty segment, a control character, a percent-escape, `$`, `{` and `}`
with `ValueError`, on every disk. See [the storage feature](../features/storage.md#using-a-disk)
for the whole list of calls.

With `organizations` on, every path is kept under `org-<id>/` for the current organization, so
organizations cannot reach each other's files.

## Verify

Upload, then download, and compare the bytes: the download printed `%PDF-1.4 demo`, the 13 bytes that
were uploaded. These cases were also checked, each against a local link:

| Request | Answer |
|---|---|
| A body over `max_bytes` | `413` `too_large`: `The upload is larger than this link allows (2000000 bytes)` |
| A different `Content-Type` than the link was made for | `400` `bad_request`: `The upload's Content-Type must be the one the link was made for` |
| A changed signature, or an expired link | `403` `forbidden`: `This link is invalid or has expired` |
| A note with no attachment | `404`: `This note has no attachment` |

And these against `AttachPdf`, each answered with the error code shown and the message on the `file`
field:

| Request | Answer |
|---|---|
| A reference with one character changed, or Ada's reference sent by Bob, in his own organization | `422` `validation_error`: `The upload reference is not valid` |
| A reference whose file has not been uploaded yet | `422` `validation_error`: `The upload has not arrived` |
| A file over `Accept(max_bytes=...)` | `422` `validation_error`: `The upload is too large` |
| A `text/plain` file for `Accept("application/pdf")` | `422` `validation_error`: `The upload's content type is not accepted` |
| A request body over `REQUEST_UPLOAD_MAX_BYTES` | `413` `too_large`: `The request body is larger than allowed (10485760 bytes)` |
| A multipart body to a route whose action takes no `Upload`, or a `text/plain` body to `attach-pdf` | `415` `unsupported_media_type`: `This action does not accept a body of this content type` |

Two more cases are slow or hard to provoke by hand, and are covered by Bast's own tests. An expired
reference gets the same `The upload reference is not valid`. A file overwritten through its link with
a larger one after the check makes `read()` and `stream()` raise `422` `validation_error`: `The upload
changed after it was checked`.

## Things to know

- **Links are secrets.** The signature is in the URL, so access logs, proxies and chat tools can record
  it. Keep lifetimes short, never log a link, and do not paste one into a ticket. Bast never logs one.
- **An upload link can be used again** until it expires, and each upload replaces the file. Before you rely on a file
  you checked, [keep a copy of it](#check-a-file-then-keep-it).
- **Name files by id**, as above, never by a user's input.
- **Uploads that are never used stay on the disk.** Bast does not clean up `incoming/`. Give the
  bucket a lifecycle rule that expires it, or delete the original once the action has saved its copy. Do the same for
  `uploads/` only if you keep the files you need elsewhere, as `KeepAttachment` does: `AttachmentLink` serves from it.
- **Downloads are safe by default.** Only PNG, JPEG, GIF, WebP and AVIF images, PDF, `text/plain` and
  audio or video open inline. Everything else, HTML and SVG included, is an attachment, so a stored file
  cannot run script on your site.
- **Local downloads do not support `Range` requests.** A download is always the whole file.
- **Send exactly the content type the link was made for**, without added parameters such as a charset.
- **Run more than one app process?** They must share the same storage root, or use S3. A local disk is
  a folder on one machine.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `405 method_not_allowed` on `GET .../attachment-link` | Actions are `POST` over REST. Use `POST`, or a GraphQL query |
| `403` `This link is invalid or has expired` | The link expired or was altered, or `APP_KEY` changed since it was made. Request a new one |
| `400` on upload, about `Content-Type` | The client sent another type, or added a charset. Send the header from `headers` unchanged |
| `413 too_large` | The body is over `max_bytes`. Raise it (up to `UPLOAD_MAX_BYTES`) or reject larger files in the client |
| `409` on upload | The path is a folder, or another upload to the same path is still in progress |
| `408` on upload | The body did not arrive before the link expired. Request a new link |
| The link points at `127.0.0.1` | `APP_URL` is not set. Set it to the public address |
| `ValueError: max_bytes must be from 1 to UPLOAD_MAX_BYTES ...` | Lower `max_bytes`, or raise `UPLOAD_MAX_BYTES` |
| `reference` is `null` in the ticket | The link was made with no caller to bind it to: an anonymous caller, no context, or no usable `APP_KEY`. Make the link in an action the user calls, with `APP_KEY` set |
| `The upload reference is not valid` | The reference expired, was altered, or belongs to another user or organization. A reference made in a system context works only for that system actor. Request a new link |
| `The upload has not arrived` | Upload to the link first, then call the action |
| `413` `The request body is larger than allowed` | The request is over `REQUEST_UPLOAD_MAX_BYTES`. Upload by link instead, or raise the setting |
| `415 unsupported_media_type` | Multipart went to an action with no `Upload` parameter, or the body is neither JSON nor multipart |

## Related

- [The storage feature](../features/storage.md)
- [Use S3, Spaces or MinIO](s3.md)
- [Attachments tutorial](../tutorial/attachments.md)
- [Testing jobs, mail and storage](../testing/jobs-mail-storage.md#storage)
