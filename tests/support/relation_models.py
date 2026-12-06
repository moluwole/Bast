"""Shared test models (ruling R7: import them, never redeclare) for relation targets a door serves
through one operation only.

- `Crate.widgets` is a has-many whose target, `Widget`, exposes only `get`: each loaded widget is
  checked by the `widgets.get` policy, record by record.
- `Gear.bin` is a belongs-to whose target, `Bin`, exposes only `list`: the `bins.list` policy is
  checked once for the whole batch.

Only `tests.apps.relationshop` imports this module, and only inside `fresh_process`, so these
models never join the registry the rest of the suite sees (its schema, tools and migrations).
"""

from bast import HasMany, Model


class Crate(Model):
    label: str
    widgets: HasMany["Widget"]

    class Meta:
        expose = ["list", "get"]


class Widget(Model):
    crate: Crate
    crate_id: int
    title: str

    class Meta:
        expose = ["get"]


class Bin(Model):
    name: str

    class Meta:
        expose = ["list"]


class Gear(Model):
    bin: Bin
    bin_id: int
    code: str

    class Meta:
        expose = ["list"]
