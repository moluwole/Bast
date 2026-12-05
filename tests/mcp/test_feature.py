"""The `mcp` feature: off by default, needs its extra, and refuses at startup a marked action it cannot serve."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from bast import Action, Actor, Bast, Context, Settings, policy
from bast.errors import ConfigurationError
from bast.modules import FEATURES, resolve


def _paths(app: Bast) -> set[str]:
    return {getattr(route, "path", "") for route in app.routes}


def test_mcp_is_a_feature_and_off_by_default(settings: Settings, fresh_process: None) -> None:
    assert FEATURES[-1] == "mcp"
    sys.modules.pop("bast.mcp", None)
    app = Bast(features=("database",), settings=settings)
    assert "/mcp" not in _paths(app)
    assert "bast.mcp" not in sys.modules


def test_mcp_needs_its_extra(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mcp", None)
    with pytest.raises(ConfigurationError, match=r"pip install 'Bast\[mcp\]'"):
        resolve(["mcp"], settings)


def test_kernel_only_app_can_turn_mcp_on(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=("mcp",), settings=settings.model_copy(update={"database_url": None, "app_key": None}))
    assert app.features == {"mcp"}


def _mail_tool(**attributes: object) -> None:
    policy("receipts.send")(_allow)
    type(
        "SendReceipt",
        (Action,),
        {"__doc__": "Send a receipt.", "policy": "receipts.send", "tool": True, "handle": _handle, **attributes},
    )


def _allow(actor: Actor, record: object | None) -> bool:
    return True


async def _handle(self: Action, ctx: Context) -> int:
    return 1


@pytest.mark.parametrize(
    ("attributes", "feature"),
    [({"requires": ("mail",)}, "mail"), ({"excluded_by": ("storage",)}, "storage")],
)
def test_marked_action_not_served_stops_startup(
    settings: Settings, fresh_process: None, attributes: dict[str, object], feature: str
) -> None:
    _mail_tool(**attributes)
    features = ("mcp", "storage") if "excluded_by" in attributes else ("mcp",)
    with pytest.raises(ConfigurationError) as info:
        Bast(features=features, settings=settings)
    message = str(info.value)
    assert "send_receipt" in message
    assert f"'{feature}'" in message
    fix = "on" if "requires" in attributes else "off"
    assert f"turn '{feature}' {fix} or remove `tool = True`" in message


def test_marked_action_with_mcp_off_is_fine(settings: Settings, fresh_process: None) -> None:
    _mail_tool(requires=("mail",))
    assert Bast(features=(), settings=settings).features == frozenset()


def test_tool_name_must_suit_mcp(settings: Settings, fresh_process: None) -> None:
    _mail_tool(name="orders/find", graphql_name="findOrders")
    with pytest.raises(ConfigurationError, match=r"orders/find.*A-Z, a-z, 0-9, _, \. and -"):
        Bast(features=("mcp",), settings=settings)


_PROBE = """
import sys
from bast import Bast, Settings

features = {features!r}
settings = Settings(app_key="k" * 32, queue_driver="memory", database_url="sqlite+aiosqlite:///:memory:" if "database" in features else None)
Bast(features=features, settings=settings)
loaded = sorted(
    name for name in sys.modules
    if name == "mcp" or name.startswith("mcp.") or name in ("bast.mcp.door", "bast.mcp.tools")
)
print("LOADED=" + repr(loaded))
"""


@pytest.mark.parametrize(
    "features",
    [(), ("database", "auth", "organizations", "audit", "jobs", "mail", "storage")],
    ids=["kernel-only", "every-feature-but-mcp"],
)
def test_feature_off_never_imports_the_sdk_or_the_door(features: tuple[str, ...]) -> None:
    """A fresh interpreter: with `mcp` off, neither the SDK nor the door's modules are imported."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    result = subprocess.run(
        [sys.executable, "-c", _PROBE.format(features=features)],
        check=False,
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parent.parent.parent,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "LOADED=[]" in result.stdout, result.stdout + result.stderr


def test_internal_spec_marked_as_a_tool_stops_startup(settings: Settings, fresh_process: None) -> None:
    """Defence in depth: declaring one is refused already (`internal` with `tool = True`); a spec that is both
    anyway (built by hand, or a later change to the spec builder) is refused here too."""
    from dataclasses import replace

    from bast import actions
    from bast.mcp.tools import check_tools

    _mail_tool()
    spec = replace(actions.registry["send_receipt"], internal=True)
    with pytest.raises(ConfigurationError, match=r"send_receipt.*internal"):
        check_tools([spec], frozenset({"mcp"}))
