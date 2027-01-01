# Attachments

!!! note "Where we are in the notes app"
    **Start:** the end of [Background work](background-work.md): `jobs` is on, Redis and a worker are
    running, and pinning a note mails a digest. **End of this page:** the `storage` feature is on and a
    note can carry files. The author asks for an upload link, sends the bytes straight to the disk,
    and asks for a download link later. Files are private to their author and to their organization.
    Arriving here first? Copy
    [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Teams](organizations.md#name-the-organization-in-every-call) again for a fresh one.

A file does not belong in a JSON body, and it should not pass through your action either: a large
upload would tie up the app, and a download would need its own access check on every byte. Bast's
`storage` feature keeps files on a **disk** (a folder on this machine, or an S3-compatible bucket in
production) and gives out **links**: a URL that works without signing in until it expires. An action
decides who gets a link. The file itself goes between the client and the disk.

## The plan

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Notes app
    participant D as Disk
    C->>A: POST /api/notes/1/attach-file (filename, content type)
    A->>A: policy, then record the file and make an upload link
    A-->>C: file id and upload link
    C->>D: PUT the bytes to the link
    C->>A: POST /api/note-files/1/download-file
    A->>A: policy, then make a download link
    A-->>C: download link (5 minutes)
    C->>D: GET the link
```

For a local disk Bast serves the links itself, at `/storage/<disk>/<path>`. An S3 disk sends the
client to the bucket instead, and the app never sees the bytes in either case.

## Turn it on

```python
# config/app.py
features: list[str] = ["database", "auth", "organizations", "jobs", "mail", "storage"]
```

A local disk needs `APP_KEY` (links are signed with a key derived from it), which the app has. It
also needs to know where it is reached, because a link is a full URL. Until you say, Bast uses
`http://127.0.0.1:8000` and warns at start-up:

```text
APP_URL is still the default (http://127.0.0.1:8000): the links of local disk 'local' point there. Set APP_URL to where the app is reached
```

On your machine the default is right as long as the app listens on port 8000, and you can ignore the
warning while you develop: it fires whenever `APP_URL` equals the default, even if you set it yourself.
If you run with another port (`panther run --port 8100`), set `APP_URL` to match, or the links point
at the wrong server. In production it must be the
public address ([Shipping](shipping.md)). Files go under `storage/files/`, with each file's content type in `storage/meta/`, relative to where
each process starts, unless you set `STORAGE_ROOT`. Write the address down in `.env` so you remember it:

```sh
echo 'APP_URL=http://127.0.0.1:8000' >> .env
```

Add `storage/` to `.gitignore`: uploaded files are not source code.

## A model for the file's record

The disk holds bytes. The database holds the facts about them: whose file it is, what it is called,
and where on the disk it lives. A new model, `NoteFile`, in its own file:

```python title="models/files.py"
--8<-- "examples/notes/models/files.py"
```

- `path` is **hidden**. It is the file's place on the disk, which only your code needs. Clients never
  see it, so it cannot be turned into a link they were not given.
- Every field the client does not choose is **read-only**, so the generated `list` and `get` cannot
  be used to rewrite it, and `NoteFile` exposes only those two operations. Files are created by an
  action.

Create the table:

```sh
panther migration:create -m files
panther migration:run
```

```text
Created migrations/versions/20261205_4e48f358406d_files.py
Migrated to head
```

## Two actions: attach and download

```python title="actions/files.py"
--8<-- "examples/notes/actions/files.py"
```

Read them in this order:

1. **`AttachFile` takes the note as a record parameter.** The first record parameter is what the policy
   receives, so `notes.attach` is the author-only rule that `notes.pin` already uses, and another
   person's note is `404`.
2. **The path never comes from the client.** The file's name on the disk is `notes/<note id>/<random>`.
   The client's file name is stored in the database, and used only as the download name. A client
   cannot make a path with `..` in it, or overwrite another note's file.
3. **The content type is a closed list.** A `Literal` of four types. Anything else is a `422` before
   your code runs, so the app never has to decide whether an executable is acceptable.
4. **`upload_link` needs a content type and a size limit.** `content_type` and `max_bytes` are required.
   `max_bytes` has to be at most `UPLOAD_MAX_BYTES`, which is 10 MB unless you change it; here it is 2 MB.
   `expires_in` is optional and defaults to 15 minutes; the action sets ten.
5. **`DownloadFile` checks that the file arrived.** An upload link can be made and never used, so the
   action checks `disk().exists(...)` and answers `404` if there is nothing yet.
6. **`disk()` is the organization's view of the disk.** With `organizations` on, every path is stored
   under `org-<id>/`, and a view cannot reach another organization's files, whatever path it is given.

`DownloadFile` sets `mutates = False`, so over GraphQL it is a query. Both actions need policies,
and the file records need a scope, as notes do. This file is new:

```python title="policies/files.py"
--8<-- "examples/notes/policies/files.py"
```

And one more line in `policies/notes.py`, next to `notes.pin`, for the attach action:

```python
policy("notes.attach")(owns)  # Attachments: only the author attaches files
```

Restart `panther run` and the worker.

## Attach a file

Make a file to upload, then ask for a link for note 1:

=== "REST"

    ```sh
    echo "Mon: write docs, then ship them." > agenda.txt
    curl -s -X POST localhost:8000/api/notes/1/attach-file "${AUTH[@]}" \
      -d '{"filename":"agenda.txt","content_type":"text/plain"}' | tee ticket.json
    ```

    ```json
    {"file_id":1,"url":"http://127.0.0.1:8000/storage/local/org-1/notes/1/e2308aec4b68b7b6?expires=1796428882&content_type=text%2Fplain&max_bytes=2000000&signature=9eb2ZbBOWd2_t1Z4uk33swm-UR6YafTi1LvERDGIhi0","method":"PUT","headers":{"Content-Type":"text/plain"},"expires_at":"2026-12-05T00:01:22Z"}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { attachFile(noteId: 1, filename: \"agenda.txt\", contentType: \"text/plain\") { fileId url method headers expiresAt } }"}'
    ```

    `UploadTicket` is a Pydantic model, so it is an object type and you select its fields. They are the
    five keys of the REST body in camelCase: `fileId`, `url`, `method`, `headers` and `expiresAt`. (`headers`
    is a `dict`, so it is the `JSON` scalar and comes back whole.)

The link is signed for this one path, this one content type and this size limit, and it is good for
ten minutes. Now upload the bytes. This is plain HTTP, not an API call, so there is no token and no
organization header: the signature in the URL is the permission.

```sh
URL=$(jq -r .url ticket.json)
curl -s -w ' [%{http_code}]\n' -X PUT -H 'Content-Type: text/plain' --data-binary @agenda.txt "$URL"
```

```text
 [200]
```

The disk checks what it was told to expect. A body of another type, or a larger one, is refused and
nothing is stored:

```sh
curl -s -w ' [%{http_code}]\n' -X PUT -H 'Content-Type: image/png' --data-binary @agenda.txt "$URL"
```

```text
{"error":{"code":"bad_request","message":"The upload's Content-Type must be the one the link was made for","details":null}} [400]
```

A body over 2,000,000 bytes is a `413` (`too_large`: "The upload is larger than this link allows
(2000000 bytes)"). A link can be used again until it expires; each upload replaces the file.

## Download it

Ask for a download link. The file is Ada's, so she gets one:

=== "REST"

    ```sh
    curl -s -X POST localhost:8000/api/note-files/1/download-file "${AUTH[@]}"
    ```

    ```json
    {"url":"http://127.0.0.1:8000/storage/local/org-1/notes/1/e2308aec4b68b7b6?expires=1796428583&filename=agenda.txt&signature=a1ykbADPt2gdJ23qj1G-mga91US1th7YO3g4o7c9nP4","expires_in":300}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" -d '{"query":"{ downloadFile(noteFileId: 1) { url expiresIn } }"}'
    ```

    ```json
    {"data":{"downloadFile":{"url":"http://127.0.0.1:8000/storage/local/org-1/notes/1/e2308aec4b68b7b6?expires=1796428583&filename=agenda.txt&signature=a1ykbADPt2gdJ23qj1G-mga91US1th7YO3g4o7c9nP4","expiresIn":300}}}
    ```

The route is `/api/note-files/{id}/download-file`: the plural in a URL is the model's name with a
hyphen, and the verb is the class name, `DownloadFile`, as [Actions](../actions.md#routes) explains.
Fetch the link without any credentials:

```sh
curl -i "$(jq -r .url dl.json)"
```

```text
HTTP/1.1 200 OK
content-type: text/plain
content-length: 33
x-content-type-options: nosniff
referrer-policy: no-referrer
cache-control: private, no-store
content-security-policy: sandbox; default-src 'none'
content-disposition: attachment; filename="agenda.txt"; filename*=UTF-8''agenda.txt

Mon: write docs, then ship them.
```

(`dl.json` holds the download answer from the call above.) The download always carries
`nosniff`, a sandbox policy and an `attachment` disposition with the stored file name, so a stored HTML
file cannot run script on your site. Change one character of the signature, or wait five minutes,
and the same URL is refused:

```text
{"error":{"code":"forbidden","message":"This link is invalid or has expired","details":null}} [403]
```

Every problem with a link answers this one `403`, whether or not the file exists.

## Who can see a file

The file records are listed and read like any model, with the scope and policies you wrote:

=== "REST"

    ```sh
    curl -s localhost:8000/api/note-files "${AUTH[@]}"
    ```

    ```json
    {"items":[{"id":1,"note_id":1,"filename":"agenda.txt","content_type":"text/plain","author_id":"1","organization_id":1,"created_at":"...","updated_at":"..."}],"next_cursor":null}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"{ noteFiles { items { id filename note { title } } } }"}'
    ```

    ```json
    {"data":{"noteFiles":{"items":[{"id":1,"filename":"agenda.txt","note":{"title":"Plan the week"}}]}}}
    ```

`path` is not in the record. Bob, in the same organization, can neither attach a file to Ada's note nor
download hers, and both answers are `404`, because the scopes hide them:

```text
{"error":{"code":"not_found","message":"NoteFile not found","details":null}} [404]
{"error":{"code":"not_found","message":"Note not found","details":null}} [404]
```

A user in another organization cannot reach the file either: their disk view has a different prefix.

## Limits, and what is left over

- **Bast checks links, not file contents.** The disk enforces the content type you signed and the size
  limit, but a file that says it is `text/plain` is whatever bytes the client sent. Scan or convert
  uploads if that matters.
- **Local links point at one machine.** A local disk is for development and small apps. With several
  app servers, or workers on other machines, use an S3-compatible disk ([Use S3, Spaces or
  MinIO](../how-to/s3.md)); the actions in this chapter do not change.
- **An upload link can be made and never used.** The record exists, and the file never arrives. The
  download action copes with that, but the record stays. [Shipping](shipping.md) adds a scheduled
  job that removes such records.
- **Download links are secrets.** They carry their signature in the URL, so your proxy logs record
  them. Keep lifetimes short, as here.

The [Storage](../features/storage.md) pages cover the rest: S3 disks, upload methods for browsers,
and the full list of what is never logged.

## The notes app so far

```text
notes/
├── config/app.py           features = [..., "jobs", "mail", "storage"]
├── models/files.py         NoteFile
├── actions/files.py        AttachFile, DownloadFile
├── policies/files.py       list, get and download for the file's author, and the own_files_only scope
├── policies/notes.py       notes.attach
├── .env                    APP_URL=http://127.0.0.1:8000
├── storage/                the files (add it to .gitignore)
└── migrations/             ..., files
```

**Next:** [Testing](testing.md) puts the whole app under automated tests.
