"""The soft delete and stamps how-to (docs/how-to/soft-delete-and-stamps.md) says what the code does.

- The stamps section's composed example (an abstract base with `SoftDelete`, `TestFlag` and `UserStamps`, a global
  child and a tenant child) is written into a project as it stands on the page, the app is built in a fresh
  interpreter, and the stamps must behave as the page says: a user's writes are recorded on both children, a
  system edit sets `updated_by` to NULL, the doors' input leaves the stamps out while output shows
  `created_by_id` and `updated_by_id`, soft-deleting the user keeps them and hard-deleting it clears them.
- Every page that names the default `DELETE_MODE` names `bast.settings.DEFAULT_DELETE_MODE`'s value.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

from bast.settings import DEFAULT_DELETE_MODE

REPO = Path(__file__).resolve().parents[2]
PAGE = REPO / "docs" / "how-to" / "soft-delete-and-stamps.md"
UNTITLED_BLOCK = re.compile(r"^ *```python\n(.*?)^ *```", re.MULTILINE | re.DOTALL)
DEFAULT_MODE = re.compile(
    r"default[`\s(]*`?DELETE_MODE=(?P<a>soft|hard)"  # the default `DELETE_MODE=soft`
    r"|DELETE_MODE=(?P<b>soft|hard)`?[`)\s,]*(?:is|by|as) (?:the )?default"  # DELETE_MODE=hard is the default
    r"|`(?P<c>soft|hard)`,? \(?(?:is )?the default"  # `hard`, the default / `hard` (the default
    r"|\b(?P<d>soft|hard) by default"  # hard by default
    r"|by default \(`(?P<e>soft|hard)`",  # by default (`hard`
    re.IGNORECASE,
)

APP = '''
from bast import Bast, Settings

app = Bast(
    modules=["models"],
    features=["database", "auth", "organizations"],
    settings=Settings(database_url="sqlite+aiosqlite:///docs.db", app_key="docs-stamps-key-at-least-32-bytes-long!!"),
)
'''

RUN = '''
import asyncio, json
import sqlalchemy as sa
from bast import context
from bast._context import Actor, system
from bast.auth import User
from bast.models import registry
from bast.organizations.models import Organization
from app import app
from models.billing import Invoice, Supplier

SYSTEM = system("docs")


async def stamps(model, id_):
    async with context(actor=SYSTEM, org=None) as ctx:
        row = (await ctx.session.execute(sa.select(model.__table__).where(model.__table__.c.id == id_))).mappings().one()
    return [row["created_by_id"], row["updated_by_id"]]


async def main():
    async with app.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@example.com", password_hash="x", name="Ada")
        await ada.save()
        acme = Organization(name="Acme", slug="acme")
        await acme.save()
    as_ada = Actor(type="user", id=str(ada.id))
    async with context(actor=as_ada, org=None):
        supplier = Supplier(name="Pens Ltd")
        await supplier.save()
    async with context(actor=as_ada, org=acme.id):
        invoice = Invoice(number="INV-0001")
        await invoice.save()
    created = [await stamps(Supplier, supplier.id), await stamps(Invoice, invoice.id)]
    async with context(actor=SYSTEM, org=None):
        found = await Supplier.find_or_fail(supplier.id)
        found.name = "Pens Limited"
        await found.save()
    after_system = await stamps(Supplier, supplier.id)
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(ada.id)).soft_delete()
    after_soft = await stamps(Invoice, invoice.id)
    async with context(actor=SYSTEM, org=None):
        await (await User.with_deleted().where(id=ada.id).first_or_fail()).force_delete()
    after_hard = [await stamps(Supplier, supplier.id), await stamps(Invoice, invoice.id)]
    fields = {
        "input": sorted(Invoice.input_model().model_fields),
        "output": sorted(name for name in Invoice.output_model().model_fields if "_by" in name),
    }
    print(json.dumps([ada.id, created, after_system, after_soft, after_hard, fields]))


asyncio.run(main())
'''


def _stamps_example() -> str:
    blocks = [block for block in UNTITLED_BLOCK.findall(PAGE.read_text(encoding="utf-8")) if "class Tracked(" in block]
    assert len(blocks) == 1, "the stamps section shows the composed base `Tracked` once"
    lines = blocks[0].splitlines()
    indent = min(len(line) - len(line.lstrip()) for line in lines if line.strip())
    return "\n".join(line[indent:] for line in lines) + "\n"


def test_the_stamps_example_behaves_as_the_page_says(tmp_path: Path) -> None:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "models" / "billing.py").write_text(_stamps_example(), encoding="utf-8")
    (tmp_path / "app.py").write_text(APP, encoding="utf-8")
    (tmp_path / "run.py").write_text(RUN, encoding="utf-8")
    result = subprocess.run([sys.executable, "run.py"], capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stderr
    ada, created, after_system, after_soft, after_hard, fields = json.loads(result.stdout.strip().splitlines()[-1])
    assert created == [[ada, ada], [ada, ada]]  # the global child and the tenant child
    assert after_system == [ada, None]  # a system edit: no user made the last change
    assert after_soft == [ada, ada]  # soft-deleting the user keeps the stamps
    assert after_hard == [[None, None], [None, None]]  # hard-deleting it clears them
    assert "created_by_id" not in fields["input"] and "updated_by_id" not in fields["input"]
    assert "created_by" not in fields["input"] and "updated_by" not in fields["input"]
    assert fields["output"] == ["created_by_id", "updated_by_id"]


def _default_modes() -> list[tuple[str, str]]:
    named: list[tuple[str, str]] = []
    pages = [REPO / "UPGRADE.md", REPO / "CHANGELOG.md", *sorted((REPO / "docs").rglob("*.md"))]
    for page in pages:
        text = " ".join(page.read_text(encoding="utf-8").split())  # a phrase may wrap
        for match in DEFAULT_MODE.finditer(text):
            mode = next(value for value in match.groupdict().values() if value)
            named.append((page.relative_to(REPO).as_posix(), mode.lower()))
    return named


def test_every_page_naming_the_default_delete_mode_names_the_constant() -> None:
    named = _default_modes()
    assert {page for page, _ in named} >= {"docs/how-to/soft-delete-and-stamps.md", "CHANGELOG.md"}  # it finds them
    assert [(page, mode) for page, mode in named if mode != DEFAULT_DELETE_MODE] == []


# What names each of Bast's own tables whose key to `users` or `organizations` has no ON DELETE, in the order the
# docs list them. A new such table must be named here, and so on the pages.
USER_BLOCKERS: dict[str, str] = {
    "refresh_tokens": "refresh token",
    "password_resets": "password reset",
    "email_verifications": "email verification link",
    "user_roles": "role",
    "memberships": "membership",
    "bast_mcp_tokens": "MCP token",
    "browser_sessions": "browser session",
    "in_app_notifications": "in-app notification",
}
ORGANIZATION_BLOCKERS: dict[str, str] = {
    "memberships": "membership",
    "invitations": "invitation",
    "api_keys": "API key",
    "bast_mcp_tokens": "MCP token",
    "in_app_notifications": "in-app notification",
    "bast_audit_entries": "audit entry",
}
BLOCKER_PAGES = ("docs/how-to/soft-delete-and-stamps.md", "docs/reference/soft-delete.md", "UPGRADE.md", "docs/project/upgrading.md")
APP_ROWS = "any row of your own that references it without an `on_delete`"

FOREIGN_KEYS = '''
import json
import bast.auth, bast.organizations, bast.notifications.models, bast.mcp.tokens, bast.views.models, bast.audit
from bast.models import registry

registry.configure(features=frozenset({"database", "auth", "organizations", "audit", "mail", "mcp", "notifications", "views"}))
found = {"users": set(), "organizations": set()}
for features in (None, frozenset({"database", "auth", "mcp", "notifications", "views"})):
    if features is not None:
        registry.configure(features=features)
    for table in registry.metadata.tables.values():
        for key in table.foreign_keys:
            target = key.column.table.name
            if target in found and key.ondelete is None:
                found[target].add(table.name)
print(json.dumps({target: sorted(tables) for target, tables in found.items()}))
'''


def _listed(phrases: list[str]) -> str:
    return "a " + ", ".join(phrases[:-1]) + " or " + phrases[-1]


def test_the_force_delete_blockers_named_on_the_pages_are_every_built_in_key_without_on_delete(tmp_path: Path) -> None:
    result = subprocess.run([sys.executable, "-c", FOREIGN_KEYS], capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stderr
    keys = json.loads(result.stdout.strip().splitlines()[-1])
    assert keys == {"users": sorted(USER_BLOCKERS), "organizations": sorted(ORGANIZATION_BLOCKERS)}
    wanted = [_listed(list(USER_BLOCKERS.values())), _listed(list(ORGANIZATION_BLOCKERS.values())), APP_ROWS]
    missing = []
    for page in BLOCKER_PAGES:
        text = " ".join((REPO / page).read_text(encoding="utf-8").split())
        missing += [(page, phrase) for phrase in wanted if phrase not in text]
    assert missing == []


RESTORE_APP = '''
from bast import Bast, Settings

app = Bast(
    modules=["restoring"],
    features=["database", "auth", "organizations", "mcp"],
    settings=Settings(database_url="sqlite+aiosqlite:///docs.db", app_key="docs-restore-key-at-least-32-bytes-long!"),
)
'''

RESTORE_RUN = '''
import asyncio, json
from bast import context
from bast._context import system
from bast.auth import ApiKey, User, new_api_key
from bast.mcp.tokens import McpToken
from bast.models import registry
from bast.organizations import Membership, Organization
from app import app
from restoring import restore_without_old_keys

SYSTEM = system("docs")


async def main():
    async with app.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@example.com", password_hash="x", name="Ada")
        await ada.save()
        acme = Organization(name="Acme", slug="acme")
        await acme.save()
        await Membership(user_id=ada.id, organization_id=acme.id, role="owner").save()
        _, prefix, secret_hash = new_api_key()
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="owner", organization_id=acme.id)
        await key.save()
        await McpToken(user_id=ada.id, organization_id=acme.id, name="laptop", prefix="mcpx1", secret_hash="0" * 64).save()
        await acme.soft_delete()
    await restore_without_old_keys(acme.id)
    async with context(actor=SYSTEM, org=None):
        live = not (await Organization.find_or_fail(acme.id)).is_deleted
        keys = await ApiKey.where(organization_id=acme.id).count()
        tokens = await McpToken.where(organization_id=acme.id).count()
        members = await Membership.where(organization_id=acme.id).count()
    print(json.dumps([live, keys, tokens, members]))


asyncio.run(main())
'''


def _restore_example() -> str:
    blocks = [b for b in UNTITLED_BLOCK.findall(PAGE.read_text(encoding="utf-8")) if "def restore_without_old_keys(" in b]
    assert len(blocks) == 1, "step 24 shows how to restore an organization without its old keys once"
    lines = blocks[0].splitlines()
    indent = min(len(line) - len(line.lstrip()) for line in lines if line.strip())
    return "\n".join(line[indent:] for line in lines) + "\n"


def test_the_restore_without_old_keys_example_deletes_them_before_the_restore(tmp_path: Path) -> None:
    """No door can act in a deleted organization, so the page's system-context snippet is the way to revoke its API
    keys and members' MCP tokens there before a restore turns them back on: run as it stands on the page."""
    (tmp_path / "restoring.py").write_text(_restore_example(), encoding="utf-8")
    (tmp_path / "app.py").write_text(RESTORE_APP, encoding="utf-8")
    (tmp_path / "run.py").write_text(RESTORE_RUN, encoding="utf-8")
    result = subprocess.run([sys.executable, "run.py"], capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stderr
    live, keys, tokens, members = json.loads(result.stdout.strip().splitlines()[-1])
    assert (live, keys, tokens, members) == (True, 0, 0, 1)
