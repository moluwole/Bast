"""Notifications (the `notifications` feature): tell users that something happened, by mail and in the app.

A notification is a class naming its channels and what each one says::

    from bast.notifications import InAppContent, MailContent, Notification

    class InvoicePaid(Notification):
        channels = ("mail", "in_app")

        def __init__(self, invoice: Invoice) -> None:
            self.invoice = invoice

        def to_mail(self, user: User) -> MailContent:
            return MailContent(subject=f"Invoice {self.invoice.number} paid", text="Thank you.")

        def to_in_app(self, user: User) -> InAppContent:
            return InAppContent(title="Invoice paid", data={"invoice_id": self.invoice.id})

`to_mail` and `to_in_app` may be `async`. A class is checked when it is defined: its channels, its kind
and that it writes what each channel needs. The in-app copy is stored as an `InAppNotification` row
(`bast.notifications.models`), a global model carrying the organization it was sent in.

`await notify(user_or_users, InvoicePaid(invoice))` sends it: the in-app rows and the mail are part of the
action that calls it (written and sent only if it commits), each new row emits `NOTIFICATION_CREATED` once
committed, and outside an action it opens and commits a context of its own.

With the feature on, a notification defined in one of the app's modules that lists `mail` while the `mail`
feature is off stops startup.
"""

from bast.notifications import actions as actions  # registers the in-app API and its policy
from bast.notifications import models as models
from bast.notifications.actions import NOTIFICATIONS_READ
from bast.notifications.notification import (
    Channel,
    InAppContent,
    MailContent,
    Notification,
    notification_classes,
)
from bast.notifications.sending import NOTIFICATION_CREATED, notify

__all__ = [
    "NOTIFICATIONS_READ",
    "NOTIFICATION_CREATED",
    "Channel",
    "InAppContent",
    "MailContent",
    "Notification",
    "notification_classes",
    "notify",
]
