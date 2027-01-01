"""A small app (`database`, `mcp`, `realtime`; no table used) whose one tool returns a payload holding a record
with a hidden field and a list of error objects: the same answer through every door (tests/test_typed_outputs.py)."""

from datetime import UTC, datetime

from pydantic import BaseModel

from bast import Action, Context, Model, field


class Warehouse(Model):
    """A record with a hidden field."""

    name: str
    secret_code: str = field(hidden=True)

    class Meta:
        global_model = True


class UserError(BaseModel):
    code: str
    field: str | None = None
    message: str


class CreateWarehousePayload(BaseModel):
    warehouse: Warehouse | None
    errors: list[UserError]


class CreateWarehouse(Action):
    """Create a warehouse."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateWarehousePayload:
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        warehouse = Warehouse(id=7, name="North", secret_code="s3cr3t-code", created_at=now, updated_at=now)
        return CreateWarehousePayload(
            warehouse=warehouse,
            errors=[UserError(code="taken", field="name", message="Name taken"), UserError(code="note", message="Heads up")],
        )
