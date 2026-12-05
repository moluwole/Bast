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
        return f"attachments/note-{note.id}.pdf"  # name files by id, never by a person's data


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
    {"url":"http://127.0.0.1:8000/storage/local/attachments/note-2.pdf?expires=1796430351&content_type=application%2Fpdf&max_bytes=2000000&signature=...","method":"PUT","headers":{"Content-Type":"application/pdf"},"fields":{}}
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
    {"url":"http://127.0.0.1:8000/storage/local/attachments/note-2.pdf?expires=1796430051&filename=note-2.pdf&signature=...","expires_in":300}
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

## Reading and writing files from your own code

Inside an action or a job, `disk()` is the default disk:

```python
from bast.storage import disk

stored = await disk().put("reports/q1.csv", data, content_type="text/csv")  # bytes, or an async iterator
body = await disk().read("reports/q1.csv")           # FileNotFoundError when there is none
await disk().exists("reports/q1.csv")                # True or False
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

## Things to know

- **Links are secrets.** The signature is in the URL, so access logs, proxies and chat tools can record
  it. Keep lifetimes short, never log a link, and do not paste one into a ticket. Bast never logs one.
- **A local upload link can be used again** until it expires, and each upload replaces the file.
- **Name files by id**, as above, never by a user's input.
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

## Related

- [The storage feature](../features/storage.md)
- [Use S3, Spaces or MinIO](s3.md)
- [Attachments tutorial](../tutorial/attachments.md)
- [Testing jobs, mail and storage](../testing/jobs-mail-storage.md#storage)
