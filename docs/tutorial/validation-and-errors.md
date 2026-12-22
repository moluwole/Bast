# Validation and errors

!!! note "Where we are in the notes app"
    **Start:** the end of [Policies](../policies.md): people see and edit only their own notes, and a
    pinned note is locked. **End of this page:** titles are trimmed and checked, a refused call tells
    the client which field is wrong, and a notebook holds at most three pinned notes per author.
    Arriving here first? The start state is the notes app after chapter 5. The
    [finished app](https://github.com/moluwole/Bast/tree/main/examples/notes) has every file in
    its end state, and the code on this page is taken from it.

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Configuration](../configuration.md#turning-on-the-database-and-sign-in) again for a fresh one.

Until now the notes app has refused bad calls only because a field type or a policy said no. Real
clients send blank titles, duplicate titles and ids that do not exist, and they need answers they can
act on. This chapter shows where Bast checks input, how your own code refuses a call, and what the
client receives over REST and over GraphQL.

## Where a call is checked

A call can be refused at five points. Each has its own status and `code`, so a client can tell them
apart:

| Step | Refuses when | Status | `code` |
|---|---|---|---|
| Caller | A token is present but invalid | 401 | `unauthenticated` |
| Caller | A token was valid and has expired | 401 | `session_expired` |
| Input | The body is not JSON, a type is wrong, a field is missing, or an unknown field is sent | 422 | `validation_error` |
| Records | An id names a row that does not exist, or that this caller cannot see | 404 | `not_found` |
| Policy | The action's policy returns `False` | 403 | `forbidden` |
| Your code | `handle` raises `InvalidInput`, `NotFound` or `PolicyDenied` | 422, 404, 403 | as above |

These are steps 1 to 5 of [How a request reaches your code](../project-structure.md#how-a-request-reaches-your-code).
Everything before `handle` is Bast's. Your code runs only when the call has got that far, and
anything it raises rolls back its transaction: nothing it wrote is kept, and no events are
delivered.

## Check input with types

An action's parameters are its input rules. [Actions](../actions.md#inputs) used
`Annotated[str, Field(min_length=1, max_length=200)]` for a note's title. That still accepts `"   "`,
three spaces, as a title. This chapter replaces it with a type that trims the spaces first:

```python
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
```

`StringConstraints` is pydantic's. Bast builds its input model from your annotations, so anything
pydantic can validate behaves the same way over REST and over GraphQL. Replace `actions/notes.py`
with this file. It also makes the duplicate-title error say which field is wrong:

```python title="actions/notes.py"
--8<-- "examples/notes/actions/notes.py"
```

Restart `panther run` and send a blank title:

=== "REST"

    ```sh
    curl -s -w ' [%{http_code}]\n' localhost:8000/api/notes "${AUTH[@]}" \
      -d '{"notebook_id":1,"title":"   "}'
    ```

    ```text
    {"error":{"code":"validation_error","message":"Invalid input","details":{"title":[{"code":"string_too_short","message":"String should have at least 1 character"}]}}} [422]
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { createNote(notebookId: 1, title: \"   \") { id } }"}'
    ```

    ```json
    {"data":{"createNote":null},"errors":[{"message":"Invalid input","locations":[{"line":1,"column":12}],"path":["createNote"],"extensions":{"code":"validation_error","details":{"title":[{"code":"string_too_short","message":"String should have at least 1 character"}]}}}]}
    ```

A title with spaces around it is stored without them:

```sh
curl -s localhost:8000/api/notes "${AUTH[@]}" -d '{"notebook_id":1,"title":"  Groceries "}'
```

```json
{"id":2,"notebook_id":1,"title":"Groceries","body":"","pinned":false,"author_id":"1","created_at":"...","updated_at":"..."}
```

`details` maps each field that failed to a list of messages, the same on every door. A nested field's
path joins its parts with `.` (`items.0.title`). The error does not echo back the value the client sent
(a few of pydantic's messages quote a short part of it, such as a bad character in a UUID).
Two more cases, both refused before your code runs:

```sh
curl -s localhost:8000/api/notes "${AUTH[@]}" -d '{"notebook_id":1,"title":"X","pinned":true}'
```

```json
{"error":{"code":"validation_error","message":"Invalid input","details":{"pinned":[{"code":"extra_forbidden","message":"Extra inputs are not permitted"}]}}}
```

```sh
curl -s localhost:8000/api/notes "${AUTH[@]}" -d '{"notebook_id":1,'
```

```json
{"error":{"code":"validation_error","message":"The request body is not valid JSON","details":null}}
```

## Refuse a rule with `InvalidInput`

Some rules cannot be written as a type, because they depend on the database. A title must be unique
within a notebook, for one author. `CreateNote` already counts the author's notes with that title
(the scope narrows the count to the caller's notes). Now it raises `InvalidInput` with `details`
naming the field, in a shape a form can show next to the input:

```python
raise InvalidInput(
    "This notebook already has a note with that title",
    details={"title": {"code": "title_taken", "message": "Already used in this notebook"}},
)
```

`details` has the same shape as the type check's: field to a list of entries, each a `code` for programs and a
`message` for people. Give a field one entry, as here, or a list of them; a bare message is accepted too, with
the code `invalid`. Any other shape is a `TypeError` where the error is built, so a client can always mark the
failing field the same way, and translate or branch on its code. See
[Validation error details](../reference/errors.md#validation-error-details).

=== "REST"

    ```sh
    curl -s -w ' [%{http_code}]\n' localhost:8000/api/notes "${AUTH[@]}" \
      -d '{"notebook_id":1,"title":"Plan the week"}'
    ```

    ```text
    {"error":{"code":"validation_error","message":"This notebook already has a note with that title","details":{"title":[{"code":"title_taken","message":"Already used in this notebook"}]}}} [422]
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { createNote(notebookId: 1, title: \"Plan the week\") { id } }"}'
    ```

    ```json
    {"data":{"createNote":null},"errors":[{"message":"This notebook already has a note with that title","locations":[{"line":1,"column":12}],"path":["createNote"],"extensions":{"code":"validation_error","details":{"title":[{"code":"title_taken","message":"Already used in this notebook"}]}}}]}
    ```

Over GraphQL the HTTP status is always 200. The failed field is `null`, and the error's
`extensions` carry the same `code` and `details` that REST puts in the body.

## Add a business rule: three pins

Pinning is where the notes app needs a rule of its own: a notebook may hold at most three pinned
notes per author. The count reads the database, so it belongs in `handle`. Replace
`actions/pin_note.py`:

```python title="actions/pin_note.py"
--8<-- "examples/notes/actions/pin_note.py"
```

Two details are worth reading:

- **Pinning twice is harmless.** A note that is already pinned is returned as it is, without
  emitting the event again. A client that retries after a timeout cannot cause two events.
- **The count sees the caller's notes only.** `Note.where(...)` goes through the `own_notes_only`
  scope from [Policies](../policies.md#scopes), so each author has their own three.

Restart the server, then fill the notebook. Note 1 is already pinned from chapter 4. Create three
more notes (they get ids 3, 4 and 5 after the "Groceries" note above), and pin two of them:

```sh
for title in Two Three Four; do
  curl -s localhost:8000/api/notes "${AUTH[@]}" -d "{\"notebook_id\":1,\"title\":\"$title\"}" | jq -c '{id, title}'
done
for id in 2 3; do curl -s -X POST localhost:8000/api/notes/$id/pin "${AUTH[@]}" | jq -c '{id, pinned}'; done
```

```json
{"id":3,"title":"Two"}
{"id":4,"title":"Three"}
{"id":5,"title":"Four"}
{"id":2,"pinned":true}
{"id":3,"pinned":true}
```

Three notes are pinned now (1, 2 and 3). Pin a fourth:

=== "REST"

    ```sh
    curl -s -w ' [%{http_code}]\n' -X POST localhost:8000/api/notes/5/pin "${AUTH[@]}"
    ```

    ```text
    {"error":{"code":"validation_error","message":"A notebook can hold at most 3 pinned notes","details":{"note_id":[{"code":"too_many_pinned","message":"Unpin another note in this notebook first"}]}}} [422]
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { pinNote(noteId: 5) { id pinned } }"}'
    ```

    ```json
    {"data":{"pinNote":null},"errors":[{"message":"A notebook can hold at most 3 pinned notes","locations":[{"line":1,"column":12}],"path":["pinNote"],"extensions":{"code":"validation_error","details":{"note_id":[{"code":"too_many_pinned","message":"Unpin another note in this notebook first"}]}}}]}
    ```

The refused call wrote nothing: note 5 is still unpinned. The notes app has no action to unpin a
note, so the advice in the message is something you cannot yet follow. An `UnpinNote` action beside
`PinNote` is a short exercise that uses everything in [Actions](../actions.md).

## Return a problem the form can show

`InvalidInput` fails the call. That suits a client that only needs to know the call was refused. A form
often wants more: the call's answer, with a list of problems to show beside the inputs. For that, return the
problems in the result instead of raising. Each is a `Problem` with an UPPER_CASE code that a subclass of
`bast.ErrorCodes` declares.

Here is the duplicate-title rule written that way. It is a sketch of the other shape, not a change to
`actions/notes.py`: the notes app keeps raising, as above. `Title` is the type from
[Check input with types](#check-input-with-types).

```python
from pydantic import BaseModel

import bast
from bast import Action, Context, Problem, UserError, user_errors

from models.notes import Note, Notebook


class NoteCode(bast.ErrorCodes):
    TITLE_TAKEN = "TITLE_TAKEN"


class CreateNotePayload(BaseModel):
    """The new note's id, or the problems that stopped it."""

    note_id: int | None
    errors: list[UserError]


class CreateNote(Action):
    """Write a new note in a notebook, or say what is wrong with it."""

    policy = "notes.create"
    path = "/notes"

    async def handle(self, ctx: Context, notebook: Notebook, title: Title, body: str = "") -> CreateNotePayload:
        if await Note.where(notebook_id=notebook.id, title=title).count():
            problem = Problem(NoteCode.TITLE_TAKEN, "This notebook already has a note with that title", field="title")
            return CreateNotePayload(note_id=None, errors=user_errors([problem]))
        note = Note(notebook_id=notebook.id, title=title, body=body, author_id=ctx.actor.id)
        await note.save()
        return CreateNotePayload(note_id=note.id, errors=[])
```

`NoteCode` has `TITLE_TAKEN` and every code Bast shares, such as `RATE_LIMITED` and `INVALID_INPUT`. A
duplicate title is now a successful call whose `errors` list is not empty:

=== "REST"

    ```sh
    curl -s -w ' [%{http_code}]\n' localhost:8000/api/notes "${AUTH[@]}" \
      -d '{"notebook_id":1,"title":"Plan the week"}'
    ```

    ```text
    {"note_id":null,"errors":[{"code":"TITLE_TAKEN","field":"title","message":"This notebook already has a note with that title","retry_after_seconds":null}]} [200]
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { createNote(notebookId: 1, title: \"Plan the week\") { noteId errors { code field message } } }"}'
    ```

    ```json
    {"data":{"createNote":{"noteId":null,"errors":[{"code":"TITLE_TAKEN","field":"title","message":"This notebook already has a note with that title"}]}}}
    ```

Three things change when you return rather than raise:

- **The call succeeds, and its transaction commits.** Anything `handle` wrote before it returned the problem
  is kept. That is why the check comes first and `note.save()` comes after it. If a write must not be kept,
  raise instead. The call is audited as succeeded too, so raise a refusal you need in the audit log, such
  as a failed sign-in.
- **The client reads `errors`, not the status.** Over REST the status is the action's usual one. Over
  GraphQL the problems are in `data`, and the body has no `errors` array of its own.
- **A typo in a code fails loudly.** `Problem("TITLE_TAKN", ...)` is a `ConfigurationError`, and the call
  fails as `internal_error`. A code no `ErrorCodes` class declares is never sent, whichever builder Bast
  offers makes the `UserError` (the constructor, `from_problem`, `user_errors`, `model_construct`,
  `model_copy`, `copy`).

Raise when the call cannot go on (a missing note, a policy that says no). Return when a person can fix it in
the form. [Two kinds of error](../reference/errors.md#two-kinds-of-error-raise-or-return) has the full
comparison, every rule of an `ErrorCodes` class and the shape on every door.

## Checking text and phone numbers

Two checks that every app needs ship with Bast, so you do not write them again. Each returns `(value, problems)`
and never raises for bad input, so an action can answer the problems as `user_errors`, as above. Import them from
`bast.validation`.

`clean_text` strips a required single-line value such as a name and refuses it when it is empty, too long,
or holds a character that is invisible or reorders the text:

```python
from bast.validation import clean_phone_number, clean_text

name, problems = clean_text("  Ada Lovelace ", field="name", label="a name", max_length=80)
assert (name, problems) == ("Ada Lovelace", [])

name, problems = clean_text("Ada\nLovelace", field="name", label="a name", max_length=80)
assert problems[0].code == "INVALID_INPUT" and problems[0].field == "name"
```

It returns the text normalised to NFC, and counts the length of that form, so an `e` followed by a combining
accent is one character. It refuses a control character (a line break, a tab, NUL), a lone surrogate, a line or
paragraph separator, every invisible format character (a text-direction control or mark, a zero-width space, a
byte order mark, a soft hyphen, a tag), a private-use character, an unassigned code point or noncharacter, a
Hangul filler, the combining grapheme joiner, the two Khmer vowels Unicode says not to use (U+17B4 and U+17B5),
the blank Braille pattern, and text with no letter or digit in it. The England, Scotland and Wales flag emoji are
refused too, because they are built from tag characters. The two joiners, ZWNJ and ZWJ, are allowed: Persian
and Indic names need them, and so do emoji such as a family. Variation selectors are allowed, because emoji,
kanji variants and Mongolian need them.

It does not catch everything that can mislead a reader: a letter from another script that looks like a Latin one
(a Cyrillic `a` in `Ada`) passes, and so do variation selectors and stacked combining marks, which `max_length`
bounds. A character newer than your Python's Unicode database
counts as unassigned, so it is refused until you upgrade Python. A value far longer than `max_length` is refused
before it is read through. A `raw` that is not a `str` raises `TypeError`, and a `max_length` that is not a whole
number of at least 1 raises `ValueError`: those are bugs in your code, not bad input.

`clean_phone_number` returns the number in E.164 form, a `+` and 8 to 15 digits, so
at most `MAX_PHONE_LENGTH` (16) characters. Like `clean_text`, it takes the field its problem is about, as
your API spells it:

```python
number, problems = clean_phone_number("+44 (20) 7946-0958", field="phone")
assert (number, problems) == ("+442079460958", [])

number, problems = clean_phone_number("0044 20 7946 0958", field="phone")
assert problems[0].code == "INVALID_PHONE_NUMBER" and problems[0].field == "phone"
```

Spaces, dashes, dots and round brackets are removed, and nothing else: a non-breaking hyphen, an en dash, a
minus sign or square brackets make the number invalid. A leading `00` is not read as `+`, and only ASCII digits
count. It checks the shape, not whether the number exists: that needs a numbering-plan library.

Both are in the [reference](../reference/money-and-validation.md). For money, see
[Store and check money](../how-to/money.md).

## The other refusals

Your code can raise `NotFound` and `PolicyDenied` in the same way (see [Errors](../actions.md#errors)),
and Bast raises them for you when a record is missing or a policy says no. These three calls are
all refused before your code runs:

```sh
curl -s -w ' [%{http_code}]\n' -X POST localhost:8000/api/notes/99/pin "${AUTH[@]}"
curl -s -w ' [%{http_code}]\n' -X PATCH localhost:8000/api/notes/1 "${AUTH[@]}" -d '{"title":"x"}'
curl -s -w ' [%{http_code}]\n' -X DELETE localhost:8000/api/notes/1 "${AUTH[@]}"
```

```text
{"error":{"code":"not_found","message":"Note not found","details":null}} [404]
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}} [403]
{"error":{"code":"method_not_allowed","message":"Method not allowed","details":null}} [405]
```

Note 99 does not exist. Note 1 is pinned, so `notes.update` refuses the edit. `DELETE` is a `405`
because `Note` does not list `delete` in `expose`.

A client can handle every refusal in three steps:

1. Read the HTTP status over REST, or `extensions.code` over GraphQL.
2. Show `message` to a person, or `details` to mark the fields at fault.
3. Treat `401` as "sign in again", and never retry a `403`, `404` or `422` unchanged.

An exception that is not one of Bast's errors is a bug as far as the caller is concerned. They get
`500 internal_error` with the message `Internal server error`, and the details go to your server log
(see [Errors](../actions.md#errors)).

!!! warning "The generated `PATCH` checks types and lengths only"
    `PATCH /api/notes/{id}` takes any string as a title, including an empty one. The generated
    create and update check each field's type and refuse text longer than its `max_length`, with
    `422 validation_error`, but `Note.title` has no `max_length`, and no model field can say "not
    blank". A rule like that belongs in an action, as in `CreateNote`. To apply the same rules to edits, take `update` out of `Note`'s
    `expose` and write an action of your own.

## The notes app so far

```text
notes/
├── actions/notes.py       Title (trimmed, 1 to 200 characters); CreateNote with field-level details
├── actions/pin_note.py    PinNote: idempotent, at most three pinned per author per notebook
└── (models, policies, config and the rest, as at the end of Policies)
```

There is no migration: nothing about the tables changed.

**Next:** [Teams](organizations.md) turns on organizations, so that several people can share
notebooks without seeing each other's notes.
