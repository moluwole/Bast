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
`data` is a JSON object of at most 16 KiB and at most 32 levels of nesting that the client can use, such as an id to link to; it is copied
when the content is built.

A class is checked where it is defined, so a mistake stops startup instead of the first send: no channel, an
unknown or repeated channel, a listed channel without its `to_*` method, or a `kind` over 128 characters is a
`ConfigurationError`.

Two rules for class hierarchies:

- An intermediate base class is checked like any other class, and it inherits `channels` (the default is
  `("in_app",)`). So it must define the `to_*` method of every channel it lists or inherits, even if only
  its subclasses are ever sent. To share helpers without that, put them in a plain mixin that is not a
  `Notification`.
- `kind` is per class, not inherited. A subclass that does not set its own `kind` gets its own name in snake
  case, not its parent's. Set `kind` in the class body to choose one.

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
- Outside any context, `notify` opens one of its own as the system actor `notifications`, in no
  organization, and commits it.
- A read-only context cannot send an in-app notification (it writes): `ConfigurationError`.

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
In GraphQL the arguments are camelCase (`unreadOnly`, `notificationId`), and each result is the JSON scalar
with the same snake_case keys as REST (`next_before`, `created_at`), as [`jobStatus`](jobs.md) is.

=== "REST"

    ```sh
    curl -X POST http://localhost:8000/api/notifications \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"unread_only": true, "limit": 20}'
    ```

=== "GraphQL"

    ```graphql
    query { notifications(unreadOnly: true, limit: 20) }
    ```

```json
{
  "items": [
    {
      "id": 41,
      "kind": "invoice_paid",
      "title": "Invoice 1042 paid",
      "body": null,
      "data": {"invoice_id": 7},
      "read": false,
      "read_at": null,
      "created_at": "2026-12-07T09:30:00"
    }
  ],
  "next_before": null
}
```

The list is newest first. `next_before` is the cursor of the next page: pass it as `before` to get older
notifications, and stop when it is `null`. A `limit` outside 1 to 100 is a `422` (`validation_error` in
GraphQL).

=== "REST"

    ```sh
    curl -X POST http://localhost:8000/api/notifications/unread-count \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
    ```

=== "GraphQL"

    ```graphql
    query { notificationsUnreadCount }
    ```

```json
{"count": 3}
```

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
    mutation { markNotificationRead(notificationId: 41) }
    ```

    ```graphql
    mutation { markAllNotificationsRead }
    ```

Marking one read returns that notification, with `read` true. One already read keeps the time it was first
read. Marking all read returns `{"updated": 3}`, the number it changed. A notification that is not the
caller's, or does not exist, is `404` (`not_found` in GraphQL): the two look the same, so an id reveals
nothing about someone else's list.

### Polling

There is no push (see [Live updates](#live-updates)). A client keeps its badge current by polling:

1. Call the unread count when the app loads, whenever the window regains focus, and about every 30 seconds
   while it is visible.
2. Fetch the list only when the count differs from the last one you saw, or when the user opens the panel.
3. Mark a notification read when the user opens it, and use `read-all` for a "mark all read" button.

The count is one indexed query, which is why it is the one to poll.

## Organizations

With `organizations` on, an in-app row records the organization of the context it was sent in (none when
sent outside any organization, such as from a scheduled job). The list, the count and both mark actions then
show a request only the rows of the organization it acts in (the `X-Organization` header, see
[Organizations](organizations.md)) plus the personal ones, sent in no organization. A request that names no
organization sees only the personal ones. A row outside that set is `404`, like a missing id. A user who has
left the organization is refused when the request names it.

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

As with every plain handler, it runs in the process that ran the action and is lost if that process stops
first; a client that polls still catches up.

## What it does not do

- It does not push to a browser or phone, and sends no SMS.
- It has no per-user preferences: a user cannot switch a kind or a channel off.
- It never deletes or prunes old rows, and there is no delete action. The table grows with every
  notification; remove old rows with a [scheduled job](scheduling.md) of your own.
- The in-app actions are not [MCP](mcp.md) tools.
- Mail is not batched or digested: one message per recipient per notification.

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
