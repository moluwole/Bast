# Notifications

The `notifications` feature tells users that something happened: by **mail**, in an **in-app list**
the user's client can show, or both. You write one class per kind of notification and call `notify`
from an action. Use it for "your invoice was paid" and "you were added to a project". It does not push
to a browser, send SMS or mobile push messages, or let users choose what they receive
([below](#what-it-does-not-do)).

## Turning it on

```python
# config/app.py
features = ["database", "auth", "notifications", "mail"]
```

Needs: `database` and `auth`. A notification that sends mail needs `mail` on as well (the console
mailer is enough to start). With `organizations` on, each in-app notification records the organization it
was sent in ([Organizations](#organizations)). There are no settings. The in-app list is a table, so run
`panther migration:create` and `panther migration:run` after you turn the feature on.

A project made with `panther new` lists the `notifications` package in `Bast(modules=[...])` in
`app.py` and has an empty `notifications/` package. A project made before the feature existed does not:
add `"notifications"` to the `modules` list yourself (`Bast(modules=["models", "policies", "actions",
"notifications"])`). Bast imports every file of a listed package at start-up, and the check that refuses
a mail notification while `mail` is off ([below](#mail)) sees only classes in those packages.

## A basic example

`panther create:notification InvoicePaid` writes `notifications/invoice_paid.py` with both channels
filled in. This is a finished one:

```python title="notifications/invoice_paid.py"
from typing import TYPE_CHECKING

from bast.notifications import InAppContent, MailContent, Notification

if TYPE_CHECKING:
    from bast.auth.models import User


class InvoicePaid(Notification):
    """Sent to the person who raised an invoice when it is paid."""

    channels = ("mail", "in_app")

    def __init__(self, number: str, invoice_id: int) -> None:
        self.number = number
        self.invoice_id = invoice_id

    def to_mail(self, user: "User") -> MailContent:
        return MailContent(subject=f"Invoice {self.number} paid", text="Thank you.")

    def to_in_app(self, user: "User") -> InAppContent:
        return InAppContent(
            title=f"Invoice {self.number} paid",
            data={"invoice_id": self.invoice_id},   # for the client: an id to link to
        )
```

Send it with `notify`, from an action:

```python title="actions/mark_invoice_paid.py"
from bast import Action, Context
from bast.notifications import notify

from models.invoice import Invoice
from notifications.invoice_paid import InvoicePaid


class MarkInvoicePaid(Action):
    """Mark an invoice paid and tell its owner."""

    policy = "invoices.mark_paid"

    async def handle(self, ctx: Context, invoice: Invoice) -> Invoice:
        invoice.paid = True
        await invoice.save()
        await notify(invoice.owner_id, InvoicePaid(invoice.number, invoice.id))
        return invoice
```

`notify(recipients, notification)` takes a `User`, a user id, or a list of either. If the action fails
and rolls back, no row is written, no mail is sent and no event is raised.

## Declaring a notification

A notification is a subclass of `Notification` with these class attributes and methods:

| Name | Meaning |
|---|---|
| `channels` | A non-empty tuple of `"mail"` and/or `"in_app"`. The default is `("in_app",)`. |
| `kind` | A name clients can switch on, stored with each in-app copy. By default the class name in snake case (`InvoicePaid` is `invoice_paid`). At most 128 characters. |
| `to_mail(user)` | Returns a `MailContent` (subject, `text` and/or `html`, optional `mailer`). Required when `channels` lists `"mail"`. |
| `to_in_app(user)` | Returns an `InAppContent` (title of at most 255 characters, optional `body`, and `data`). Required when `channels` lists `"in_app"`. |

`to_mail` and `to_in_app` may be `async`. They run once for each recipient, with that recipient's `User`.

`data` is a JSON object the client can use, such as an id to link to. It holds at most 16 KiB of JSON, nested
at most 32 levels deep. Its integers must fit in 64 bits (-2^63 to 2^63 - 1): bigger ones cannot be sent back
to the client. It is copied when the content is built. No text may hold a NUL character (`\x00`), which
PostgreSQL cannot store: not the title, body, subject, `text`, `html` or mailer name, and not a key or a value
inside `data`. Content that breaks one of these rules is `InvalidInput`.

A class is checked where it is defined, so a mistake stops startup instead of the first send: no channel, an
unknown or repeated channel, a listed channel without its `to_*` method, or a `kind` over 128 characters,
holding a NUL character or not valid UTF-8 text is a `ConfigurationError`.

Two rules for class hierarchies:

- An intermediate base class is checked like any other class, and it inherits `channels` (the default is
  `("in_app",)`). So it must define the `to_*` method of every channel it lists or inherits, even if only
  its subclasses are ever sent. To share helpers without that, put them in a plain mixin that is not a
  `Notification`.
- `kind` is per class, not inherited. A subclass that does not set its own `kind` gets its own name in snake
  case, not its parent's. Set `kind` in the class body to choose one.

### Content

The in-app fields are stored and returned exactly as written. Bast does not escape or clean them, so a
client must show the title, body and `data` as text, never as HTML: a title built from what a user typed
could hold markup. The same goes for mail: `text` is sent as plain text, and anything you put into
`MailContent.html` is HTML, so escape every value in it that came from a user or a record with
`html.escape`. The notification `panther create:notification` writes uses `text` only.

## Sending

`await notify(user_or_users, notification)`:

- Recipients are users, user ids, or an iterable of them. Ids are looked up in one query; an unknown id is
  `InvalidInput` and nothing is sent. Inactive users are skipped. A repeated recipient gets one copy.
  More than 1000 recipients is `InvalidInput`: send a bigger fan-out in chunks, from a [job](jobs.md).
  No recipients does nothing.
- Every channel is rendered for every recipient before anything is written or sent, so a notification that
  fails to render for one user writes and sends nothing. A mail that would be refused (a bad address, an
  unknown mailer, no body) is refused before any row is saved.
- Inside an action (or a job, or a `bast.context()` block) the in-app rows are written in its transaction.
  Each new row emits a `bast.notifications.created` event once the action commits, and the mail goes out
  through [`bast.mail.send`](mail.md#sending), so it follows the same rules: after the commit, and queued
  as a job when `jobs` is on.
- Outside any context, `notify` opens one of its own as the system actor `notifications`, in the
  organization it sends in (none by default, see [Organizations](#organizations)), and commits it.
- A read-only context cannot send an in-app notification (it writes): `ConfigurationError`.

`notify` trusts its recipients: it sends to whichever users you pass, whoever is calling. When the ids come from
a request, check them first, and pass only users the caller may reach, such as the members of
`ctx.organization_id`. It does not trust an organization the same way: in a context whose actor is not a system
actor, `organization=` may only be the context's organization or `None`, and any other is `PolicyDenied`
(see [Organizations](#organizations)). The `InvalidInput` for an unknown id names the ids, so you can debug it: do not pass
its message back to a client that sent those ids, or it learns which ids are users.

### Mail

The mail channel sends a `MailContent` to each recipient's email address through the default mailer, or
through `MailContent(mailer="billing")`. With the `mail` feature off, a notification that lists `"mail"`
and is defined in one of your app's `modules` stops startup:

```text
ConfigurationError: InvoicePaid sends mail but the 'mail' feature is off: add 'mail' to features in config/app.py
```

A class defined anywhere else in the process (a test's, another app's) is not checked.

## The in-app list

With the feature on, four actions serve the signed-in user's own list. Only a user may call them: an
anonymous caller and an API key get `403`. Mail and the list are separate: a notification with only the
`mail` channel never appears in the list.

| Action | REST | GraphQL | Inputs |
|---|---|---|---|
| List | `POST /api/notifications` | `notifications` | `unread_only` (default false), `limit` (1 to 100, default 20), `before` (a cursor) |
| Unread count | `POST /api/notifications/unread-count` | `notificationsUnreadCount` | none |
| Mark one read | `POST /api/notifications/read` | `markNotificationRead` | `notification_id` |
| Mark all read | `POST /api/notifications/read-all` | `markAllNotificationsRead` | none |

All four are `POST` over REST, like every action ([Actions](../actions.md)); the inputs are the JSON body.
In GraphQL the arguments are camelCase (`unreadOnly`, `notificationId`), and each result is an object type
(`NotificationPage`, `NotificationOut`, `UnreadCount`, `MarkedRead`) that you select fields from, with
camelCase names (`nextBefore`, `createdAt`). REST keeps the snake_case keys (`next_before`, `created_at`).

=== "REST"

    ```sh
    curl -X POST http://localhost:8000/api/notifications \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"unread_only": true, "limit": 20}'
    ```

=== "GraphQL"

    ```graphql
    query {
      notifications(unreadOnly: true, limit: 20) {
        items { id organizationId kind title body data read readAt createdAt }
        nextBefore
      }
    }
    ```

    The answer has the same values as the REST body below, under camelCase names.

```json
{
  "items": [
    {
      "id": 41,
      "organization_id": null,
      "kind": "invoice_paid",
      "title": "Invoice 1042 paid",
      "body": null,
      "data": {"invoice_id": 7},
      "read": false,
      "read_at": null,
      "created_at": "2026-12-07T09:30:00.123456Z"
    }
  ],
  "next_before": null
}
```

The list is newest first. `organization_id` is the organization a notification was sent in, `null` for a
personal one. `next_before` is the cursor of the next page: pass it as `before` to get older
notifications, and stop when it is `null`. A `limit` outside 1 to 100, or a `before` or `notification_id`
outside 1 to 2^63 - 1, is a `422` (`validation_error` in GraphQL).

=== "REST"

    ```sh
    curl -X POST http://localhost:8000/api/notifications/unread-count \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
    ```

=== "GraphQL"

    ```graphql
    query { notificationsUnreadCount { count latestId } }
    ```

```json
{"count": 3, "latest_id": 41}
```

`count` is the number of unread notifications. `latest_id` is the id of the newest notification the caller
can see, read or not (`null` when there is none): it changes when one arrives even if the count does not
(the user read one and a new one came in).

=== "REST"

    ```sh
    curl -X POST http://localhost:8000/api/notifications/read \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"notification_id": 41}'
    ```

    ```sh
    curl -X POST http://localhost:8000/api/notifications/read-all \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
    ```

=== "GraphQL"

    ```graphql
    mutation { markNotificationRead(notificationId: 41) { id read readAt } }
    ```

    ```graphql
    mutation { markAllNotificationsRead { updated } }
    ```

Marking one read returns that notification, with `read` true. One already read keeps the time it was first
read. Marking all read returns `{"updated": 3}`, the number it changed. A notification that is not the
caller's, or does not exist, is `404` (`not_found` in GraphQL): the two look the same, so an id reveals
nothing about someone else's list.

### Polling

There is no push (see [Live updates](#live-updates)). A client keeps its badge current by polling:

1. Call the unread count when the app loads, whenever the window regains focus, and about every 30 seconds
   while it is visible.
2. Fetch the list only when `count` or `latest_id` differs from the last one you saw, or when the user opens
   the panel.
3. Mark a notification read when the user opens it, and use `read-all` for a "mark all read" button.

The count is one statement that reads two indexes: an index of each user's unread notifications for `count`,
and one of each user's notifications by id and organization for `latest_id`. Neither reads the user's read notifications one
by one, which is why it is the one to poll.

## Organizations

With `organizations` on, each in-app row records the organization it was sent in. By default that is the
organization of the context `notify` runs in: the request's organization inside an action, none outside any
organization. Pass `organization=` to choose:

```python
await notify(user, InvoicePaid(invoice.number, invoice.id))                     # the context's organization
await notify(user, PasswordChanged(), organization=None)                        # personal: no organization
await notify(user, InvoicePaid(invoice.number, invoice.id), organization=org_id)  # that organization
```

An organization id may differ from the context's only for a system actor: a job, a
`context(actor=system(...))` block, or `notify` called outside any context. Anyone else (a user, an API key,
an agent) may pass only the context's organization or `None`; another organization is `PolicyDenied`, checked
before anything is rendered or written, so a request cannot send into an organization it does not act in. The
organization must be a positive 64-bit integer or `None`: anything else is `InvalidInput`.

A notification sent in an organization goes only to its
members: if any recipient of an in-app notification is not a member, `notify` sends nothing and raises
`InvalidInput` naming them, and says that `organization=None` sends a personal notification. It never quietly
sends a personal one instead. A notification with only the `mail` channel writes no row and is not checked.
In a [soft-deleted](../how-to/soft-delete-and-stamps.md#the-built-in-models) organization, `notify` writes and
sends nothing on any channel, mail included, and raises nothing, as for a notification with no recipients.
Without the `organizations` feature an organization id is a `ConfigurationError`.

Send a notification about one organization in that organization, not as a personal one, so it shows only
where it belongs. An action and a [scheduled job](scheduling.md) with `per_organization` already run in it,
so the default is right. Code that runs in no organization, such as a plain [event handler](events.md) or a
scheduled job without one, passes the organization:

```python
@on("invoices.paid")
async def tell_owner(payload: dict) -> None:
    await notify(
        payload["owner_id"],
        InvoicePaid(payload["number"], payload["invoice_id"]),
        organization=payload["organization_id"],
    )
```

The list, the count and both mark actions show a request only the rows of the organization it acts in (the
`X-Organization` header, see [Organizations](organizations.md)) plus the personal ones. A request that names
no organization sees only the personal ones. A row outside that set is `404`, like a missing id. A user who
has left the organization is refused when the request names it.

Mail is not scoped: it goes to the user's address whatever organization sent it.

## Live updates

Bast has no WebSockets, so it does not push a notification to a browser. It gives you two
[events](events.md) to build the push on, from your own handler (a server-sent-events endpoint in a service
beside Bast, a push to a mobile gateway):

| Event | Name | Payload | When |
|---|---|---|---|
| `NOTIFICATION_CREATED` | `bast.notifications.created` | `{"id", "user_id", "organization_id", "kind"}` | After the commit, for each in-app row written. |
| `NOTIFICATIONS_READ` | `bast.notifications.read` | `{"user_id", "organization_id", "ids": [...]}` for one, `{"user_id", "organization_id", "all": true}` for all | After the commit, when marking read changed something. |

Both are importable from `bast.notifications`. Payloads hold ids, never content: the consumer fetches what it
needs through the list, as the user. `organization_id` on a read event is the organization the request acted
in. The notifications marked include the personal ones, which show in every organization, so a consumer
should refresh all of that user's badges, not only that organization's.

```python title="handlers.py"
from bast import on
from bast.notifications import NOTIFICATION_CREATED


@on(NOTIFICATION_CREATED)
async def push(payload: dict) -> None:
    ...  # tell the user's open connections to poll now
```

Bast imports a handler only from a module it loads: list `handlers` in `Bast(modules=[...])` (`modules=["models",
"policies", "actions", "notifications", "handlers"]`), or put the handler in a package already listed there
([Events](events.md)). As with every plain handler, it runs in the process that ran the action
and is lost if that process stops first; a client that polls still catches up.

## What it does not do

- It does not push to a browser or phone, and sends no SMS.
- It has no per-user preferences: a user cannot switch a kind or a channel off.
- It never deletes or prunes old rows, and there is no delete action. The table grows with every
  notification; remove old rows with a [scheduled job](scheduling.md) of your own.
- The in-app actions are not [MCP](mcp.md) tools.
- Mail is not batched or digested: one message per recipient per notification.
- On a database that enforces foreign keys, a user or an organization that has notifications cannot be
  deleted: the rows refer to it. Delete its notifications first.

## If your app already has a `Notification` model

The in-app actions take the REST path `/api/notifications` and the GraphQL names `notifications`,
`notificationsUnreadCount`, `markNotificationRead` and `markAllNotificationsRead`. A model of your own named
`Notification` that is exposed (`Meta.expose`) is served under the same names, so turning the feature on stops
startup with a `ConfigurationError` naming the clash, such as:

```text
ConfigurationError: GraphQL field name clash: Query.notifications (list_notifications and notifications)
```

Either stop exposing your model (drop `expose`), or give it another public name and keep its table:

```python
class Notification(Model):
    ...

    class Meta:
        expose = ["list", "get"]
        plural = "app_notifications"   # its paths, GraphQL names and policies (app_notifications.list, ...)
        table = "notifications"        # the table it already has
```

Renaming it changes its paths and policy names, so update its clients and policies too.

## Test it

With `MAIL_MAILER=memory` and the in-app rows read back from `InAppNotification`
(`bast.notifications.models`), a test calls `notify` inside `bast.context()` or runs the action that calls it.
See [Jobs, mail and storage](../testing/jobs-mail-storage.md) for the mail fake.

## Related

- [Mail](mail.md): the mail channel's transport, retries and mailers.
- [Events](events.md): the two events behind live updates.
- [Organizations](organizations.md): the organization header the list follows.
- [`panther create:notification`](../cli/commands.md#createnotification)
- [API reference: Notifications](../reference/notifications.md)
