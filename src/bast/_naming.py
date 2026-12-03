"""Name spellings shared by the kernel and the model layer."""

import re


def snake_case(name: str) -> str:
    """`OrderItem` -> `order_item` (`HTTPServer` -> `http_server`)."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
