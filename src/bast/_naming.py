"""Name spellings shared by the kernel and the model layer."""

import re


def snake_case(name: str) -> str:
    """`OrderItem` -> `order_item` (`HTTPServer` -> `http_server`)."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def slugify(name: str) -> str:
    """`Acme Ltd.` -> `acme-ltd`: lower-case letters and digits joined by '-', at most 100 characters
    (`organization` when nothing is left)."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:100].strip("-") or "organization"
