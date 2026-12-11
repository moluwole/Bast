"""Name spellings shared by the kernel and the model layer."""

import re


def snake_case(name: str) -> str:
    """`OrderItem` -> `order_item` (`HTTPServer` -> `http_server`)."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def camel(name: str) -> str:
    """`customer_id` -> `customerId`."""
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def pluralize(word: str) -> str:
    """`order` -> `orders`, `box` -> `boxes`, `category` -> `categories`: a model's default `Meta.plural`."""
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if re.search(r"(s|x|z|ch|sh)$", word):
        return word + "es"
    return word + "s"


def slugify(name: str) -> str:
    """`Acme Ltd.` -> `acme-ltd`: lower-case letters and digits joined by '-', at most 100 characters
    (`organization` when nothing is left)."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:100].strip("-") or "organization"
