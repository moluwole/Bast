# Money and validation

Import these from `bast.money` and `bast.validation`; `bast` does not export them. They need no feature,
no database and no running app. For a worked example, see [Store and check money](../how-to/money.md). The
problems the checks return are [`Problem`](errors.md#a-problem-problem) values.

## Money

::: bast.money.Currency

::: bast.money.ISO_4217

::: bast.money.currency

::: bast.money.MINOR_UNITS_MAX

::: bast.money.to_minor

::: bast.money.from_minor

::: bast.money.clean_amount

::: bast.money.Currencies

## Validation

`clean_text` and `is_unfit_for_display` refuse characters that are invisible, reorder the text or are not
characters at all. They do not catch look-alike letters from other scripts, variation selectors or stacked
combining marks.

::: bast.validation.clean_text

::: bast.validation.clean_phone_number

::: bast.validation.clean_email

::: bast.validation.MAX_PHONE_LENGTH

::: bast.validation.is_unfit_for_display

::: bast.validation.has_control_or_surrogate

::: bast.validation.BIDI_CONTROLS
