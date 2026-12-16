# Protect an action

Every action and every exposed model operation names a policy, and Bast checks it before your code
runs, over REST and GraphQL alike. This page restricts one action to the right callers: by role, by
ownership, and by which rows a caller can see at all.

## Before you start

- An app with the `auth` feature on, so callers can sign in.
- An action or an exposed model operation that needs restricting. The examples use a `Note` model
  (`expose = ["list", "get", "update"]`) and a `PinNote` action.
- The idea of a policy and a scope. [Policies](../policies.md) teaches both from the start.

## Steps

1. **Name the policy on the action.** An action says which rule guards it:

    ```python
    # actions/pin_note.py
    from bast import Action, Context

    from models.notes import Note


    class PinNote(Action):
        """Pin a note to the top of its notebook."""

        policy = "notes.pin"

        async def handle(self, ctx: Context, note: Note) -> Note:
            note.pinned = True
            await note.save()
            return note
    ```

    An action with no `policy` stops the app at start-up. Use `policy = "public"` to allow everyone
    on purpose, or `policy = "authenticated"` for any signed-in caller. Names for exposed model
    operations are fixed: `<plural>.<operation>`, such as `notes.update`.

2. **Register the policy.** A policy is a function of `(actor, record)` that returns a real `bool`:

    ```python
    # policies/notes.py
    from bast import Actor, policy

    from models.notes import Note


    @policy("notes.pin")
    def owns(actor: Actor, note: Note | None) -> bool:
        return actor.type == "user" and note is not None and note.author_id == actor.id
    ```

    `record` is the loaded record for an action with a record parameter, and `None` otherwise (a
    `list`, a `create`, an action with no record parameter), so handle `None`. Check `actor.type`
    as well as the id: an API key can have the same id as a user.

    To guard by role instead, ask the actor:

    ```python
    # policies/notes.py
    @policy("notebooks.archive")
    def managers_archive(actor: Actor, notebook: object | None) -> bool:
        return actor.has_role("owner") or actor.has_role("manager")
    ```

    A system actor (`bast.system(...)`, used by jobs and scripts) holds every role, so a role-only rule
    lets it through. Check `actor.type` if that is not what you want. To use one function for several
    names, call `policy("notes.get")(owns)`.

3. **Narrow what a caller can see with a scope.** A policy decides about one call. A scope removes rows
   from every query the caller makes, before the policy sees them:

    ```python
    # policies/notes.py
    from bast import Query, scope


    @scope(Note)
    def own_notes_only(actor: Actor, query: Query[Note]) -> Query[Note]:
        if actor.type != "user":
            return query.where(id__in=[])
        return query.where(author_id=actor.id)
    ```

    A scope can only add conditions. Several scopes on one model all apply. System actors skip scopes,
    but not policies. Scopes also apply to the queries your own actions make with `Note.query()`.

4. **Refuse from inside an action when the rule depends on the input.** Check another named policy
   against a second record with `policies.check`, or raise `PolicyDenied` yourself. Both answer `403`:

    ```python
    # actions/move_note.py (inside handle)
    from bast import PolicyDenied, policies

    await policies.check("notebooks.get", ctx.actor, notebook)  # raises PolicyDenied when it says no
    if note.pinned:
        raise PolicyDenied("Unpin the note first")
    ```

5. **Start the app.** Bast lists every policy name that is used but not registered, all at once:

    ```text
    ConfigurationError: Unregistered policies: notes.get, notes.update. Register each with @bast.policy("<name>") (or run 'panther create:policy <Name>')
    ```

    `panther create:policy PinNote` writes a starting file, `policies/pin_note.py`, that lets any
    signed-in caller through. Tighten it before you ship.

## What each caller gets: 401, 403 or 404

The record is loaded, through the scopes and the caller's organization, before the policy runs.

| Situation | Status | `code` |
|---|---|---|
| Credentials are present but invalid | 401 | `unauthenticated` |
| A token was valid and has expired | 401 | `session_expired` |
| The record does not exist, is in another organization, or a scope hides it | 404 | `not_found` |
| The policy returned `False`, or your code raised `PolicyDenied` | 403 | `forbidden` |
| The `X-Organization` header names an organization the caller is not in | 403 | `forbidden` |

So 404 means "for you, it does not exist" and 403 means "you can see it, but may not do this". No
credentials at all is not a 401: the caller is anonymous, and your policy decides (the
`authenticated` built-in refuses it with 403).

## Verify

Sign up, make a note, then call the action as its author and as someone else:

```sh
# the author
curl -s -X POST localhost:8000/api/notes/1/pin -H "Authorization: Bearer $ADA"
# someone else
curl -s -X POST localhost:8000/api/notes/1/pin -H "Authorization: Bearer $BOB"
```

The first answers `200` with the note. The second answers `404` with `{"error":{"code":"not_found",...}}`
because the scope hides the note from Bob, so `owns` never ran. To see `403`, pin the note and then `PATCH` it as Ada (the notes example refuses edits to a pinned note).
[Testing auth, policies and tenancy](../testing/auth-and-tenancy.md) runs each of these cases
as code.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Unregistered policies: ...` at start-up | A name an action or `expose` uses has no `@policy`. Register it |
| `Policy 'notes.pin' is already registered` | Two files register the same name, often a generated file and yours. Delete one |
| An error about the policy's return value | The policy returned something other than `True` or `False`. Return a `bool` |
| 404 where you expected 403 | A scope or the organization hides the record. That is intended |
| 403 on every call, even for you | No token was sent, so you are anonymous. Send `Authorization: Bearer <token>` |
| 401 `Invalid or expired access token` | The access token is wrong. Log in again |
| 401 `session_expired` | Access tokens last 15 minutes. Log in again, or use the refresh token |

## Related

- [Policies](../policies.md): the full lesson, with the notes app's rules
- [Testing auth, policies and tenancy](../testing/auth-and-tenancy.md)
- [Manage API keys and roles](api-keys-and-roles.md)
- [Add organizations to an existing app](add-organizations.md)
