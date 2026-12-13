# Mail

Import these from `bast.mail` (the `mail` feature).

::: bast.mail.message.Attachment

::: bast.mail.transport.MailError

::: bast.mail.transport.MailExpired

::: bast.mail.message.Message

::: bast.mail.transport.PermanentMailError

::: bast.mail.transport.RetryableMailError

::: bast.mail.transport.Sent

::: bast.mail.transport.Transport

::: bast.mail.transport.register_transport

::: bast.mail.transport.idempotency_key

::: bast.mail.sending.flush

::: bast.mail.sending.send

## Constants

- `MAX_QUEUED_ATTACHMENT_BYTES` = `10485760`
- `MAX_BACKGROUND_DELIVERIES` = `256` (`bast.mail.sending`): mail deliveries running in the background at once without `jobs`
