"""An app whose model the database guards (tests/models/test_table_schema_doors.py): `Gauge` has a unique index
over `(code, unit)` and a CHECK constraint on `level`, both declared in its `Meta`, and is created through every
door by `create_gauge` and the `add_gauge` tool. It declares its model itself: build it with `fresh_process`."""

from typing import Any

from bast import Action, Check, Context, Index, Model, field, policy


class Gauge(Model):
    code: str = field(max_length=20)
    unit: str = field(max_length=10)
    level: int = 0

    class Meta:
        global_model = True
        expose = ["create"]
        tools = ["create"]
        indexes = [Index("code", "unit", unique=True)]
        checks = [Check("level >= 0 AND level <= 100", name="level_range")]


@policy("gauges.create")
def _anyone(actor: Any, record: Any | None) -> bool:
    return True


class AddGauge(Action):
    """Add a gauge (a custom action that saves the model itself)."""

    policy = "gauges.create"
    tool = True

    async def handle(self, ctx: Context, code: str, unit: str, level: int) -> Gauge:
        gauge = Gauge(code=code, unit=unit, level=level)
        await gauge.save()
        return gauge
