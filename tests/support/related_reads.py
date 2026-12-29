"""Reads of what `with_related` loaded, as an app writes them: Pyright checks this folder, so it fails here when a `HasMany`
attribute stops being a sequence of its model to a type checker. Used by tests/models/test_with_related.py."""

from collections.abc import Sequence

from tests.support.shop_models import Order, OrderItem


def items_of(order: Order) -> Sequence[OrderItem]:
    return order.items


def skus_of(order: Order) -> list[str]:
    return [item.sku for item in order.items]


def last_sku_and_count(order: Order) -> tuple[str, int]:
    return order.items[-1].sku, len(order.items)
