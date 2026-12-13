"""GraphQL documents crafted to make validation (graphql-core's OverlappingFieldsCanBeMerged above all) or parsing
cost far more than their size suggests: the 263-fragment case of 17tnw2bt6k1 and its variants. Each is over one of
the default bounds (`GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS`, `GRAPHQL_MAX_OVERLAPS`). Most are over the token
cap as well; the token flood is over that cap alone. Written tight, as an attacker would, so that on the WebSocket all but `LARGE` fit in the 8 KiB a subscription document may carry."""

from string import ascii_letters
from typing import Final

LARGE: Final = frozenset({"token flood"})
"""The documents larger than 8 KiB on the WebSocket (HTTP takes up to `REQUEST_MAX_BYTES`)."""


def _name(index: int) -> str:
    """A two-letter fragment name, unique below 52 * 52."""
    return ascii_letters[index // 52] + ascii_letters[index % 52]


def crafted(wrap: str, on: str, leaf: str) -> dict[str, str]:
    """The crafted documents for one door: `wrap` holds the selection (`%s`) where they are spread, `on` is the
    type of that place (what their fragments are on), and `leaf` a field of it without arguments."""

    def spread(bodies: list[str]) -> str:
        spreads = "".join(f"...{_name(i)}" for i in range(len(bodies)))  # `...ab...cd` is two spreads
        definitions = "".join(f"fragment {_name(i)} on {on}{{{body}}}" for i, body in enumerate(bodies))
        return wrap % spreads + definitions

    chain = "a{" * 10 + "z" + "}" * 10
    twigs = " ".join(
        f"fragment {_name(i)} on {on}{{{' '.join(f'...{_name(15 + 15 * i + j)}' for j in range(15))}}}"
        for i in range(15)
    )
    leaves = " ".join(f"fragment {_name(15 + i)} on {on}{{x:{leaf}}}" for i in range(225))
    doubling = " ".join(f"fragment {_name(i)} on {on}{{a{{...{_name(i + 1)}}}b{{...{_name(i + 1)}}}}}" for i in range(30))
    variables = ",".join(f"$v{i}:Int" for i in range(1300))
    return {
        # the ticket's case: 263 fragments, each `x:<leaf>`, spread into one selection
        "263 fragments of one alias": spread([f"x:{leaf}"] * 263),
        "263 fragments of distinct aliases": spread([f"{_name(i)}:{leaf}" for i in range(263)]),
        "one alias repeated": wrap % " ".join(f"x:{leaf}" for _ in range(900)),
        "one deep chain repeated": wrap % " ".join(f"x:f{{{chain}}}" for _ in range(40)),
        "a fragment tree": wrap % " ".join(f"...{_name(i)}" for i in range(15)) + " " + twigs + " " + leaves,
        "fragments doubling": wrap % f"...{_name(0)}" + " " + doubling + f" fragment {_name(30)} on {on}{{{leaf}}}",
        "wide selection": wrap % " ".join(_name(i) for i in range(1100)),  # one token each
        # a place's fields are compared with every fragment spread there: 600 fields x 40 spreads
        "fields against fragments": wrap % (" ".join(_name(i) for i in range(600)) + " "
                                            + "".join(f"...{_name(1000 + j)}" for j in range(40)))
        + "".join(f"fragment {_name(1000 + j)} on {on}{{{_name(2000 + j)}}}" for j in range(40)),
        # a name defined twice: validation reads the first definition too, though a spread finds the last
        "a fragment defined twice": wrap % "...F" + f"fragment F on {on}{{"
        + "".join(f"...{_name(i)}" for i in range(250)) + f"}}fragment F on {on}{{{leaf}}}"
        + "".join(f"fragment {_name(i)} on {on}{{{leaf}}}" for i in range(250)),
        # few selections, many tokens: refused by the parser's token cap, not the walk
        "token flood": (wrap.replace("{", f"query({variables}){{", 1) if wrap.startswith("{")
                        else wrap.replace("subscription", f"subscription({variables})", 1)) % leaf,
    }
