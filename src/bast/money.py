"""Money as exact integer minor units: cents, pence, kobo, yen. A float cannot hold 0.1 and a `Decimal`
is exact but is not what a database column or a payment API takes, so an amount is kept as a whole number
of the currency's smallest unit and turned back into a `Decimal` only to show it. An amount a client sends
arrives as a string, read by `clean_amount`, because a JSON number is read through a float in an action that
takes no `Decimal`.

`ISO_4217` is the table that says how many decimal places each currency has (USD 2, JPY 0, KWD 3, CLF 4).
It is ISO 4217 List One published 2026-09-17: every active code that has a numeric minor unit, funds
codes included (CLF, USN, CHE...). It leaves out the codes with no minor unit (the metals XAU XAG XPD XPT,
XDR, the XB* bond units, XTS, XXX, XSU, XUA) and the codes ISO has withdrawn (BGN, CUC, HRK, ANG, ZWL, SLL, VEF,
MRO, STD, BYR, LTL, LVL). Names are kept in ASCII, so accents are dropped (Bolivar, Pa'anga). `Currencies`
is the subset an app supports. Nothing here rounds: an amount with more places than its currency has is
refused, because a silent round is a silent wrong charge.

Imports only the standard library, `bast.errors` and `bast.problems`."""

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from bast.errors import ConfigurationError
from bast.problems import ErrorCodes, Problem

MINOR_UNITS_MAX: Final = 2**63 - 1
"""The largest amount, in minor units, that fits a signed 64-bit database column (`BIGINT`). GraphQL's `Int` is
32-bit (at most 2,147,483,647), so declare a larger amount `bast.BigInt`, sent as a string of digits, or return
it as a `Decimal` (`from_minor`), which that door sends as its `Decimal` scalar."""

_CODE: Final = re.compile(r"[A-Z]{3}")
_COUNTRY: Final = re.compile(r"[A-Z]{2}")
_MAX_DIGITS: Final = len(str(MINOR_UNITS_MAX))
_AMOUNT: Final = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?", re.ASCII)
_AMOUNT_MAX_LENGTH: Final = 64


@dataclass(frozen=True, slots=True)
class Currency:
    """A currency: its three-letter code, its English name, and how many decimal places a whole unit has
    (`minor_units`: 2 for USD, 0 for JPY, 3 for KWD). Raises `ValueError` for a code that is not three
    capital ASCII letters, or minor units that are not an int from 0 to 4."""

    code: str
    name: str
    minor_units: int

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not _CODE.fullmatch(self.code):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("A currency code is three capital letters")
        units = self.minor_units
        if not isinstance(units, int) or isinstance(units, bool) or not 0 <= units <= 4:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("A currency's minor units are a whole number from 0 to 4")


def _table(rows: str) -> Mapping[str, Currency]:
    """Build the table from lines of `CODE units English name`."""
    found: dict[str, Currency] = {}
    for line in rows.strip().splitlines():
        code, units, name = line.split(None, 2)
        if code in found:
            raise ValueError(f"{code} is listed twice in the currency table")
        found[code] = Currency(code, name, int(units))
    return MappingProxyType(found)


ISO_4217: Final[Mapping[str, Currency]] = _table("""
AED 2 UAE Dirham
AFN 2 Afghani
ALL 2 Lek
AMD 2 Armenian Dram
AOA 2 Kwanza
ARS 2 Argentine Peso
AUD 2 Australian Dollar
AWG 2 Aruban Florin
AZN 2 Azerbaijan Manat
BAM 2 Convertible Mark
BBD 2 Barbados Dollar
BDT 2 Taka
BHD 3 Bahraini Dinar
BIF 0 Burundi Franc
BMD 2 Bermudian Dollar
BND 2 Brunei Dollar
BOB 2 Boliviano
BOV 2 Mvdol
BRL 2 Brazilian Real
BSD 2 Bahamian Dollar
BTN 2 Ngultrum
BWP 2 Pula
BYN 2 Belarusian Ruble
BZD 2 Belize Dollar
CAD 2 Canadian Dollar
CDF 2 Congolese Franc
CHE 2 WIR Euro
CHF 2 Swiss Franc
CHW 2 WIR Franc
CLF 4 Unidad de Fomento
CLP 0 Chilean Peso
CNY 2 Yuan Renminbi
COP 2 Colombian Peso
COU 2 Unidad de Valor Real
CRC 2 Costa Rican Colon
CUP 2 Cuban Peso
CVE 2 Cabo Verde Escudo
CZK 2 Czech Koruna
DJF 0 Djibouti Franc
DKK 2 Danish Krone
DOP 2 Dominican Peso
DZD 2 Algerian Dinar
EGP 2 Egyptian Pound
ERN 2 Nakfa
ETB 2 Ethiopian Birr
EUR 2 Euro
FJD 2 Fiji Dollar
FKP 2 Falkland Islands Pound
GBP 2 Pound Sterling
GEL 2 Lari
GHS 2 Ghana Cedi
GIP 2 Gibraltar Pound
GMD 2 Dalasi
GNF 0 Guinean Franc
GTQ 2 Quetzal
GYD 2 Guyana Dollar
HKD 2 Hong Kong Dollar
HNL 2 Lempira
HTG 2 Gourde
HUF 2 Forint
IDR 2 Rupiah
ILS 2 New Israeli Sheqel
INR 2 Indian Rupee
IQD 3 Iraqi Dinar
IRR 2 Iranian Rial
ISK 0 Iceland Krona
JMD 2 Jamaican Dollar
JOD 3 Jordanian Dinar
JPY 0 Yen
KES 2 Kenyan Shilling
KGS 2 Som
KHR 2 Riel
KMF 0 Comorian Franc
KPW 2 North Korean Won
KRW 0 Won
KWD 3 Kuwaiti Dinar
KYD 2 Cayman Islands Dollar
KZT 2 Tenge
LAK 2 Lao Kip
LBP 2 Lebanese Pound
LKR 2 Sri Lanka Rupee
LRD 2 Liberian Dollar
LSL 2 Loti
LYD 3 Libyan Dinar
MAD 2 Moroccan Dirham
MDL 2 Moldovan Leu
MGA 2 Malagasy Ariary
MKD 2 Denar
MMK 2 Kyat
MNT 2 Tugrik
MOP 2 Pataca
MRU 2 Ouguiya
MUR 2 Mauritius Rupee
MVR 2 Rufiyaa
MWK 2 Malawi Kwacha
MXN 2 Mexican Peso
MXV 2 Mexican Unidad de Inversion (UDI)
MYR 2 Malaysian Ringgit
MZN 2 Mozambique Metical
NAD 2 Namibia Dollar
NGN 2 Naira
NIO 2 Cordoba Oro
NOK 2 Norwegian Krone
NPR 2 Nepalese Rupee
NZD 2 New Zealand Dollar
OMR 3 Rial Omani
PAB 2 Balboa
PEN 2 Sol
PGK 2 Kina
PHP 2 Philippine Peso
PKR 2 Pakistan Rupee
PLN 2 Zloty
PYG 0 Guarani
QAR 2 Qatari Rial
RON 2 Romanian Leu
RSD 2 Serbian Dinar
RUB 2 Russian Ruble
RWF 0 Rwanda Franc
SAR 2 Saudi Riyal
SBD 2 Solomon Islands Dollar
SCR 2 Seychelles Rupee
SDG 2 Sudanese Pound
SEK 2 Swedish Krona
SGD 2 Singapore Dollar
SHP 2 Saint Helena Pound
SLE 2 Leone
SOS 2 Somali Shilling
SRD 2 Surinam Dollar
SSP 2 South Sudanese Pound
STN 2 Dobra
SVC 2 El Salvador Colon
SYP 2 Syrian Pound
SZL 2 Lilangeni
THB 2 Baht
TJS 2 Somoni
TMT 2 Turkmenistan New Manat
TND 3 Tunisian Dinar
TOP 2 Pa'anga
TRY 2 Turkish Lira
TTD 2 Trinidad and Tobago Dollar
TWD 2 New Taiwan Dollar
TZS 2 Tanzanian Shilling
UAH 2 Hryvnia
UGX 0 Uganda Shilling
USD 2 US Dollar
USN 2 US Dollar (Next day)
UYI 0 Uruguay Peso en Unidades Indexadas (UI)
UYU 2 Peso Uruguayo
UYW 4 Unidad Previsional
UZS 2 Uzbekistan Sum
VED 2 Bolivar Soberano
VES 2 Bolivar Soberano
VND 0 Dong
VUV 0 Vatu
WST 2 Tala
XAD 2 Arab Accounting Dinar
XAF 0 CFA Franc BEAC
XCD 2 East Caribbean Dollar
XCG 2 Caribbean Guilder
XOF 0 CFA Franc BCEAO
XPF 0 CFP Franc
YER 2 Yemeni Rial
ZAR 2 Rand
ZMW 2 Zambian Kwacha
ZWG 2 Zimbabwe Gold
""")
"""Every currency in use, by its code: ISO 4217 List One published 2026-09-17, read-only."""


def currency(code: str | Currency) -> Currency:
    """The `Currency` for `code`: a `Currency` comes back as it is, and a three-letter code is looked up
    in `ISO_4217` (exact match, so "usd" is unknown). Raises `ValueError("Unknown currency")`, which does
    not repeat the input."""
    if isinstance(code, Currency):
        return code
    found = ISO_4217.get(code) if isinstance(code, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
    if found is None:
        raise ValueError("Unknown currency")
    return found


_lookup = currency  # `to_minor` and `from_minor` take a parameter called `currency`, which hides the function


def to_minor(amount: Decimal | int, currency: str | Currency) -> int:
    """`amount` as a whole number of minor units: `Decimal("12.34")` USD is 1234, 500 JPY is 500. The sign is
    kept: `Decimal("-12.34")` USD is -1234. To read an amount a client sent, use `clean_amount`.

    Exact and independent of the `decimal` context. A `ValueError` for a non-finite amount, one with more
    decimal places than the currency has (never rounded; trailing zeros are fine), or one whose minor units
    do not fit 64 bits (`MINOR_UNITS_MAX`); an `int` is checked against that bound before its digits are read,
    so a huge one is refused at once. A `TypeError` for a float, str or bool."""
    if isinstance(amount, bool) or not isinstance(amount, (Decimal, int)):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("amount must be a Decimal or an int")
    unit = _lookup(currency)
    if isinstance(amount, int):  # bounded before anything reads its digits, so a huge int is refused at once
        if abs(amount) > MINOR_UNITS_MAX // 10**unit.minor_units:
            raise ValueError("amount is too large")
        return amount * 10**unit.minor_units
    sign, digits, exp = amount.as_tuple()
    if not isinstance(exp, int):
        raise ValueError("amount must be finite")
    shift = exp + unit.minor_units
    if shift < 0:
        if any(digits[shift:]):
            raise ValueError(f"{unit.code} allows {unit.minor_units} decimal places")
        digits = digits[:shift] or (0,)
    significant = "".join(map(str, digits)).lstrip("0")
    if not significant:
        return 0
    if len(significant) + max(shift, 0) > _MAX_DIGITS:
        raise ValueError("amount is too large")
    result = int(significant) * 10 ** max(shift, 0)
    if result > MINOR_UNITS_MAX:
        raise ValueError("amount is too large")
    return -result if sign else result


def from_minor(value: int, currency: str | Currency) -> Decimal:
    """`value` minor units as a `Decimal` with exactly the currency's decimal places: 1234 USD is
    `Decimal("12.34")`, 5 USD is `Decimal("0.05")`, 500 JPY is `Decimal("500")`. A `TypeError` for a
    non-int (a bool too), a `ValueError` beyond `MINOR_UNITS_MAX` either way."""
    if isinstance(value, bool) or not isinstance(value, int):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("value must be an int")
    if abs(value) > MINOR_UNITS_MAX:
        raise ValueError("value is too large")
    unit = _lookup(currency)
    digits = tuple(map(int, str(abs(value)).rjust(unit.minor_units + 1, "0")))
    return Decimal((int(value < 0), digits, -unit.minor_units))


def clean_amount(
    raw: object, currency: str | Currency, *, field: str = "amount", allow_negative: bool = False
) -> tuple[int | None, list[Problem]]:
    """Read a client's decimal string, such as `"12.50"`, into minor units exactly: `(1250, [])` for USD.

    For bad input it returns `(None, [problem])`, an `INVALID_INPUT` problem on `field`, and does not raise:
    - not a `str` (a JSON number that got this far, say): "Enter the amount as text, such as "12.50".";
    - after stripping, more than 64 characters, or anything but ASCII digits with an optional sign and an
      optional fraction (no exponent, `NaN`, `Infinity`, underscore, comma, `.5` or `5.`): "Enter an amount,
      such as "12.50".";
    - more decimal places than the currency has, trailing zeros aside: "Enter at most N decimal places for
      CODE.", or "Enter a whole amount for CODE." for a currency with none;
    - below zero unless `allow_negative`: "Enter an amount that is not negative." (`-0` is 0, and accepted),
      whatever its size;
    - beyond `MINOR_UNITS_MAX`: "Enter a smaller amount.", or "Enter an amount nearer zero." for a negative
      amount beyond `-MINOR_UNITS_MAX`.

    No message repeats the input. An unknown `currency` is a bug in the app and raises `ValueError`, as
    `currency()` does."""
    unit = _lookup(currency)

    def refuse(message: str) -> tuple[int | None, list[Problem]]:
        return None, [Problem(ErrorCodes.INVALID_INPUT, message, field)]

    if not isinstance(raw, str):
        return refuse('Enter the amount as text, such as "12.50".')
    text = raw.strip()
    if len(text) > _AMOUNT_MAX_LENGTH or not _AMOUNT.fullmatch(text):
        return refuse('Enter an amount, such as "12.50".')
    if len(text.partition(".")[2].rstrip("0")) > unit.minor_units:
        if unit.minor_units == 0:
            return refuse(f"Enter a whole amount for {unit.code}.")
        return refuse(f"Enter at most {unit.minor_units} decimal places for {unit.code}.")
    negative = text.startswith("-") and any(digit in text for digit in "123456789")
    if negative and not allow_negative:
        return refuse("Enter an amount that is not negative.")
    try:
        return to_minor(Decimal(text), unit), []
    except ValueError:
        return refuse("Enter an amount nearer zero." if negative else "Enter a smaller amount.")


class Currencies:
    """The currencies an app supports, in the order it declared them, with the one to fall back to and the
    one a customer in each country starts with.

        currencies = Currencies(["NGN", "USD", "GBP"], fallback="USD", defaults={"NG": "NGN", "GB": "GBP"})
        currencies.default_for("NG")   # the NGN Currency
        currencies.default_for("FR")   # no default for France: the fallback, USD

    Each entry, the fallback and each default is an `ISO_4217` code or a `Currency` (a `Currency` given as the
    fallback or a default must equal the supported one with its code). A mistake raises `ConfigurationError`
    when the app is built: one string, a set or anything else in place of a list, defaults that are not a
    mapping, an unknown or repeated currency, none at all, a fallback or a default that is not a supported
    currency (or not a code at all), or a country that is not two capital letters. These messages name the
    code, because it is the app's own setting."""

    def __init__(
        self,
        supported: Iterable[str | Currency],
        *,
        fallback: str | Currency,
        defaults: Mapping[str, str | Currency] | None = None,
    ) -> None:
        if isinstance(supported, str):
            raise ConfigurationError("supported must be a list of currencies, not one string")
        if isinstance(supported, (set, frozenset)):
            raise ConfigurationError("supported must be an ordered list of currencies, not a set")
        if isinstance(supported, (bytes, bytearray)) or not isinstance(supported, Iterable):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("supported must be a list of currencies")
        if defaults is not None and not isinstance(defaults, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("defaults must be a mapping of country codes to currencies")
        found: dict[str, Currency] = {}
        for entry in supported:
            try:
                item = currency(entry)
            except ValueError:
                raise ConfigurationError(f"Unknown currency {entry!r} in the supported currencies") from None
            listed = ISO_4217.get(item.code)
            if listed is not None and (item.minor_units, item.name) != (listed.minor_units, listed.name):
                raise ConfigurationError(f"Currency {item.code} does not match the ISO 4217 table")
            if item.code in found:
                raise ConfigurationError(f"Currency {item.code} is listed twice in the supported currencies")
            found[item.code] = item
        if not found:
            raise ConfigurationError("Name at least one supported currency")

        def supported_one(value: object) -> Currency | None:
            """The supported currency `value` names (a code, or a `Currency` equal to the supported one)."""
            if isinstance(value, Currency):
                return value if found.get(value.code) == value else None
            return found.get(value) if isinstance(value, str) else None

        chosen = supported_one(fallback)
        if chosen is None:
            raise ConfigurationError(f"The fallback currency {fallback!r} is not one of the supported currencies")
        by_country: dict[str, Currency] = {}
        for country, code in (defaults or {}).items():
            if not isinstance(country, str) or not _COUNTRY.fullmatch(country):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ConfigurationError(f"The default-currency country {country!r} is not a two-letter capital code")
            default = supported_one(code)
            if default is None:
                raise ConfigurationError(f"The default currency {code!r} for {country} is not a supported currency")
            by_country[country] = default
        self._by_code: Final = MappingProxyType(found)
        self._by_country: Final = MappingProxyType(by_country)
        self._codes: Final = tuple(found)
        self._fallback: Final = chosen

    @property
    def codes(self) -> tuple[str, ...]:
        """The supported codes, in the declared order."""
        return self._codes

    @property
    def fallback(self) -> Currency:
        """The currency used when a country has no default."""
        return self._fallback

    def __contains__(self, code: object) -> bool:
        """Whether `code` is a supported currency code. Anything but a str is not."""
        return isinstance(code, str) and code in self._by_code

    def __iter__(self) -> Iterator[Currency]:
        """The supported currencies, in the declared order."""
        return iter(self._by_code.values())

    def __len__(self) -> int:
        """How many currencies are supported."""
        return len(self._by_code)

    def get(self, code: str) -> Currency:
        """The supported `Currency` for `code` (exact match). A `ValueError` if it is not supported."""
        found = self._by_code.get(code) if isinstance(code, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
        if found is None:
            raise ValueError("Unsupported currency")
        return found

    def clean(self, raw: object, *, field: str = "currency") -> tuple[str, list[Problem]]:
        """Return `(raw, [])` when `raw` is a supported code (exact match), else an `INVALID_INPUT` problem on
        `field` saying "Choose a supported currency." A value that is not a `str` returns `("", [problem])`."""
        if isinstance(raw, str) and raw in self._by_code:
            return raw, []
        problem = Problem(ErrorCodes.INVALID_INPUT, "Choose a supported currency.", field)
        return (raw if isinstance(raw, str) else ""), [problem]

    def default_for(self, country: str | None) -> Currency:
        """The currency a customer in `country` (a two-letter capital code, matched exactly) starts with,
        else the fallback. `None`, an unknown country, a lowercase code and anything that is not a `str` all give
        the fallback."""
        found = self._by_country.get(country) if isinstance(country, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
        return self.fallback if found is None else found
