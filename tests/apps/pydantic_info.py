"""An app (`database`, `mcp`, `realtime`) that returns Pydantic's own types whose serializer looks at the mode
(tests/test_mode_serializers.py, 17tnw2bx7qb). It is built with the `fresh_process` fixture."""

from collections.abc import Sequence
from ipaddress import IPv4Address, IPv6Network
from pathlib import Path

from pydantic import BaseModel, HttpUrl, PostgresDsn, Secret, SecretBytes, SecretStr

from bast import Action, Context


class Own(Secret[str]):
    def _display(self) -> str:
        return "****own"


class PydanticTypes(BaseModel):
    text: SecretStr = SecretStr("LEAK")
    data: SecretBytes = SecretBytes(b"LEAK")
    number: Secret[int] = Secret[int](424242)
    own: Own = Own("LEAK")
    many: list[SecretStr] = [SecretStr("LEAK")]
    by_name: dict[str, SecretStr | None] = {"a": SecretStr("LEAK"), "b": None}
    url: HttpUrl = HttpUrl("http://example.com/a")
    dsn: PostgresDsn = PostgresDsn("postgresql://db/shop")
    path: Path = Path("/a/b")
    address: IPv4Address = IPv4Address("1.1.1.1")
    network: IPv6Network = IPv6Network("fe80::/64")
    numbers: Sequence[int] = (1, 2)


class ShowPydanticTypes(Action):
    """Shows them."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> PydanticTypes:
        return PydanticTypes()
