# Store and check money

An amount of money is kept as a whole number of the currency's smallest unit: cents, pence, kobo, yen.
A float cannot hold 0.1 exactly. A `Decimal` is exact, but a database column or a payment API takes an
integer. `bast.money` turns an amount into that integer and back, and `Currencies` holds the currencies
your app supports. This page also shows how an action checks a currency code and a name with the
[problems](../reference/errors.md#two-kinds-of-error-raise-or-return) it returns.

## Before you start

Import from `bast.money` and `bast.validation`. `bast` does not export them. Neither needs a feature turned
on, a database or a running app.

## Steps

1. **Store the amount and its currency in two columns.** `amount_minor` is an `int` and `currency` is the
   three-letter code. This is the Mayventory shape:

    ```python
    from bast import Model, field


    class Payment(Model):
        amount_minor: int
        currency: str = field(max_length=3)
    ```

    A database `BIGINT` holds up to `MINOR_UNITS_MAX`, which is 2^63 - 1. Both functions below refuse a
    bigger amount. GraphQL's `Int` holds far less; see [GraphQL and large amounts](#graphql-and-large-amounts).

2. **Turn an amount into minor units with `to_minor`.** It takes a `Decimal` or an `int`, and a code or a
   `Currency`:

    ```python
    from decimal import Decimal

    from bast.money import from_minor, to_minor

    assert to_minor(Decimal("12.34"), "USD") == 1234
    assert to_minor(500, "JPY") == 500
    assert to_minor(Decimal("12.340"), "USD") == 1234  # trailing zeros are fine
    ```

    `to_minor` never rounds. It refuses what it would have to round, and what it cannot read:

    ```python
    import pytest

    with pytest.raises(ValueError, match="USD allows 2 decimal places"):
        to_minor(Decimal("12.345"), "USD")
    with pytest.raises(ValueError, match="amount is too large"):
        to_minor(Decimal("92233720368547758.08"), "USD")
    with pytest.raises(ValueError, match="amount must be finite"):
        to_minor(Decimal("NaN"), "USD")
    with pytest.raises(TypeError):
        to_minor(12.34, "USD")  # a float, a str and a bool are refused
    assert to_minor(Decimal("-12.34"), "USD") == -1234  # the sign is kept
    with pytest.raises(ValueError, match="Unknown currency"):
        to_minor(1, "usd")  # codes match exactly
    ```

3. **Turn minor units back into a `Decimal` with `from_minor`.** The result has exactly the currency's
   decimal places:

    ```python
    assert from_minor(1234, "USD") == Decimal("12.34")
    assert str(from_minor(5, "USD")) == "0.05"
    assert str(from_minor(500, "JPY")) == "500"
    assert str(from_minor(1000, "KWD")) == "1.000"
    ```

    A value that is not an `int` (a `bool` too) is a `TypeError`. A value beyond `MINOR_UNITS_MAX`, in
    either direction, is a `ValueError`. Use `from_minor` to show an amount, not to calculate with it.

4. **Choose the currencies your app supports.** `Currencies` takes the codes in the order you want them,
   a `fallback`, and the currency a customer in each country starts with. This is Mayventory's:

    ```python
    from bast.money import Currencies

    CURRENCIES = Currencies(
        ["NGN", "USD", "GBP", "CAD"],
        fallback="USD",
        defaults={"NG": "NGN", "US": "USD", "GB": "GBP", "CA": "CAD"},
    )

    assert CURRENCIES.codes == ("NGN", "USD", "GBP", "CAD")
    assert CURRENCIES.default_for("NG").code == "NGN"
    assert CURRENCIES.default_for("FR").code == "USD"  # no default for France: the fallback
    assert CURRENCIES.default_for(None).code == "USD"
    assert CURRENCIES.default_for("ng").code == "USD"  # countries match exactly
    assert "GBP" in CURRENCIES and "EUR" not in CURRENCIES
    ```

    A mistake in the list stops the app when it is built, with a `ConfigurationError` that names the code:
    one string, a set (it has no order) or anything else in place of a list, defaults that are not a mapping,
    an unknown or repeated currency, an empty list, a fallback or default that is not in the list, or a country
    that is not two capital letters. The fallback and each default may also be a `Currency` from the list.
    `CURRENCIES.get("EUR")` raises `ValueError("Unsupported currency")`.

5. **Read what a client sent with `clean_amount` and `clean`, in an action that returns problems.** Take
   the amount as a `str`. In an action that takes no `Decimal`, a JSON number is read through a float, which
   holds only 15 to 17 significant digits, so `99999999999999.99` can arrive as `99999999999999.98` before
   Bast sees it (an action that takes a `Decimal` reads it exactly on REST, MCP and the WebSocket: see
   [Numbers on each door](../architecture/doors.md#numbers-on-each-door)). A client sends amounts as strings,
   `"12.50"`, and `clean_amount` reads the string into minor units exactly:

    ```python
    from bast.money import clean_amount

    assert clean_amount("12.50", "USD") == (1250, [])
    assert clean_amount("99999999999999.99", "USD") == (9999999999999999, [])

    minor, problems = clean_amount("12.345", "USD")
    assert minor is None
    assert problems[0].message == "Enter at most 2 decimal places for USD."
    ```

    It accepts ASCII digits with an optional sign and an optional fraction, up to 64 characters. An exponent,
    `NaN`, `Infinity`, an underscore, a comma, `.5` and `5.` are refused with "Enter an amount, such as
    "12.50"."; more places than the currency has with "Enter at most N decimal places for CODE." (or "Enter
    a whole amount for CODE."); a negative amount of any size, unless you pass `allow_negative=True`, with
    "Enter an amount that is not negative."; and an amount beyond `MINOR_UNITS_MAX` with "Enter a smaller
    amount." (or, when negatives are allowed, "Enter an amount nearer zero." below `-MINOR_UNITS_MAX`). A
    value that is not a `str` gets "Enter the amount as text, such as "12.50"." Every problem is
    `INVALID_INPUT` on `field` (`"amount"` unless you say otherwise), and none repeats the input. An unknown
    currency is a bug in your app and raises `ValueError`.

    `clean` returns a currency code and a list of problems, empty when the code is supported. `clean_text`
    does the same for a name or a memo. These return problems for bad input rather than raising, so an action
    can answer them as [`user_errors`](../tutorial/validation-and-errors.md#return-a-problem-the-form-can-show).
    They still raise `TypeError` for a value of the wrong type, such as `None` for `clean_text`, because
    that is a bug in your code:

    ```python
    from pydantic import BaseModel

    from bast import Action, Context, UserError, user_errors
    from bast.validation import clean_text


    class RecordPaymentPayload(BaseModel):
        """The new payment's id, or the problems that stopped it."""

        payment_id: int | None
        errors: list[UserError]


    class RecordPayment(Action):
        """Record a payment, or say what is wrong with it."""

        policy = "payments.create"
        path = "/payments"

        async def handle(self, ctx: Context, amount: str, currency: str, memo: str) -> RecordPaymentPayload:
            code, problems = CURRENCIES.clean(currency)
            memo, more = clean_text(memo, field="memo", label="a memo", max_length=80)
            problems += more
            minor = None
            if not problems:
                minor, more = clean_amount(amount, code)
                problems += more
            if problems or minor is None:
                return RecordPaymentPayload(payment_id=None, errors=user_errors(problems))
            payment = Payment(amount_minor=minor, currency=code)
            await payment.save()
            return RecordPaymentPayload(payment_id=payment.id, errors=[])
    ```

    The action checks the currency before the amount, because the currency says how many decimal places the
    amount may have. A JSON number sent for `amount` never reaches `handle`: REST, the MCP tool door, the
    `/realtime` WebSocket and an internal call refuse it as a `validation_error` ("Input should be a valid
    string"), and GraphQL answers with an error ("String cannot represent a non string value"), so it is
    never rounded into a charge.

    A currency that is not supported comes back as `INVALID_INPUT` on `currency` with the message "Choose a
    supported currency." A value that is not a string comes back with `""` in place of the code. The call
    succeeds and its transaction commits, as the tutorial explains. Check the problems before you write.

## GraphQL and large amounts

GraphQL's `Int` holds at most 2,147,483,647, and Bast types a plain `int` as `Int` on the GraphQL door. An
action that returns a larger `int` fails there (`internal_error`, "The value of Query.balance does not fit
Int"), though REST and the other doors return it. There are two ways round it:

- **Declare the amount `BigInt`** (`from bast import BigInt`): `amount_minor: BigInt` on the model, or
  `-> BigInt` on an action. It is the same 64-bit column, so no migration, and GraphQL's `BigInt` scalar. Every
  door then sends it as a string of digits, such as `"9999999999999999"`, up to `MINOR_UNITS_MAX`.
- **Return the amount as a `Decimal`**, `from_minor(minor, code)`, which GraphQL sends as its `Decimal` scalar
  and every door as a decimal string, such as `"12.34"`.

With the GraphQL door on, a model field declared plain `int`, such as `amount_minor: int` above, is named in
a start-up warning until you declare it `BigInt`, or `Annotated[int, Int32]` to keep it `Int`. See
[Numbers](../models.md#numbers-bigint-int32-and-asstring).

## A currency that is not in the table

`ISO_4217` is a read-only table of `Currency` objects by code. Each has a `code`, an English `name` and
`minor_units`, the decimal places of a whole unit. `currency("USD")` looks one up and raises
`ValueError("Unknown currency")` for a code that is not in the table. For something that is not an ISO
currency, such as loyalty points, make your own `Currency` and pass it where a code goes:

```python
from bast.money import Currency, currency

POINTS = Currency("PTS", "Loyalty points", 0)

assert currency(POINTS) is POINTS
assert to_minor(250, POINTS) == 250
assert from_minor(250, POINTS) == Decimal("250")

LOYALTY = Currencies(["USD", POINTS], fallback="USD")
assert LOYALTY.get("PTS") is POINTS
```

A `Currency` needs a code of three capital ASCII letters and minor units from 0 to 4. Anything else is a
`ValueError`. Reusing an ISO code with other units or another name is refused by `Currencies`, so it cannot
disagree with the table. `currency()`, `to_minor`, `from_minor` and `clean_amount` use a `Currency` object as
given; only `Currencies` checks it against the table.

## The table and where it comes from

`ISO_4217` is ISO 4217 List One published 2026-09-17. It holds every active code that has a minor unit,
including the funds codes (CLF, USN, CHE and others). It leaves out the codes with no minor unit (the metals
XAU, XAG, XPD and XPT, XDR, the XB* bond units, XTS, XXX, XSU and XUA) and the codes ISO has withdrawn (BGN,
CUC, HRK, ANG, ZWL, SLL, VEF, MRO, STD, BYR, LTL and LVL). `Currencies` is the part of the table your app
supports.

Bast holds the table in its source. It does not fetch it, and a later amendment to the standard reaches your
app only in a later Bast release.

## Check text and phone numbers

`bast.validation` has the same shape for text: a function returns `(value, problems)`.

```python
from bast.validation import clean_phone_number

number, problems = clean_phone_number("+234 801 234 5678", field="phone")
assert (number, problems) == ("+2348012345678", [])

number, problems = clean_phone_number("0801 234 5678", field="phone")
assert problems[0].code == "INVALID_PHONE_NUMBER"
```

See [Checking text and phone numbers](../tutorial/validation-and-errors.md#checking-text-and-phone-numbers)
for what each function accepts and refuses.

## When something does not work

- **`ValueError: Unknown currency`.** The code is not in `ISO_4217`, or it is lowercase. Codes match
  exactly: `"USD"`, not `"usd"`.
- **`ValueError: USD allows 2 decimal places`.** The amount has more places than the currency. Round it
  yourself, in the way your business needs, then call `to_minor`.
- **`TypeError: amount must be a Decimal or an int`.** You passed a float or a str. Build the `Decimal` from
  a string, `Decimal("12.34")`, never from a float. For a string a client sent, use `clean_amount`.
- **A GraphQL error saying `The value of Payment.amountMinor does not fit Int`.** An amount in minor units is
  above 2,147,483,647. Declare it `BigInt`, or return it as a `Decimal`; see
  [GraphQL and large amounts](#graphql-and-large-amounts). Sent in, such an amount is refused with "an Int is a
  whole number from -2147483648 to 2147483647".
- **`ConfigurationError` when the app starts.** The message names the currency or country in your
  `Currencies(...)` that is wrong.

## See also

- [Errors](../reference/errors.md): `Problem`, `ErrorCodes` and `user_errors`.
- [Money and validation reference](../reference/money-and-validation.md): every function and class on this page.
